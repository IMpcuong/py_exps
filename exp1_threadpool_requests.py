#!/usr/local/bin/python3

"""
Exp 1: Concurrent HTTP requests with ThreadPoolExecutor + Futures.

- Fires requests to several free, key-less public APIs in parallel.
- Uses `as_completed` to capture results as soon as each future finishes.
- Captures success payloads AND errors per source (one failure won't kill the rest).
- Retries transient failures (timeouts, connection errors, 5xx/429) with
  exponential backoff + jitter; per-attempt timeout + an overall deadline.
- Retries are deadline-aware: each attempt's timeout is capped by the time
  left, and no retry starts if its backoff would cross the deadline, so worker
  threads finish by the deadline instead of lingering after it.
- Worker count = 80% of this machine's CPU cores.
- Compares total wall time vs. the sum of individual request times.

Stdlib only (urllib) -> no `pip install` needed.
"""

import json
import os
import random
import socket
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FuturesTimeout

# ---- tuning knobs ---------------------------------------------------------
_CPU_RATIO = 0.8  # use 80% of CPU cores as thread count
_MAX_WORKERS = max(1, int((os.cpu_count() or 1) * _CPU_RATIO))
_ATTEMPT_TIMEOUT = 3.0  # seconds per HTTP attempt (connect + read)
_MAX_RETRIES = 2  # retries after the first attempt (3 tries total)
_BACKOFF_BASE = 0.5  # sleep = base * 2**attempt + jitter
_OVERALL_DEADLINE = 20.0  # stop waiting for stragglers after this
_RETRYABLE_HTTP = {429, 500, 502, 503, 504}

# name -> (url, extractor that pulls a short summary out of the JSON)
_SOURCES = {
    "github": (
        "https://api.github.com/repos/python/cpython",
        lambda d: f"{d['full_name']} stars={d['stargazers_count']}",
    ),
    "jsonplaceholder": (
        "https://jsonplaceholder.typicode.com/todos/1",
        lambda d: f"todo#{d['id']}: {d['title']!r} done={d['completed']}",
    ),
    "open-meteo": (
        "https://api.open-meteo.com/v1/forecast?latitude=21.03&longitude=105.85&current_weather=true",
        lambda d: f"Hanoi temp={d['current_weather']['temperature']}°C",
    ),
    "catfact": (
        "https://catfact.ninja/fact",
        lambda d: d["fact"][:80],
    ),
    "dog-ceo": (
        "https://dog.ceo/api/breeds/image/random",
        lambda d: d["message"],
    ),
    "coinbase": (
        "https://api.coinbase.com/v2/prices/BTC-USD/spot",
        lambda d: f"BTC = {d['data']['amount']} {d['data']['currency']}",
    ),
    "slow-on-purpose": (  # 5s delay > _ATTEMPT_TIMEOUT -> times out, retried
        "https://httpbin.org/delay/5",
        lambda d: d,
    ),
    "broken-on-purpose": (  # 500 -> retried, then reported as error
        "https://httpbin.org/status/500",
        lambda d: d,
    ),
}


class RetryableError(Exception):
    """Transient failure worth retrying."""


class DeadlineExceeded(Exception):
    """No time left in the overall deadline for another attempt."""


def _attempt(url: str, timeout: float):
    """One HTTP attempt. Converts transient failures into RetryableError."""
    req = urllib.request.Request(url, headers={"User-Agent": "py-threadpool-demo/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:  # must come before URLError
        if e.code in _RETRYABLE_HTTP:
            raise RetryableError(f"HTTP {e.code}") from e
        raise  # 4xx etc. -> don't retry
    except (TimeoutError, socket.timeout) as e:  # read timeout
        raise RetryableError("timed out") from e
    except urllib.error.URLError as e:  # DNS / refused / connect timeout
        raise RetryableError(f"connection error: {e.reason}") from e


def fetch(name: str, url: str, deadline: float) -> dict:
    """Runs inside a worker thread: tries up to 1 + _MAX_RETRIES times.

    `deadline` is an absolute `time.perf_counter()` value shared by all workers.
    """
    start = time.perf_counter()
    for attempt in range(_MAX_RETRIES + 1):
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            raise DeadlineExceeded(f"no time left before attempt {attempt + 1}")
        try:
            # socket timeout applies per blocking op (connect, each read)
            status, data = _attempt(url, min(_ATTEMPT_TIMEOUT, remaining))
            return {
                "name": name,
                "status": status,
                "data": data,
                "attempts": attempt + 1,
                "elapsed": time.perf_counter() - start,
            }
        except RetryableError as e:
            if attempt == _MAX_RETRIES:
                raise RetryableError(
                    f"gave up after {attempt + 1} attempts ({e})"
                ) from e
            delay = _BACKOFF_BASE * 2**attempt + random.uniform(0, 0.25)
            if time.perf_counter() + delay >= deadline:
                raise DeadlineExceeded(
                    f"stopped after {attempt + 1} attempts: retry would pass deadline ({e})"
                ) from e
            print(
                f"   ..  {name:<18} attempt {attempt + 1} failed ({e}); retry in {delay:.2f}s"
            )
            time.sleep(delay)


def main() -> dict:
    results: dict[str, dict] = {}
    print(
        f"cpu_count={os.cpu_count()} -> max_workers={_MAX_WORKERS} "
        f"({_CPU_RATIO:.0%}), attempt timeout={_ATTEMPT_TIMEOUT}s, "
        f"retries={_MAX_RETRIES}, deadline={_OVERALL_DEADLINE}s\n"
    )
    t0 = time.perf_counter()
    deadline = t0 + _OVERALL_DEADLINE

    # Not using `with`: its exit would block on stragglers past the deadline.
    pool = ThreadPoolExecutor(max_workers=_MAX_WORKERS)
    future_to_name = {
        pool.submit(fetch, name, url, deadline): name
        for name, (url, _) in _SOURCES.items()
    }
    try:
        # workers stop on their own at the deadline; small grace as a safety net
        for fut in as_completed(future_to_name, timeout=_OVERALL_DEADLINE + 1.0):
            name = future_to_name[fut]
            try:
                res = fut.result()  # re-raises worker exceptions
                summary = _SOURCES[name][1](res["data"])
                results[name] = {
                    "ok": True,
                    "elapsed": res["elapsed"],
                    "attempts": res["attempts"],
                    "summary": summary,
                }
                print(
                    f"[OK ] {name:<18} {res['elapsed']:.2f}s "
                    f"(try {res['attempts']})  {summary}"
                )
            except Exception as e:
                results[name] = {"ok": False, "error": f"{type(e).__name__}: {e}"}
                print(f"[ERR] {name:<18} {type(e).__name__}: {e}")
    except FuturesTimeout:
        for fut, name in future_to_name.items():
            if name not in results:
                fut.cancel()  # only cancels if not started yet
                results[name] = {"ok": False, "error": "overall deadline exceeded"}
                print(f"[TMO] {name:<18} overall deadline exceeded")
    finally:
        # don't block on threads still sleeping/reading; drop queued work
        pool.shutdown(wait=False, cancel_futures=True)

    wall = time.perf_counter() - t0
    serial = sum(r.get("elapsed", 0) for r in results.values())
    ok = sum(r["ok"] for r in results.values())
    print(
        f"\n{ok}/{len(results)} succeeded | wall time {wall:.2f}s "
        f"vs sum of successful request times {serial:.2f}s"
    )
    return results


if __name__ == "__main__":
    main()
