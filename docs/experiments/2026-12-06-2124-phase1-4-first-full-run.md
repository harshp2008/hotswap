# Experiment phase1-4-first-full-run

- **Date:** 2026-12-06   **Time:** 21:24:12 IST   **Duration:** 39 s
- **Host:** harsh  Linux-7.0.0-44-generic-x86_64-with-glibc2.39  Python 3.12.3
- **Commit tested:** `e905028` (Suite runner with sandbox trap, experiment recorder, bug log)
- **Revert commit hash (last state before this run):** `e905028`; its parent is `9b52abb`
- **Mode:** all tests run on throwaway areas under `/tmp/w11c-sandbox.*`; default mode dry-run; fake Drive only

## Counts (exact)

| tests run | passed | failed | errors | skipped |
|---|---|---|---|---|
| 329 | 329 | 0 | 0 | 0 |

pytest exit code: 0

| test file | run | failed |
|---|---|---|
| test_api | 7 | 0 |
| test_catalog | 14 | 0 |
| test_config | 30 | 0 |
| test_crash | 47 | 0 |
| test_edges | 21 | 0 |
| test_eviction_flow | 7 | 0 |
| test_faults | 24 | 0 |
| test_history | 11 | 0 |
| test_invariants | 12 | 0 |
| test_journal | 86 | 0 |
| test_policy | 45 | 0 |
| test_rebuild | 4 | 0 |
| test_remote_history | 20 | 0 |
| test_smoke_flow | 1 | 0 |

## Failures

none

## Real area (/mnt/hotswap)

- baseline check before the run: unchanged
- baseline check after the run: unchanged
- the tests never reference the real mount; this check only runs stat/ls/findmnt/df

## Bugs

7 bug(s) logged so far in `docs/BUGS.md` (the entries for this run are listed there).
