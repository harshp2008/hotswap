# Experiment sync-overlap-stage0-main

- **Date:** 2026-12-10   **Time:** 23:51:42 IST   **Duration:** 978 s
- **Host:** harsh  Linux-7.0.0-44-generic-x86_64-with-glibc2.39  Python 3.12.3
- **Commit tested:** `f3ca830` (hardening: Stage 7 counts and report (suite 1791, campaign 2000 x 60 with 0 failures, 40 daemon kills); cause of B81 corrected) + uncommitted changes
- **Revert commit hash (last state before this run):** `f3ca830`; its parent is `9a900f9`
- **Mode:** all tests run on throwaway areas under `/tmp/hotswap-sandbox.*`; modes observe/dry-run/live on throwaway data only; fake Drive and local-folder rclone only

## Counts (exact)

| tests run | passed | failed | errors | skipped |
|---|---|---|---|---|
| 1791 | 1773 | 0 | 0 | 18 |

pytest exit code: 0

| test file | run | failed |
|---|---|---|
| test_adopt_park_only | 7 | 0 |
| test_api | 8 | 0 |
| test_b69_leftover_uploads | 35 | 0 |
| test_b70_dry_run_repair | 19 | 0 |
| test_b75_cleaner_timer | 5 | 0 |
| test_b76_history_restore_order | 4 | 0 |
| test_b78_remote_ops | 22 | 0 |
| test_b80_partial_container | 23 | 0 |
| test_batching | 26 | 0 |
| test_catalog | 14 | 0 |
| test_clock_jump | 18 | 0 |
| test_clock_offset | 33 | 0 |
| test_clock_purge_grace | 25 | 0 |
| test_config | 33 | 0 |
| test_container_state | 5 | 0 |
| test_crash | 42 | 0 |
| test_daemon_process | 5 | 0 |
| test_decisions_golive | 36 | 0 |
| test_decisions_minor | 27 | 0 |
| test_decisions_unadopt | 16 | 0 |
| test_edges | 21 | 0 |
| test_eviction_flow | 7 | 0 |
| test_faults | 25 | 0 |
| test_golive | 57 | 0 |
| test_handles | 1 | 0 |
| test_hardening_stage4 | 16 | 0 |
| test_heartbeat | 22 | 0 |
| test_history | 11 | 0 |
| test_hooks | 40 | 0 |
| test_integrity_concurrency | 11 | 0 |
| test_integrity_crash_steps | 601 | 0 |
| test_integrity_daemon_kill | 6 | 0 |
| test_integrity_faults | 37 | 0 |
| test_integrity_fidelity | 17 | 0 |
| test_integrity_inuse | 23 | 0 |
| test_integrity_random | 5 | 0 |
| test_integrity_unverified | 13 | 0 |
| test_integrity_verify | 7 | 0 |
| test_invariants | 12 | 0 |
| test_journal | 103 | 0 |
| test_launch | 19 | 0 |
| test_modes | 16 | 0 |
| test_offline | 20 | 0 |
| test_packaging | 3 | 0 |
| test_pins_cli | 10 | 0 |
| test_policy | 45 | 0 |
| test_random_ops | 7 | 0 |
| test_rclone_stat | 2 | 0 |
| test_real_area_check | 17 | 0 |
| test_real_drive | 16 | 0 |
| test_rebuild | 4 | 0 |
| test_remote_history | 20 | 0 |
| test_restore_stop | 3 | 0 |
| test_review2 | 93 | 0 |
| test_review_adversarial | 25 | 0 |
| test_rewrite_manifest | 23 | 0 |
| test_sandbox_helper | 2 | 0 |
| test_scan_stats | 9 | 0 |
| test_setup_area | 13 | 0 |
| test_smoke_flow | 1 | 0 |
| test_unmanaged_folder | 5 | 0 |

## Failures

none

## Real area (/mnt/hotswap)

- baseline check before the run: unchanged
- baseline check after the run: unchanged
- real home (launchers, ~/.local/bin, hotswap folders) before / after the run: DIFFERS / DIFFERS
- the tests never reference the real mount; this check only runs stat/ls/findmnt/df

## Bugs

81 bug(s) logged so far in `docs/BUGS.md` (the entries for this run are listed there).

Note: the code under test was `main` (`f3ca830`). "+ uncommitted changes" are new test files of this run that were being
written meanwhile; none of them was collected (the counts are those of `main`: 1791).
