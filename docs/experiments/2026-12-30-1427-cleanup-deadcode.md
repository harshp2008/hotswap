# Experiment cleanup-deadcode

- **Date:** 2026-12-30   **Time:** 14:27:33 IST   **Duration:** 1900 s
- **Host:** harsh  Linux-7.0.0-56-generic-x86_64-with-glibc2.39  Python 3.12.3
- **Commit tested:** `6c899c0` (cleanup: drop unused imports, locals and helpers from the tests)
- **Revert commit hash (last state before this run):** `6c899c0`; its parent is `63e75ab`
- **Mode:** all tests run on throwaway areas under `/tmp/hotswap-sandbox.*`; modes observe/dry-run/live on throwaway data only; fake Drive and local-folder rclone only

## Machine

| | |
|---|---|
| hostname | `harsh` (HP Laptop 15-fd1xxx) |
| CPU | Intel(R) Core(TM) Ultra 7 155H, 16 cores, 22 threads |
| RAM | 22.9 GiB |
| OS | Ubuntu 24.04.5 LTS, GNOME Shell 46.0, kernel 7.0.0-56-generic |
| tools | Python 3.12.3, rclone v1.60.1-DEV |
| load when written | 3.60 / 6.40 / 6.94 (1 / 5 / 15 min) |

## Counts (exact)

| tests run | passed | failed | errors | skipped |
|---|---|---|---|---|
| 2260 | 2241 | 0 | 1 | 18 |

pytest exit code: 1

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
| test_b83_future_dated | 25 | 0 |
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
| test_fix_b91_b94 | 75 | 0 |
| test_fix_b96 | 25 | 0 |
| test_golive | 57 | 0 |
| test_handles | 1 | 0 |
| test_hardening_stage4 | 16 | 0 |
| test_heartbeat | 22 | 0 |
| test_history | 11 | 0 |
| test_history_restore_overlap | 63 | 0 |
| test_hooks | 40 | 0 |
| test_integrity_concurrency | 11 | 0 |
| test_integrity_crash_steps | 601 | 0 |
| test_integrity_daemon_kill | 7 | 0 |
| test_integrity_faults | 37 | 0 |
| test_integrity_fidelity | 17 | 0 |
| test_integrity_inuse | 23 | 0 |
| test_integrity_random | 5 | 0 |
| test_integrity_unverified | 13 | 0 |
| test_integrity_verify | 7 | 0 |
| test_invariants | 12 | 0 |
| test_journal | 103 | 0 |
| test_launch | 19 | 0 |
| test_lock_writers | 106 | 0 |
| test_modes | 16 | 0 |
| test_offline | 20 | 0 |
| test_packaging | 3 | 0 |
| test_pending_repair | 27 | 0 |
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
| test_set_back_notice | 31 | 0 |
| test_setup_area | 13 | 0 |
| test_smoke_flow | 1 | 0 |
| test_sync_overlap | 115 | 0 |
| test_unmanaged_folder | 5 | 1 |

## Failures

- `tests.test_unmanaged_folder::test_the_daemon_neither_scans_nor_touches_it[observe]`

## Real area (/mnt/hotswap)

- baseline check before the run: unchanged
- baseline check after the run: unchanged
- real home (launchers, ~/.local/bin, hotswap folders) before / after the run: unchanged / DIFFERS
- the tests never reference the real mount; this check only runs stat/ls/findmnt/df

## Bugs

97 bug(s) logged so far in `docs/BUGS.md` (the entries for this run are listed there).
