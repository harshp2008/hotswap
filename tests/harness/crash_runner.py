"""Child process for crash tests: re-open a throwaway Env, run ONE operation, print the result as JSON.

Run with HOTSWAP_CRASH_AT="point#n" to be SIGKILLed at that crash point (a real kill -9: no finally, no atexit).
usage: python -m tests.harness.crash_runner <env-root> <op> [container] [json-args]
"""
import json
import sys

from tests.harness import writesteps
from tests.harness.env import Env


def main() -> int:
    """Run one operation on an existing environment in this process, so that a crash point can kill it."""
    root, op = sys.argv[1], sys.argv[2]
    ref = sys.argv[3] if len(sys.argv) > 3 else None
    extra = json.loads(sys.argv[4]) if len(sys.argv) > 4 else {}
    traced = writesteps.install()          # write-step tracing (Stage 3): wrappers before the database is opened
    e = Env.open(root)
    e.start()
    if traced:
        writesteps.arm()                   # counted from here: the operation itself, not the daemon's start
    if op == "offload":
        r = e.offload(ref, **extra)
    elif op == "restore":
        r = e.restore(ref, **extra)
    elif op == "sync":
        r = e.svc.handle("sync", {"container": ref, "force": True} if ref else {"force": True})
    elif op == "overlap":                  # the daemon's own sync and a typed one at once (B82)
        from tests.harness.overlap import in_child
        r = in_child(e, ref, **extra)
    elif op == "tick":                     # one daemon tick (user-delete grace, remote deletes, recovery retries)
        r = e.svc.tick()
    elif op == "cmd":
        r = e.svc.handle(extra.pop("_cmd"), extra)
    else:
        raise SystemExit(f"unknown op {op}")
    e.svc.close()
    print(json.dumps(r, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
