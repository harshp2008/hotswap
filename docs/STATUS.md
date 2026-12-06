# Status

Last updated 2026-12-07, after the phase 5 / 6 / 5b run recorded in `docs/experiments/2026-12-07-0141-phase5-6-5b-final.md`
(485 tests run, 472 passed, 0 failed, 13 skipped: 1 seed-replay test and the 12 gated real-Drive tests). Branch
`phase5-6-5b` (not pushed); report: `docs/REPORT-phase5-6-5b.md`. Revert point: `0d6e74a`.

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

## Not built on purpose

- Phases 7 to 12: GUI, Nautilus extension, mount view, `go-live` (phase 11, your decision), restic snapshots, git catalog.
- Installing the systemd unit, `loginctl enable-linger` (sudo), and `hotswap setup-area` on the real partition: you do these.
  Nothing in any test run writes to `/mnt/hotswap`, `~/.local/share/applications` or `~/.local/bin` (checked before and after).
- Heroic is not installed on purpose; its four open behaviours stay unverified.

## To do next (needs your answers first, see the report)

1. Install the unit file and decide on `go-live` (phase 11); until then no hook runs automatically (D28).
2. Performance before real games: batch rclone calls (about 8 s per small upload, 6 s per download, 101 s to sync four files)
   and add `--contimeout`/`--timeout` (a dead proxy took 82 s to report Offline).
3. Decide the open points in `docs/REPORT-review.md`.
4. A GUI over the hook form (phase 7); the command-line form already works.

## Known limitations of the tests

- SIGKILL stops a process but does not lose the page cache, so a missing `fsync` would not show up. The code fsyncs the journal (SQLite `synchronous=FULL`), plan files, manifests and directories, but power loss itself is not simulated.
- The Drive is a fake (and a local folder through the real `rclone` binary) except for `tests/test_real_drive.py`, which ran once against a throwaway real folder. Real rate limits, outages and eventual consistency are still only modelled.
- Hooks and `.desktop` files were never displayed by a real desktop or run under systemd.
- Locking is `chmod 000` by the same user: it stops accidents and launchers, not the user or root.
- Several concurrent API clients are exercised lightly (one writer thread); there is no stress test. Races found in review
  (B10, B11) are fixed one by one; there is no global lock.
- The random test (`tests/test_random_ops.py`) runs 6 seeds by default; `HOTSWAP_RANDOM_SEEDS`, `HOTSWAP_RANDOM_STEPS` and
  `HOTSWAP_RANDOM_SEED_BASE` widen it.

## Bugs

See `docs/BUGS.md`: 27 found by the tests and fixed (B1 to B7 in phases 0 to 4, B8 to B22 in the review, B23 in phase 5, B24 and B25 in phase 6, B26 and B27 in phase 5b).
