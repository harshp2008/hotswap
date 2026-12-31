# Experiment steam-onboard-final-1

- **Date:** 2026-12-28   **Time:** 23:44:33 IST   **Duration:** 894 s
- **Host:** harsh  Linux-7.0.0-56-generic-x86_64-with-glibc2.39  Python 3.12.3
- **Commit tested:** `58a7104` (docs: Phase 7 live trial record, Heroic/Steam findings, STATUS and README updated) + uncommitted changes
- **Revert commit hash (last state before this run):** `58a7104`; its parent is `f927a23`
- **Mode:** all tests run on throwaway areas under `/tmp/hotswap-sandbox.*`; modes observe/dry-run/live on throwaway data only; fake Drive and local-folder rclone only

## Counts (exact)

| tests run | passed | failed | errors | skipped |
|---|---|---|---|---|
| 1801 | 1799 | 1 | 0 | 1 |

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
| test_pins_cli | 8 | 1 |

## Failures

- `tests.test_pins_cli::test_every_cli_subcommand_is_exercised`

## Real area (/mnt/hotswap)

- baseline check before the run: DIFFERS
- baseline check after the run: DIFFERS
- real home (launchers, ~/.local/bin, hotswap folders) before / after the run: DIFFERS / DIFFERS
- the tests never reference the real mount; this check only runs stat/ls/findmnt/df

## Bugs

97 bug(s) logged so far in `docs/BUGS.md` (the entries for this run are listed there).
