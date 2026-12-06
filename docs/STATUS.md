# Status

Last updated 2026-12-07, after the review run recorded in `docs/experiments/2026-12-07-0002-review-full-150seeds.md`
(542 tests run, 541 passed, 0 failed, 1 skipped: the single-seed replay test). Branch `review-fixes`; report:
`docs/REPORT-review.md`.

## Done

| Phase | What | Evidence |
| --- | --- | --- |
| 0 | Machine checks, 1 GiB speed test on `HotSwap-TEST` only, baseline of the real partition | `docs/experiments/2026-12-06-2041-phase0-measure.md` |
| 1 | `hotswap` package: db (WAL, synchronous=FULL), journal + state machine, oplog with undo, history, scan, policy, offload, restore, lock, rclone, daemon, api (Unix socket 0600, JSON lines, events), cli. TOML config with every section parsed and validated (`keep`, `gui`, `log`, `history`, `catalog_git`, `snapshots` are only parsed). | `tests/test_config.py`, `test_journal.py`, `test_api.py`, `test_daemon_process.py` |
| 2 | Pure policy and a test for every worked-example row and edge case | `tests/test_policy.py` (39 functions, 45 cases) |
| 3 | Fake Drive and fake area harness with fault injection (kill at every journal step, failed transfer, wrong MD5, truncated upload, network drop, disk full, file changing mid-upload, unmounted area, clock jumps, symlink/dir replacement, odd names, two daemons, bad config reload). Filling a fake area past `low_free_gb` triggers eviction down to `target_free_gb`. | `tests/harness/`, `test_faults.py`, `test_eviction_flow.py` |
| 4 | Offload and restore transactions, crash-recovery table, Drive history layer 2 (history move before every overwrite/removal, `keep_days`, `max_gb`, newest version never purged, `auto_purge` toggle, `history-restore`), `rebuild`, API edge cases, invariants suite | `test_crash.py` (47 real SIGKILL cases), `test_history.py`, `test_invariants.py`, `test_rebuild.py`, `test_edges.py` |

| review | Independent review of every delete/overwrite/lock path; 15 bugs fixed (B8 to B22); three modes `observe` / `dry-run` / `live` (D8); container state from the database only (D24); `hotswap setup-area` (D27); test sandbox `/tmp/hotswap-sandbox.*` with a marker-checked cleaner (D26); seeded random crash/fault test | `docs/REPORT-review.md`, `tests/test_review_adversarial.py`, `test_random_ops.py`, `test_modes.py`, `test_container_state.py`, `test_setup_area.py`, `test_sandbox_helper.py` |

## Not built on purpose (outside phases 0 to 4)

- Phases 5 to 12: launch wrapper (`hotswap run`), real-Drive throwaway container, GUI, Nautilus extension, mount view, systemd unit, `go-live`, restic snapshots, git catalog.
- Running `hotswap setup-area` on the real partition: the command exists and is tested on throwaway folders; the owner runs it
  (it asks y/n). Nothing in any test run writes to `/mnt/hotswap`.

## To do next (needs your answers first, see the report)

1. Decide the open points in `docs/REPORT-review.md` section "Decisions still open".
2. Phase 5: locking against a pretend game, `hotswap run`, handle check with real processes.
3. Phase 6: first real-network tests inside `HotSwap-TEST`.

## Known limitations of the tests

- SIGKILL stops a process but does not lose the page cache, so a missing `fsync` would not show up. The code fsyncs the journal (SQLite `synchronous=FULL`), plan files, manifests and directories, but power loss itself is not simulated.
- The Drive is a fake (and a local folder through the real `rclone` binary). Real Drive behaviour (rate limits, eventual consistency, duplicate names) is only modelled.
- Locking is `chmod 000` by the same user: it stops accidents and launchers, not the user or root.
- Several concurrent API clients are exercised lightly (one writer thread); there is no stress test. Races found in review
  (B10, B11) are fixed one by one; there is no global lock.
- The random test (`tests/test_random_ops.py`) runs 6 seeds by default; `HOTSWAP_RANDOM_SEEDS`, `HOTSWAP_RANDOM_STEPS` and
  `HOTSWAP_RANDOM_SEED_BASE` widen it.

## Bugs

See `docs/BUGS.md`: 22 found by the tests and fixed (B1 to B7 in phases 0 to 4, B8 to B22 in the review).
