#!/usr/local/bin/python3

"""
Exp 2: Use `ast` to traverse Python files and collect all multiline "comments".

Note: Python's `#` comments are discarded by the parser, so `ast` can't see them.
What people call "multiline comments" are triple-quoted string literals that sit
alone as a statement, i.e. `ast.Expr(value=ast.Constant(str))`. That covers:
  - docstrings (first statement of a module / class / function)
  - standalone block strings anywhere in a body
Strings assigned to variables / passed as args are data, so they are ignored.

Robustness (mirrors exp1):
  - reading the file retries transient OS errors (EAGAIN, EBUSY, EIO, ...) with
    exponential backoff + jitter; permanent ones (missing file, no permission)
    and SyntaxError fail immediately.
  - parse + traversal runs in a child *process* under a hard timeout. `ast.parse`
    holds the GIL, so a thread can neither time out on time nor be stopped; a
    process can be terminated.
  - many files are processed in parallel, up to 80% of CPU cores at once
    (parsing is CPU-bound, so processes - not threads - give real speedup).

Output per file: dict keyed by "<qualified.scope>:<line>" ->
                 {"kind", "scope", "lineno", "end_lineno", "text"}
"""

from __future__ import annotations  # lets `str | Path` hints run on Python 3.9

import ast
import errno
import gc
import inspect
import json
import multiprocessing as mp
import multiprocessing.connection  # for mp.connection.wait
import os
import random
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# ---- tuning knobs ---------------------------------------------------------
_CPU_RATIO = 0.8  # use 80% of CPU cores as parallel parse processes
_MAX_WORKERS = max(1, int((os.cpu_count() or 1) * _CPU_RATIO))
_PARSE_TIMEOUT = 10.0  # seconds allowed for parse + traversal, per file
_SKIP_DIRS = {".venv", "venv", "__pycache__", ".git"}
_MAX_RETRIES = 2  # retries after the first read (3 tries total)
_BACKOFF_BASE = 0.5  # sleep = base * 2**attempt + jitter
_RETRYABLE_ERRNO = {errno.EAGAIN, errno.EINTR, errno.EBUSY, errno.EIO, errno.ETIMEDOUT}


_SCOPE_TYPES = (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
# statement-list fields of compound statements (if/for/while/try/with/match,
# except handlers, match cases); expressions never contain comments or defs
_BLOCK_FIELDS = ("body", "handlers", "orelse", "finalbody", "cases")  # AST field order


class MultilineCommentCollector:
    """Collects multiline string comments, walking statements only.

    A generic `ast.NodeVisitor` visits every node (each name, call, operator...),
    but comments and nested classes/functions can only appear in statement
    lists, so expressions are skipped entirely.
    """

    def __init__(self, multiline_only: bool = True):
        self.multiline_only = multiline_only
        self.scope: list[str] = []
        self.comments: dict[str, dict] = {}

    def visit(self, tree: ast.Module) -> None:
        self._walk_scope(tree, "<module>")

    # --- scope tracking -------------------------------------------------
    def _walk_scope(self, node, name: str):
        self.scope.append(name)
        self._collect_from_body(node)
        self._walk_stmts(node.body)  # find nested classes/functions
        self.scope.pop()

    def _walk_stmts(self, stmts):
        for stmt in stmts:
            if isinstance(stmt, _SCOPE_TYPES):
                self._walk_scope(stmt, stmt.name)
                continue
            for field in _BLOCK_FIELDS:  # e.g. a def inside an `if` block
                block = getattr(stmt, field, None)
                if block:
                    self._walk_stmts(block)

    # --- extraction -----------------------------------------------------
    def _collect_from_body(self, node):
        for i, stmt in enumerate(node.body):
            if not (
                isinstance(stmt, ast.Expr)
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)
            ):
                continue
            is_multiline = stmt.end_lineno > stmt.lineno
            if self.multiline_only and not is_multiline:
                continue
            scope = ".".join(self.scope)
            key = f"{scope}:{stmt.lineno}"
            self.comments[key] = {
                "kind": "docstring" if i == 0 else "block_comment",
                "scope": scope,
                "lineno": stmt.lineno,
                "end_lineno": stmt.end_lineno,
                # dedent + strip, same cleanup ast.get_docstring applies
                "text": inspect.cleandoc(stmt.value.value),
            }


class RetryableError(Exception):
    """Transient failure worth retrying."""


def _read_once(path: Path) -> str:
    """One read attempt. Converts transient OS errors into RetryableError."""
    try:
        return path.read_text(encoding="utf-8")
    except OSError as e:
        if e.errno in _RETRYABLE_ERRNO:
            raise RetryableError(
                f"{errno.errorcode.get(e.errno, e.errno)}: {e.strerror}"
            ) from e
        raise  # FileNotFound, Permission, ... -> no retry


