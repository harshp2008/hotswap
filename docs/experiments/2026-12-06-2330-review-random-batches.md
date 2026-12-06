# Experiment review-random-batches (runs made outside run_suite.sh)

- **Date:** 2026-12-06   **Time:** about 22:40 to 23:55 IST
- **Host:** harsh  Linux-7.0.0-44-generic-x86_64  Python 3.12.3
- **Code tested:** working tree on branch `review-fixes` on top of `4cb3d64` (the B19 to B22 fixes were being added
  between batches; they were committed afterwards as `4d5073e`)
- **Revert commit hash (last committed state before these runs):** `4cb3d64`
- **Mode:** throwaway areas under `/tmp/hotswap-sandbox.*`, fake Drive only. Command for each batch:
  `HOTSWAP_RANDOM_SEEDS=N HOTSWAP_RANDOM_STEPS=60 [HOTSWAP_RANDOM_SEED_BASE=B] python3 -m pytest tests/test_random_ops.py -q`

These batches were run directly with pytest (not through `scripts/run_suite.sh`) to find bugs quickly, so they have no
junit file; the counts below are copied from the pytest output.

| batch | seeds | steps | code state | run | passed | failed | what the failures were |
|---|---|---|---|---|---|---|---|
| 1 | 1000-1005 | 45 | before B19 | 6 | 0 | 1 (stopped at first, `-x`) | B19: file added after the scan hidden inside the locked container (seed 1000) |
| 2 | 1000-1149 | 60 | B19 fixed | 150 | 86 | 64 | almost all: a test bug (SYNCED files inside a locked PARTIAL container counted as unreadable; check relaxed to SYNCED/EVICTED with the Drive MD5 equal); then B20 (seed 1073) and B21 (seed 1065) |
| 3 | 1000-1149 | 60 | B19-B21 fixed | 150 | 148 | 2 | B22 (seeds 1041, 1123): crash inside the window + restore replaced a user's edit with the old Drive copy |
| 4 | 2000-2199 | 60 | B19-B22 fixed | 200 | 200 | 0 | - |

Each failing seed was replayed with `HOTSWAP_RANDOM_SEED=<seed> python3 -m pytest tests/test_random_ops.py -k one` until it
passed after the fix, and each bug got a targeted regression test (`test_b19_*` to `test_b22_*`) that was shown to fail
with only its fix reverted (in a scratch copy of the tree).

The final recorded run with all fixes, including seeds 1000-1149 again, is
`docs/experiments/2026-12-07-0002-review-full-150seeds.md` (542 run, 541 passed, 0 failed, 1 skipped).

## Real area (/mnt/hotswap)

Not referenced by these runs. The recorded run's before/after check (stat/ls/findmnt/df only) found it unchanged.
