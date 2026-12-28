# Status

**Update 2026-12-28: live on the real partition** (branch `steam-onboard`, record
`docs/experiments/2026-12-28-2319-phase7-live-trial-and-steam.md`). The clock hold after the reboot was cleared after the
date was checked against Google and Cloudflare; Metro verified (OK 57); `go-live --check` 10 x ok; `go-live`; `hotswap-trial`
offloaded, restored, verified (OK 5) and unregistered. Mode stays `live`. `hotswap steam add|remove|list` built and tested in
the sandbox (`tests/test_steam.py`); how to use it: `docs/HOW-TO-PLAY-NEW-GAME.md`. Revert point: `aafbefd`.

**2026-12-29:** final suite 2 on `f89ecb6`: 2250 run, 2232 passed, 0 failed, 18 skipped
(`docs/experiments/2026-12-29-0004-steam-onboard-final-2.md`). Pacify (Steam app 967050) moved with `hotswap steam add`:
118 files checked, 119 uploaded (5 973 750 230 bytes), verify OK; original kept as
`steamapps/common/.hotswap-old-Pacify`; its `compatdata` checksum unchanged. MetroLastLightRedux verified (OK 57) and
offloaded on the owner's yes: 56 of 56 files, 20 480 782 210 bytes freed (area 30 -> 48.6 GiB free). hotswapd now runs
as the systemd user unit (enabled, active, linger on) with a local wait-for-mount drop-in; phase 8 done.

