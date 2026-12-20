# py-experiments

Two small Python experiments. Standard library only; runs on Python 3.9+.

## exp1 — concurrent API requests

Fetches several free public APIs in parallel (`ThreadPoolExecutor` + futures), with retries and timeouts.

```sh
./exp1_threadpool_requests.py
```

- Workers: 80% of CPU cores
- Each request: 3s timeout, up to 3 tries
- Whole run: 20s deadline; retries never run past it
- `slow-on-purpose` and `broken-on-purpose` are meant to fail (they show the retries)

Settings are constants at the top of the file.

## exp2 — extract multiline comments with `ast`

Collects docstrings and standalone `"""..."""` blocks from Python files, printed as JSON keyed by file path.

```sh
./exp2_ast_comments.py                      # parses sample_module.py
./exp2_ast_comments.py a.py b.py some_dir/  # files and/or directories
```

- `#` comments are not included (`ast` can't see them)
- Each file is parsed in its own process, killed after 10s
- Files run in parallel, up to 80% of CPU cores
- Retries temporary file-read errors
- Status per file goes to stderr; exit code 1 if any file failed

From Python:

```python
from exp2_ast_comments import extract_multiline_comments, extract_many
comments = extract_multiline_comments("file.py", multiline_only=False, timeout=20)
results = extract_many(["a.py", "b.py"])  # {path: {"ok", "comments" | "error"}}
```

### Big samples (stress test)

```sh
./make_big_samples.py                  # writes big_samples/{small,medium,large}.py
./exp2_ast_comments.py big_samples     # all three parse under the 10s limit
```

| File | Size | Time (alone) |
|---|---|---|
| `small.py` | 3 MB | ~0.9s |
| `medium.py` | 16 MB | ~3.7s |
| `large.py` | 38 MB | ~8.8s, just under the limit |

To see the timeout kill a parse, lower the limit:

```python
extract_multiline_comments("big_samples/large.py", timeout=3)  # raises TimeoutError
```

Sizes are set in `_SIZES` in `make_big_samples.py`. `black` skips `big_samples/`.

## Techniques

### exp1

| Technique | Why |
|---|---|
| `pool.submit()` → `{future: name}` dict | track which future belongs to which API |
| `as_completed()` | handle each result as soon as it's ready |
| `fut.result()` in `try` | re-raises worker errors; one failure doesn't stop the rest |
| Retry only transient errors (timeouts, connection, 429/5xx) | 4xx won't fix itself |
| Exponential backoff + jitter (`0.5 * 2**n + rand`) | spaces retries, avoids retrying in lockstep |
| Deadline-aware retries | each try's timeout ≤ time left; no retry that would pass the deadline |
| `as_completed(timeout=...)` + `shutdown(wait=False, cancel_futures=True)` | the run never blocks past the deadline |
| Workers = 80% of cores | a cap; requests mostly wait on the network (GIL released) |

### exp2

| Technique | Why |
|---|---|
| Match `ast.Expr(ast.Constant(str))` in statement bodies | that's what a docstring / `"""` block comment is |
| Track scope path (`<module>.Class.method`) | readable dict keys: `scope:line` |
| `inspect.cleandoc` | same dedent/strip as `ast.get_docstring` |
| Walk statement lists only, not every node | comments and defs never live inside expressions |
| Retry file reads on transient `errno` (EAGAIN, EBUSY, EIO...) | missing file / no permission fail immediately |
| One child process per file + `Pipe` | `ast.parse` holds the GIL; a thread can't time out on time or be stopped, a process can be `terminate()`d |
| `connection.wait([pipe, proc.sentinel], timeout)` | wakes on a result, a timeout, *or* the child crashing |
| Thread pool capping processes at 80% of cores | parsing is CPU-bound: processes run truly in parallel |
| `gc.disable()` in the child | millions of new AST objects kept triggering GC rescans |

## Progression

1. **Basic versions.** exp1 used a thread pool with 8 workers. exp2 used an `ast.NodeVisitor`.
2. **exp1: retries and timeouts.** Added retries with backoff, a 3s timeout per try, a 20s overall deadline, and 80% of cores as workers.
3. **exp2: same handling.** Added read retries and a parse timeout in a thread. Limitation: the GIL meant the timeout fired late, and the thread couldn't be stopped.
4. **Fix the GIL issues.**
   - exp1: retries made deadline-aware, so no threads linger past the deadline.
   - exp2: parsing moved to child processes for a hard timeout, plus parallel parsing of many files.
   - Result: 24 files parsed in 28.9s with 1 process, 5.3s with 12.
5. **Big samples.** `make_big_samples.py` added for stress tests. exp2's per-file limit raised from 5s to 10s.
6. **Child-crash fix.** A child that died before replying left the parent waiting until the timeout. It is now detected immediately (`proc.sentinel`).
7. **Faster tree walk** (`large.py`, 38 MB):

   | Step | Before | After |
   |---|---|---|
   | Full run | 19.7s | 8.6s |
   | Tree walk | 10s | 1.8s |
   | `ast.parse` | 7.9s | 6.1s |

   - Statement-only walk: 3–8× faster on its own, with identical output, order included.
   - GC off in the child: removes repeated rescans of the whole tree.

Conventions: `#!/usr/local/bin/python3` shebangs, module constants prefixed with `_`, formatted with `black`.

## Formatting

`black` is installed in `.venv` (settings in `pyproject.toml`):

```sh
.venv/bin/black .            # format
.venv/bin/black --check .    # check only
```
