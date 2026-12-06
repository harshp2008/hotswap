# Status

Last updated 2026-12-06, after the run recorded in `docs/experiments/2026-12-06-2127-phase1-4-final.md` plus later additions
(see the newest record in that folder for the exact counts of the last run).

## Done

| Phase | What | Evidence |
| --- | --- | --- |
| 0 | Machine checks, 1 GiB speed test on `HotSwap-TEST` only, baseline of the real partition | `docs/experiments/2026-12-06-2041-phase0-measure.md` |
| 1 | `hotswap` package: db (WAL, synchronous=FULL), journal + state machine, oplog with undo, history, scan, policy, offload, restore, lock, rclone, daemon, api (Unix socket 0600, JSON lines, events), cli. TOML config with every section parsed and validated (`keep`, `gui`, `log`, `history`, `catalog_git`, `snapshots` are only parsed). | `tests/test_config.py`, `test_journal.py`, `test_api.py`, `test_daemon_process.py` |
| 2 | Pure policy and a test for every worked-example row and edge case | `tests/test_policy.py` (39 functions, 45 cases) |
| 3 | Fake Drive and fake area harness with fault injection (kill at every journal step, failed transfer, wrong MD5, truncated upload, network drop, disk full, file changing mid-upload, unmounted area, clock jumps, symlink/dir replacement, odd names, two daemons, bad config reload). Filling a fake area past `low_free_gb` triggers eviction down to `target_free_gb`. | `tests/harness/`, `test_faults.py`, `test_eviction_flow.py` |
| 4 | Offload and restore transactions, crash-recovery table, Drive history layer 2 (history move before every overwrite/removal, `keep_days`, `max_gb`, newest version never purged, `auto_purge` toggle, `history-restore`), `rebuild`, API edge cases, invariants suite | `test_crash.py` (47 real SIGKILL cases), `test_history.py`, `test_invariants.py`, `test_rebuild.py`, `test_edges.py` |

## Not built on purpose (outside phases 0 to 4)

- Phases 5 to 12: launch wrapper (`hotswap run`), real-Drive throwaway container, GUI, Nautilus extension, mount view, systemd unit, `go-live`, restic snapshots, git catalog.
- Preparing the real partition (`.hotswap-area-id`, collections). Nothing in this run writes to `/mnt/hotswap`.

## To do next (needs your answers first, see the report)

1. Decide the points in `docs/REPORT-phase0-4.md` section "Decide before phase 5".
2. Phase 5: locking against a pretend game, `hotswap run`, handle check with real processes.
3. Phase 6: first real-network tests inside `HotSwap-TEST`.

## Known limitations of the tests

- SIGKILL stops a process but does not lose the page cache, so a missing `fsync` would not show up. The code fsyncs the journal (SQLite `synchronous=FULL`), plan files, manifests and directories, but power loss itself is not simulated.
- The Drive is a fake (and a local folder through the real `rclone` binary). Real Drive behaviour (rate limits, eventual consistency, duplicate names) is only modelled.
- Locking is `chmod 000` by the same user: it stops accidents and launchers, not the user or root.
- Several concurrent API clients are exercised lightly (one writer thread); there is no stress test.

## Bugs

See `docs/BUGS.md`: 7 found by the tests and fixed (B1 to B7).