Last updated 2026-12-20, after run fix-b91-b94. Final suites: `docs/experiments/2026-12-20-0956-fix-b91-b94-final-3.md` and
`docs/experiments/2026-12-20-0956-fix-b91-b94-final-4.md` (2234 / 2216 / 0 / 0 / 18 and 2234 / 2216 / 0 / 0 / 18: run / passed / failed / errors / skipped).
Update 2026-12-24: `fix-b91-b94` is now fast-forward merged, so `main` is at `6dd795f`; the repository is on GitHub (`harshp2008/hotswap`, every branch pushed). Before that, `main` was at `21d7ac4` (`lock-writers` merged); report:
`docs/REPORT-fix-b91-b94.md`. Revert point: `21d7ac4`. Campaign 2000 x 60 on the final code: 0 failed, 1226 s; daemon kills: 40 / 40.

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
| review2 | Second adversarial review (verify-before-delete, offline, go-live, hooks): 8 bugs fixed (B32 to B39), seeded random verify-before-delete test, random names through the real rclone binary, 150 x 60 random crash/fault run; two open questions | `docs/REPORT-review2.md`, `tests/test_review2.py`, `docs/experiments/2026-12-07-review2-summary.md` |
| decisions-tuning | Q1 and Q2 decided and built (D34, D35); bad folder names re-checked, form name clashes refused, restores stop on revoke (B40 to B45); `hotswap scan-stats` (D36); real-Drive transfer sweep, `transfers` stays 4 (D37) | `docs/REPORT-decisions-tuning.md`, `tests/test_decisions_*.py`, `test_scan_stats.py`, `docs/experiments/2026-12-07-decisions-tuning-summary.md` |
| phase7-prep | `phase6b`, `review2`, `decisions-tuning` merged into `main`; adopted launchers park only (D38); a revoke stops a restore within seconds (B46); tests held back to dry-run fail (D39); phase 7 runbook written, not run | `docs/REPORT-phase7-prep.md`, `docs/PHASE7-RUNBOOK.md` |
| integrity | B47 fixed (UNVERIFIED state, D41) and B48 to B64; `hotswap verify`; fidelity round trips (mtimes, xattrs/ACLs, holes kept; hard links refused); fault table; kill after every write step (601 cases, kill / lost fsync / lost commit); real daemon kill -9 (46 cases); hard in-use check incl. other namespaces (D45 to D47); concurrency; random campaign 2000 x 60 with invariants I1 to I7 (0 failed on the final code); quarantine designed, not built; five open questions | `docs/REPORT-integrity-campaign.md`, `tests/test_integrity_*.py`, `docs/experiments/2026-12-07-integrity-campaign-summary.md` |
| q2-q4-q5 | Area heartbeat against two daemons with different databases (D49, D50); pause and notice on a forward clock jump, told apart from suspend by CLOCK_BOOTTIME (D51 to D53, **weak: lasts one tick**); `hotswap resolve --action rewrite_manifest` (D54); owner's decisions on Q1, Q3 and the quarantine recorded (D55 to D57); B65 to B68; campaign 2000 x 60 with the new operations, 0 failed | `docs/REPORT-q2-q4-q5.md`, `tests/test_heartbeat.py`, `test_clock_jump.py`, `test_rewrite_manifest.py`, `docs/experiments/2026-12-08-q2q4q5-campaign-summary.md` |
| clock-offset | Detected forward clock jumps are taken off idle time and the quiet window (ledger of signed steps, D58, D59); a jump that cannot be classified holds automatic offloads until `hotswap resolve --action clock-ok` or 24 running hours (D60, D61); `clock_jump_hours` bound to go-live (D62); invariant I8 in the campaign; B71, B72 fixed, B66 completed, B70 open; campaign 2000 x 60, 0 failed | `docs/REPORT-clock-offset.md`, `tests/test_clock_offset.py`, `docs/experiments/2026-12-08-clockoffset-summary.md` |
| clock-purge-grace | History purge and delete grace measure time with the clock ledger (D63) and wait in a clock pause, one notice per pause (D64); newest history version kept by name and by counter (D65); ledger stretch ends are not exact (D66); invariant I9 in the campaign; B73, B74, B77 fixed, B75, B76, B78 open; campaign 2000 x 60, 1 failed (seed 1706, B78) | `docs/REPORT-clock-purge-grace.md`, `tests/test_clock_purge_grace.py`, `docs/experiments/2026-12-08-purgegrace-summary.md` |
| b78-b75 | Recovery reconciles an open Drive operation with the live object, the history copy and the record, and never marks DIRTY inside a lock (D67; B78, B79); an offload that must upload a file first is cancelled before any delete (B80); the cleaner runs on a monotonic clock (D68, B75); `history-restore` refuses to guess after a wrong date (D69, B76); campaign 2000 x 60, 0 failed | `docs/REPORT-b78-b75.md`, `tests/test_b78_remote_ops.py`, `test_b75_cleaner_timer.py`, `test_b76_history_restore_order.py`, `docs/experiments/2026-12-08-b78b75-summary.md` |
| hardening-bundle | Every upload is written down before its transfer and recovery moves its own leftover to history (B69, D70); dry-run finishes a killed manifest replace (B70, D71); an offload of an already locked container is cancelled before any delete when Drive cannot vouch for a file (B80, D72); runbook rehearsed again and corrected; `_unmanaged` on the real partition left alone (tested) and ignored by the real-area check (D73); B81 found, open | `docs/REPORT-hardening-bundle.md`, `tests/test_b69_leftover_uploads.py`, `test_b70_dry_run_repair.py`, `test_b80_partial_container.py`, `test_hardening_stage4.py`, `test_unmanaged_folder.py`, `test_real_area_check.py`, `docs/experiments/2026-12-10-hardening-summary.md` |
| sync-overlap | A typed `hotswap sync` never runs beside the daemon's own sync (B82, D74); the "nothing can be offloaded" notice names a clock set-back, the folders and the date (D75); `hotswap verify` knows `PENDING_REPAIR` (D76); a failing daemon-kill test keeps its sandbox and evidence; campaign step `overlap`; B83, B84 found, open | `docs/REPORT-sync-overlap.md`, `tests/test_sync_overlap.py`, `test_set_back_notice.py`, `test_pending_repair.py`, `tests/harness/overlap.py`, `killproof.py`, `docs/experiments/2026-12-11-sync-overlap-summary.md` |
| b83-b84 | A change dated in the future is uploaded as soon as it is stable, and still counts as recent for the cleaner (B83, D77); `history-restore` takes turns with the daemon's syncs (B84, D78); every command checked for running beside the daemon: 9 of 32 still can, B85 to B89 found, B90 a side effect, all open; campaign steps `future-save` and `overlap-restore` | `docs/REPORT-b83-b84.md`, `tests/test_b83_future_dated.py`, `test_history_restore_overlap.py`, `tests/harness/audit_probe.py`, `mutate.py`, `docs/experiments/2026-12-20-b83b84-summary.md` |
| lock-writers | The nine commands that still ran beside the daemon take turns with it (B85 to B89, D79); `history-restore` stops when the file changed while it waited (B90, D80); the small writes and the other actions of `resolve`, `undo` and `hook` forced beside the daemon: B91 to B95 found, open; campaign step `overlap-command` | `docs/REPORT-lock-all-writers.md`, `tests/test_lock_writers.py`, `tests/harness/audit_probe_small.py`, `mutations_lock_writers.json`, `docs/experiments/2026-12-20-lockwriters-summary.md` |
| fix-b91-b94 | `history-restore` keeps a file that was saved while it worked (B91, D81); `touch` and `hotswap run` cancel a planned automatic offload (B92, D82); `notices --ack` marks only what it showed (B93, D83); a command whose client went away before its turn does nothing (B94, D84); B96, B97 found, open; campaign steps `restore-save`, `planned-use`, `ack`, `client-gone` | `docs/REPORT-fix-b91-b94.md`, `tests/test_fix_b91_b94.py`, `tests/harness/audit_probe_fixes.py`, `mutations_b91_b94.json`, `docs/experiments/2026-12-20-fix-b91-b94-summary.md` |
| steam-onboard | Phase 7 live trial on `/mnt/hotswap` and the real Drive (the throwaway container only); `hotswap steam add/remove/list`: checked copy of a Steam/Heroic-Steam game into `Games/`, symlink back, register, sync, verify, and the reverse; saves in `compatdata` shown unchanged through offload and restore (sandbox) | `docs/experiments/2026-12-28-2319-phase7-live-trial-and-steam.md`, `tests/test_steam.py`, `docs/HOW-TO-PLAY-NEW-GAME.md` |