def read_source(path: Path) -> str:
    """Reads the file, trying up to 1 + _MAX_RETRIES times."""
    for attempt in range(_MAX_RETRIES + 1):
        try:
            return _read_once(path)
        except RetryableError as e:
            if attempt == _MAX_RETRIES:
                raise RetryableError(
                    f"gave up after {attempt + 1} attempts ({e})"
                ) from e
            delay = _BACKOFF_BASE * 2**attempt + random.uniform(0, 0.25)
            print(
                f"   ..  read attempt {attempt + 1} failed ({e}); retry in {delay:.2f}s",
                file=sys.stderr,
            )
            time.sleep(delay)


def _parse_and_collect(source: str, filename: str, multiline_only: bool) -> dict:
    tree = ast.parse(source, filename=filename)
    collector = MultilineCommentCollector(multiline_only)
    collector.visit(tree)
    return collector.comments


def _parse_worker(conn, source: str, filename: str, multiline_only: bool) -> None:
    """Child-process entry point: send ("ok", comments) or ("err", exception)."""
    # Parsing + walking creates millions of objects, which keeps triggering the
    # cyclic GC to rescan the whole tree (~2x slower overall). This short-lived
    # process makes no reference cycles worth collecting, and exits right after.
    gc.disable()
    try:
        conn.send(("ok", _parse_and_collect(source, filename, multiline_only)))
    except Exception as e:
        conn.send(("err", e))
    finally:
        conn.close()


def extract_multiline_comments(
    path: str | Path, multiline_only: bool = True, timeout: float | None = None
) -> dict:
    """Parse one file in a child process; kill it if it exceeds `timeout`."""
    path = Path(path)
    source = read_source(path)
    timeout = _PARSE_TIMEOUT if timeout is None else timeout

    # Parsing the same text again gives the same result, so a timeout is not retried.
    recv_conn, send_conn = mp.Pipe(duplex=False)
    proc = mp.Process(
        target=_parse_worker, args=(send_conn, source, str(path), multiline_only)
    )
    proc.start()
    send_conn.close()  # parent keeps only the read end
    try:
        # Wake on a result OR on the child exiting (e.g. it crashed before it
        # could send anything); waiting without holding the GIL.
        if not mp.connection.wait([recv_conn, proc.sentinel], timeout):
            raise TimeoutError(f"parsing {path} took longer than {timeout}s")
        if not recv_conn.poll():  # woke because the child exited, no result
            proc.join()
            raise RuntimeError(
                f"parser process for {path} died (exit code {proc.exitcode})"
            )
        try:
            status, payload = recv_conn.recv()
        except EOFError:
            proc.join()
            raise RuntimeError(
                f"parser process for {path} died (exit code {proc.exitcode})"
            ) from None
        if status == "err":
            raise payload
        return payload
    finally:
        recv_conn.close()
        if proc.is_alive():
            proc.terminate()  # hard stop: actually frees the CPU
        proc.join()


def extract_many(
    paths,
    multiline_only: bool = True,
    timeout: float | None = None,
    max_workers: int | None = None,
) -> dict:
    """
    Parse many files in parallel.

    Each file gets its own child process (so each has its own hard timeout);
    a thread pool caps how many run at once. The threads only wait on pipes,
    so the GIL doesn't limit them.

    Returns {path: {"ok": True, "comments": {...}} | {"ok": False, "error": "..."}}.
    """
    paths = [Path(p) for p in paths]
    workers = max(1, min(max_workers or _MAX_WORKERS, len(paths)))

    def run(path: Path) -> dict:
        try:
            return {
                "ok": True,
                "comments": extract_multiline_comments(path, multiline_only, timeout),
            }
        except Exception as e:
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return dict(zip(map(str, paths), pool.map(run, paths)))


def _expand(args: list[str]) -> list[Path]:
    """Files as given; directories searched recursively for *.py."""
    out = []
    for arg in args:
        p = Path(arg)
        if p.is_dir():
            out += sorted(
                f
                for f in p.rglob("*.py")
                if not _SKIP_DIRS.intersection(f.relative_to(p).parts)
            )
        else:
            out.append(p)
    return out


if __name__ == "__main__":
    files = _expand(sys.argv[1:] or [str(Path(__file__).with_name("sample_module.py"))])
    t0 = time.perf_counter()
    results = extract_many(files)
    wall = time.perf_counter() - t0

    for path, res in results.items():
        if res["ok"]:
            comments = res["comments"].values()
            # source lines spanned, including the opening/closing quote lines
            lines = sum(c["end_lineno"] - c["lineno"] + 1 for c in comments)
            print(
                f"[OK ] {path}: {lines:,} lines of comments ({len(comments):,} comments)",
                file=sys.stderr,
            )
        else:
            print(f"[ERR] {path}: {res['error']}", file=sys.stderr)
    ok = sum(r["ok"] for r in results.values())
    print(
        f"{ok}/{len(results)} files parsed in {wall:.2f}s "
        f"(up to {min(_MAX_WORKERS, len(files))} processes)\n",
        file=sys.stderr,
    )
    print(
        json.dumps(
            {p: r["comments"] for p, r in results.items() if r["ok"]},
            indent=2,
            ensure_ascii=False,
        )
    )
    sys.exit(0 if ok == len(results) else 1)
