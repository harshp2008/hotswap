"""Integrity campaign, Stage 5: run tests/test_integrity_random.py seeds on every core, outside pytest.

Each seed runs in its own throwaway sandbox (`/tmp/hotswap-sandbox.XXXXXX`, marker-checked, created and removed by
tests/harness/sandbox.py; HOME and the XDG folders point inside it). A passing seed's sandbox is removed at once; a
failing seed's sandbox is kept for inspection and named in the output. One JSON line per seed goes to --out.

usage:  python3 -m tests.harness.campaign --seeds 2000 --base 0 --steps 60 --jobs 20 --out results.jsonl
replay: HOTSWAP_IRANDOM_SEED=<seed> HOTSWAP_IRANDOM_STEPS=<steps> python3 -m pytest tests/test_integrity_random.py -k one
"""
from __future__ import annotations

import argparse
import collections
import json
import multiprocessing as mp
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tests.harness import sandbox as _sb  # noqa: E402

XDG = (("HOME", "home"), ("XDG_DATA_HOME", "xdg/data"), ("XDG_CONFIG_HOME", "xdg/config"),
       ("XDG_STATE_HOME", "xdg/state"), ("XDG_CACHE_HOME", "xdg/cache"), ("XDG_RUNTIME_DIR", "xdg/run"))


def one(task: tuple[int, int]) -> dict:
    """Run one seed of the random campaign in its own sandbox."""
    seed, steps = task
    sb = _sb.create()
    os.environ["HOTSWAP_SANDBOX"] = sb
    os.environ["HOTSWAP_SANDBOX_OWNER"] = str(os.getpid())
    for var, sub in XDG:
        d = os.path.join(sb, sub)
        os.makedirs(d, mode=0o700, exist_ok=True)
        os.environ[var] = d
    from tests.test_integrity_random import run_seed
    t0 = time.time()
    out = {"seed": seed, "steps": steps}
    try:
        r = run_seed(seed, steps)
        kinds = collections.Counter()
        for line in r.log:
            words = line.split()
            if len(words) >= 2 and words[0].isdigit():
                kinds[words[1]] += 1
            elif words[:1] == ["fault:"]:
                kinds["fault"] += 1
            if "in a child killed at" in line:
                kinds["sigkill_child"] += 1
        out.update(ok=True, ops=dict(kinds), purged=r.n_purged, expired=r.n_expired, whole=r.n_whole)     # what I9 judged
    except BaseException as x:                                  # noqa: BLE001 - every failure is a result
        out.update(ok=False, error=str(x)[-4000:], sandbox=sb)
    out["secs"] = round(time.time() - t0, 2)
    if out["ok"]:
        ok, why = _sb.remove(sb)
        if not ok:
            out["sandbox_left"] = f"{sb}: {why}"
    return out


def main(argv=None) -> int:
    """Run many seeds in parallel and report the failures."""
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--seeds", type=int, default=2000)
    ap.add_argument("--base", type=int, default=0)
    ap.add_argument("--steps", type=int, default=60)
    ap.add_argument("--jobs", type=int, default=max(1, (os.cpu_count() or 2) - 2))
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    tasks = [(a.base + i, a.steps) for i in range(a.seeds)]
    fails, done, t0 = [], 0, time.time()
    with open(a.out, "a") as fh, mp.get_context("fork").Pool(a.jobs, maxtasksperchild=25) as pool:
        for res in pool.imap_unordered(one, tasks):
            fh.write(json.dumps(res) + "\n")
            fh.flush()
            done += 1
            if not res["ok"]:
                fails.append(res["seed"])
                print(f"FAIL seed {res['seed']} (sandbox kept: {res.get('sandbox')})", flush=True)
            if done % 100 == 0:
                print(f"{done}/{len(tasks)} seeds, {len(fails)} failed, {time.time() - t0:.0f} s", flush=True)
    print(f"done: {done} seeds x {a.steps} ops, {len(fails)} failed {sorted(fails)}, {time.time() - t0:.0f} s",
          flush=True)
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
