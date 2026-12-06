# Status

Last updated 2026-12-07, after phase 6b. Final suite `docs/experiments/2026-12-07-0259-phase6b-final.md` (592 run, 576
passed, 0 failed, 16 skipped); real Drive 15 of 15 (`docs/experiments/2026-12-07-0335-phase6b-real-drive.md`). Branch
`phase6b` (not pushed); report: `docs/REPORT-phase6b.md`. Revert point: `105e580`.

## Done

| Phase | What | Evidence |
| --- | --- | --- |
| 0 | Machine checks, 1 GiB speed test on `HotSwap-TEST` only, baseline of the real partition | `docs/experiments/2026-12-06-2041-phase0-measure.md` |
| 1 | `hotswap` package: db (WAL, synchronous=FULL), journal + state machine, oplog with undo, history, scan, policy, offload, restore, lock, rclone, daemon, api (Unix socket 0600, JSON lines, events), cli. TOML config with every section parsed and validated (`keep`, `gui`, `log`, `history`, `catalog_git`, `snapshots` are only parsed). | `tests/test_config.py`, `test_journal.py`, `test_api.py`, `test_daemon_process.py` |
| 2 | Pure policy and a test for every worked-example row and edge case | `tests/test_policy.py` (39 functions, 45 cases) |
| 3 | Fake Drive and fake area harness with fault injection (kill at every journal step, failed transfer, wrong MD5, truncated upload, network drop, disk full, file changing mid-upload, unmounted area, clock jumps, symlink/dir replacement, odd names, two daemons, bad config reload). Filling a fake area past `low_free_gb` triggers eviction down to `target_free_gb`. | `tests/harness/`, `test_faults.py`, `test_eviction_flow.py` |
| 4 | Offload and restore transactions, crash-recovery table, Drive history layer 2 (history move before every overwrite/removal, `keep_days`, `max_gb`, newest version never purged, `auto_purge` toggle, `history-restore`), `rebuild`, API edge cases, invariants suite | `test_crash.py` (47 real SIGKILL cases), `test_history.py`, `test_invariants.py`, `test_rebuild.py`, `test_edges.py` |
| review | Independent review of every delete/overwrite/lock path; 15 bugs fixed (B8 to B22); three modes `observe` / `dry-run` / `live` (D8); container state from the database only (D24); `hotswap setup-area` (D27); test sandbox `/tmp/hotswap-sandbox.*` with a marker-checked cleaner (D26); seeded random crash/fault test | `docs/REPORT-review.md`, `tests/test_review_adversarial.py`, `test_random_ops.py`, `test_modes.py`, `test_container_state.py`, `test_setup_area.py`, `test_sandbox_helper.py` |
| 5 | `hotswap run` launch wrapper, pretend-game lock tests with real processes, pin and CLI coverage, systemd user unit file (not installed), `hotswap-before-launch` | `tests/test_launch.py`, `tests/test_pins_cli.py`, `tests/test_packaging.py`, `docs/experiments/2026-12-07-0045-stage1-phase5.md` |
| 6 | Real Drive in one throwaway folder (25 MB, removed with a verified listing); model compared with the real remote, timings and quirks recorded | `tests/test_real_drive.py` (gated), `docs/experiments/2026-12-07-0139-stage2-real-drive.md` |
| 5b | Onboarding/offboarding hooks, desktop entries, bin links, hash approval, reconciler, adoption watcher, `.meta` copy and rebuild (D28: automatic only in live mode) | `hotswap/hooks.py`, `tests/test_hooks.py` (40) |
| 6b | Batched transfers, bounded offline detection, `hotswap go-live` / `--check` / `--revoke` (D29 to D33) | `tests/test_batching.py`, `test_offline.py`, `test_golive.py` |

## Not built on purpose

- Phases 7 to 12: GUI, Nautilus extension, mount view, restic snapshots, git catalog.
- Installing the systemd unit, `loginctl enable-linger` (sudo), and `hotswap setup-area` on the real partition: you do these.
  Nothing in any test run writes to `/mnt/hotswap`, `~/.local/share/applications` or `~/.local/bin` (checked before and after).
- Heroic is not installed on purpose; its four open behaviours stay unverified.

## To do next

1. Your steps to go live (end of `docs/REPORT-phase6b.md`): config, install, a dry-run, then `hotswap go-live`. Not done.
2. Merge `phase6b` into `main` when you are happy with it.
3. Decide the open points in `docs/REPORT-review.md`.
4. A GUI over the hook form (phase 7).

## Known limitations of the tests

- SIGKILL stops a process but does not lose the page cache, so a missing `fsync` would not show up. The code fsyncs the journal (SQLite `synchronous=FULL`), plan files, manifests and directories, but power loss itself is not simulated.
- The Drive is a fake (and a local folder through the real `rclone` binary) except for `tests/test_real_drive.py`, which runs against a throwaway real folder. Real rate limits, outages and eventual consistency are still only modelled.
- Hooks and `.desktop` files were never displayed by a real desktop or run under systemd.
- Locking is `chmod 000` by the same user: it stops accidents and launchers, not the user or root.
- Several concurrent API clients are exercised lightly (one writer thread); there is no stress test. Races found in review
  (B10, B11) are fixed one by one; there is no global lock.
- The random test (`tests/test_random_ops.py`) runs 6 seeds by default; `HOTSWAP_RANDOM_SEEDS`, `HOTSWAP_RANDOM_STEPS` and
  `HOTSWAP_RANDOM_SEED_BASE` widen it.

## Bugs

See `docs/BUGS.md`: 31 found and fixed (B1 to B27 earlier, B28 to B31 in phase 6b). None open.