## Not built on purpose

- Phases 8 to 12: GUI, Nautilus extension, mount view, restic snapshots, git catalog.
- Packed mode for trees of many small files: only measured.
  Nothing in any test run writes to `/mnt/hotswap`, `~/.local/share/applications` or `~/.local/bin` (checked before and after).
- Your Wine game setup in `/mnt/hotswap/_unmanaged` is outside hotswap. Heroic: it cannot restore an offloaded game on launch (its file checks run before launch options, see the steam-onboard record): restore by hand. Updates, verify and uninstall of a symlinked Steam game are not yet seen on a real game.

## To do next

1. **Your steps:** the real save test with Pacify and the first real `hotswap steam add` (steps in the steam-onboard record
   and `docs/HOW-TO-PLAY-NEW-GAME.md`); then runbook 4.9 (remove the trial folder and launcher) when you like.
2. The real save test with Pacify (offload, restore, compare the `compatdata` checksum): needs your yes.
3. Build the quarantine before the first container that holds irreplaceable data (D57).
4. Decide the three questions of `docs/REPORT-fix-b91-b94.md`: `history-restore` while a program has the file open (B96), the last
   microseconds before the replacement (B97), and Ctrl-C on commands that queue a job. None blocks step 1. After the first real run,
   look whether B81 showed. Still open from before: `docs/REPORT-q2-q4-q5.md` (3 and 4) and `docs/REPORT-review.md`.
5. A GUI over the hook form.

## Known limitations of the tests

- SIGKILL stops a process but does not lose the page cache. Since the integrity campaign, the write-step crash tests also undo every directory operation not followed by a directory fsync, and the last database commit; torn writes inside a file, reordering across files and firmware that lies about flushes are still not modelled.
- The Drive is a fake (and a local folder through the real `rclone` binary) except for `tests/test_real_drive.py`, which runs against a throwaway real folder. Real rate limits, outages and eventual consistency are still only modelled.
- Hooks and `.desktop` files were never displayed by a real desktop or run under systemd.
- Locking is `chmod 000` by the same user: it stops accidents and launchers, not the user or root.
- Several concurrent API clients are exercised lightly (one writer thread); there is no stress test. Races found in review
  (B10, B11) are fixed one by one. One lock covers the worker's jobs, its ticks and every command that changes containers or Drive
  (D74, D78, D79). Six commands with one small write of their own do not take it (Stage 4 in `docs/REPORT-lock-all-writers.md`).
- The random test (`tests/test_random_ops.py`) runs 6 seeds by default; `HOTSWAP_RANDOM_SEEDS`, `HOTSWAP_RANDOM_STEPS` and
  `HOTSWAP_RANDOM_SEED_BASE` widen it (150 x 60 ran once in review2). The integrity random test
  (`tests/test_integrity_random.py`, adds rot, in-use, clock jumps, stale listings) runs a few seeds in the suite;
  `python3 -m tests.harness.campaign` runs it wide (2000 x 60 ran in the integrity campaign). The verify-before-delete random test
  (`tests/test_review2.py`) runs 40 seeds; `HOTSWAP_RV2_BASE` / `HOTSWAP_RV2_SEEDS` / `HOTSWAP_RV2_SEED` widen or pin it.
- rclone's silent name skips (B35) were measured on rclone 1.60.1; another version may skip other names.
- A hook child that leaves its session (`setsid`) is no longer waited for, but it is not killed (that needs a cgroup).

## Bugs

See `docs/BUGS.md`: 97 found, 93 fixed, 4 open:

- B81: after a daemon was killed, `hotswap verify` can list hotswap's own scratch manifest as `EXTRA` until the next sync
  that is due. No file is affected. Kept as built (owner's D2): **watch after the first real run**.
- B95: a waiting command is not always next when many jobs are queued. Only costs waiting time; kept as built (owner's choice).
- B96: a program that keeps a file open during `history-restore --replace-local` and writes to it later loses that save.
- B97: a save in the few microseconds between the last look of `history-restore` and its rename is replaced.
