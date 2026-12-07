# Experiment decisions-tuning-final

- **Date:** 2026-12-07   **Time:** 12:09:06 IST   **Duration:** 260 s
- **Host:** harsh  Linux-7.0.0-44-generic-x86_64-with-glibc2.39  Python 3.12.3
- **Commit tested:** `22fc2c1` (decisions-tuning: B42 unmarking a flagged folder clears its flag, so it cannot hold up go-live) + uncommitted changes
- **Revert commit hash (last state before this run):** `22fc2c1`; its parent is `9845214`
- **Mode:** all tests run on throwaway areas under `/tmp/hotswap-sandbox.*`; modes observe/dry-run/live on throwaway data only; fake Drive and local-folder rclone only

## Counts (exact)

| tests run | passed | failed | errors | skipped |
|---|---|---|---|---|
| 764 | 747 | 1 | 0 | 16 |

pytest exit code: 1

| test file | run | failed |
|---|---|---|
| test_api | 8 | 0 |
| test_batching | 26 | 0 |
| test_catalog | 14 | 0 |
| test_config | 30 | 0 |
| test_container_state | 5 | 0 |
| test_crash | 42 | 0 |
| test_daemon_process | 5 | 0 |
| test_decisions_golive | 28 | 0 |
| test_decisions_minor | 26 | 0 |
| test_decisions_unadopt | 16 | 0 |
| test_edges | 21 | 0 |
| test_eviction_flow | 7 | 0 |
| test_faults | 25 | 0 |
| test_golive | 57 | 0 |
| test_handles | 1 | 0 |
| test_history | 11 | 0 |
| test_hooks | 40 | 0 |
| test_invariants | 12 | 0 |
| test_journal | 86 | 0 |
| test_launch | 19 | 0 |
| test_modes | 16 | 0 |
| test_offline | 20 | 0 |
| test_packaging | 3 | 0 |
| test_pins_cli | 10 | 1 |
| test_policy | 45 | 0 |
| test_random_ops | 7 | 0 |
| test_rclone_stat | 2 | 0 |
| test_real_drive | 15 | 0 |
| test_rebuild | 4 | 0 |
| test_remote_history | 20 | 0 |
| test_review2 | 93 | 0 |
| test_review_adversarial | 25 | 0 |
| test_sandbox_helper | 2 | 0 |
| test_scan_stats | 9 | 0 |
| test_setup_area | 13 | 0 |
| test_smoke_flow | 1 | 0 |

## Failures

- `tests.test_pins_cli::test_every_cli_subcommand_is_exercised`

## Real area (/mnt/hotswap)

- baseline check before the run: unchanged
- baseline check after the run: unchanged
- real home (launchers, ~/.local/bin, hotswap folders) before / after the run: unchanged / unchanged
- the tests never reference the real mount; this check only runs stat/ls/findmnt/df

## Bugs

45 bug(s) logged so far in `docs/BUGS.md` (the entries for this run are listed there).
