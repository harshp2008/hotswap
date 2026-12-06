# Experiment stage0-main-merge

- **Date:** 2026-12-07   **Time:** 00:34:50 IST   **Duration:** 74 s
- **Host:** harsh  Linux-7.0.0-44-generic-x86_64-with-glibc2.39  Python 3.12.3
- **Commit tested:** `0d6e74a` (DESIGN: history/snapshots, GUI, desktop entries and hooks sections (re-export))
- **Revert commit hash (last state before this run):** `0d6e74a`; its parent is `e671dff`
- **Mode:** all tests run on throwaway areas under `/tmp/hotswap-sandbox.*`; modes observe/dry-run/live on throwaway data only; fake Drive and local-folder rclone only

## Counts (exact)

| tests run | passed | failed | errors | skipped |
|---|---|---|---|---|
| 398 | 397 | 0 | 0 | 1 |

pytest exit code: 0

| test file | run | failed |
|---|---|---|
| test_api | 8 | 0 |
| test_catalog | 14 | 0 |
| test_config | 30 | 0 |
| test_container_state | 5 | 0 |
| test_crash | 41 | 0 |
| test_daemon_process | 5 | 0 |
| test_edges | 21 | 0 |
| test_eviction_flow | 7 | 0 |
| test_faults | 24 | 0 |
| test_handles | 1 | 0 |
| test_history | 11 | 0 |
| test_invariants | 12 | 0 |
| test_journal | 86 | 0 |
| test_modes | 16 | 0 |
| test_policy | 45 | 0 |
| test_random_ops | 7 | 0 |
| test_rebuild | 4 | 0 |
| test_remote_history | 20 | 0 |
| test_review_adversarial | 25 | 0 |
| test_sandbox_helper | 2 | 0 |
| test_setup_area | 13 | 0 |
| test_smoke_flow | 1 | 0 |

## Failures

none

## Real area (/mnt/hotswap)

- baseline check before the run: unchanged
- baseline check after the run: unchanged
- the tests never reference the real mount; this check only runs stat/ls/findmnt/df

## Bugs

22 bug(s) logged so far in `docs/BUGS.md` (the entries for this run are listed there).
