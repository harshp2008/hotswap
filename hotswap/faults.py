"""Crash points for fault injection.

Production code calls `crashpoint("name")` at every journal step. Normally this does nothing.

Environment (read once per process, used by the test harness child processes):
  HOTSWAP_CRASH_AT="name#n"   SIGKILL this process at the n-th hit (1-based) of crashpoint `name`
  HOTSWAP_CRASH_TRACE=path    append every hit name to this file (used to enumerate the points)

SIGKILL is used on purpose: no `finally`, no `atexit`, exactly like `kill -9` or a power cut for the process.
"""
from __future__ import annotations

import os
import signal

_target: tuple[str, int] | None = None
_counts: dict[str, int] = {}
_trace_path: str | None = None
_inproc_hook = None  # tests may set a callable(name) for in-process faults


def _load_env() -> None:
    global _target, _trace_path
    spec = os.environ.get("HOTSWAP_CRASH_AT")
    if spec:
        name, _, n = spec.partition("#")
        _target = (name, int(n or "1"))
    _trace_path = os.environ.get("HOTSWAP_CRASH_TRACE") or None


_load_env()


def set_hook(fn) -> None:
    """Call `fn(name)` at every crash point of this process (tests); None removes it."""
    global _inproc_hook
    _inproc_hook = fn


def crashpoint(name: str) -> None:
    """Mark a step where a test may interrupt or kill the process."""
    if _inproc_hook is not None:
        _inproc_hook(name)
    if _trace_path is None and _target is None:
        return
    n = _counts.get(name, 0) + 1
    _counts[name] = n
    if _trace_path is not None:
        with open(_trace_path, "a", encoding="utf-8") as fh:
            fh.write(f"{name}\n")
    if _target is not None and _target == (name, n):
        os.kill(os.getpid(), signal.SIGKILL)
