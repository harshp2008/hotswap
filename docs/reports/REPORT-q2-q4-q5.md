# Report: q2-q4-q5 (two daemons, forward clock jumps, a manifest deleted by hand)

2026-12-07 to 12-08, branch `q2-q4-q5` off `main` (which was fast-forwarded to `integrity` first). Not pushed.
Revert point for the whole run: `054265a`.

## Unresolved: read this first

**Since closed:** 1 by D58 to D61 (run clock-offset); 3 kept as an accepted limit and 4 settled by D70 (B69 fixed in run hardening-bundle), both recorded in D88 on 2026-12-24. 2 is a known limit, listed in DESIGN.md.

1. **The forward-jump pause is weak protection.** It was built as specified: like the backwards case, it lasts until a tick
   sees a sane clock. The next tick, about 5 seconds later, sees the clock where it now is and lifts the pause, and the
   next cleaner check (within a minute) goes by the new date. If the clock stays 40 days ahead, every container then looks
   40 days idle. So what this run delivers is mainly **the notice and the log entry**, not protection. The in-use check, the
   6-hour recent-change window and verify-before-delete still apply, so the cost is an unwanted offload, not lost bytes.
   I did not pick a stronger rule myself. Two that would work:
   - take every detected jump off the idle time of all containers (survives restarts; a wrong clock changes nothing);
   - hold until the clock is back or you acknowledge the notice (simple; the cleaner stays off until you act).
   I recommend the first.
2. **A wrong date that arrives across a suspend or a reboot** cannot be told from real time. Across a reboot the daemon
   pauses once with an info notice. An RTC that jumps during suspend moves both clocks and is not seen at all.
3. **Two daemons started in the same instant** can both pass the start check. Each reads the heartbeat again before every
   delete batch, and the loser then deletes nothing, but there is a window of one read and one rename. A true lock on the
   area was ruled out by the requirement that nothing is held open there.
4. **A harmless leftover upload makes `rewrite_manifest` refuse** (B69, open; found by the campaign). An interrupted sync
   followed by a rename can leave an object on Drive that no row names. The command refuses and tells you which object, in
   which Drive folder; you move it out and run it again. I kept the strict rule because the same sign would show a database
   that has forgotten files. If you would rather it ignore unknown objects and only list them, that is a small change.

Nothing in this run required weakening verify-before-delete, the journal order, the lock logic, the go-live gate or the
mount guard, and none of them was changed.

## What changed

**Q2: heartbeat** (`hotswap/heartbeat.py`, D49, D50)

- `<area>/.hotswap-daemon`: database path, pid, host, wall time, boot id, CLOCK_BOOTTIME. Written at start, every tick, and
  every 20 s by a thread. Written by rename; no descriptor stays open.
- A daemon with another database refuses to start while it is under 3 minutes old, naming the database and pid.
- Every offload reads it again before the first delete and before each later batch; the empty-folder and disposable-folder
  removals check it too. Urgent notice `other_daemon`.
- Not part of any container, manifest, scan, verify or rebuild: it is a dotfile at the area root.
- Dry-run writes it, observe does not. One existing test (`test_modes.py::test_dry_run_is_additive_only`) now allows it.

**Q4: forward clock jumps** (D51 to D53)

- CLOCK_BOOTTIME against the wall clock on the same boot: a long suspend does not trigger, a clock set ahead does.
- Setting `[activity] clock_jump_hours` (default 24, minimum 1).
- Paused: cleaner, quota, `make-room`, a restore that needs room made, the continuation of a crashed offload. Manual
  offload works. Because of the last two, a restore just after a long power-off can be refused once with `clock_hold`;
  running it again works. A crashed offload whose continuation falls into a pause is not continued: its files stay local.

**Q5: `hotswap resolve <container> --action rewrite_manifest`** (D54)

- Writes the manifest with the same writer as B64's recovery, checks size and MD5 on Drive, then clears the flag and
  reports what is missing on Drive. Files really missing become LOST at the next restore.
- Refuses: LOCAL, another flag, dry-run, observe, in use, offline, or a Drive folder the database does not account for.
- One limit of that last check: if **none** of the files expected on Drive is there (for example a container whose single
  file was deleted together with the manifest), it refuses and the container stays flagged. There is nothing to restore
  from the live folder in that case; look in `hotswap history-list`.

**Your Q1, Q3 and the quarantine** are recorded as D55, D56, D57 and in DESIGN.md ("Accepted limits").

## Bugs (B65 to B69, `docs/BUGS.md`)

| id | what | status |
|---|---|---|
| B65 | two daemons with different databases could share an area | fixed |
| B66 | a clock set far ahead was accepted without a word | **partly fixed** (unresolved item 1) |
| B67 | a manifest deleted on Drive left the container unrestorable | fixed |
| B68 | writing a manifest could hide a LOST or UNVERIFIED flag (existing latent bug, found by the new tests) | fixed |
| B69 | an interrupted upload can leave an unnamed object on Drive (older than this run, found by the campaign) | **open** |

Decisions D49 to D57. The prompt said "D48+"; D48 was already used, so numbering starts at D49.

Tests were written first and seen failing. The `lost_files` half of B68 got its test after the fix; I checked that it
fails with the fix switched off.

## Counts

| | before (`054265a`) | after |
|---|---|---|
| full suite: run / passed / failed / errors / skipped | 1517 / 1499 / 0 / 0 / 18 | **1580 / 1562 / 0 / 0 / 18** |
| random campaign, 2000 seeds x 60 ops | 0 failed, 1028 s | **0 failed**, 1166 s |
| crash-state enumeration (in the suite) | 601 / 601 | 601 / 601 |
| real daemon kill -9, in the suite (3 seeds x 2) | 6 / 6 | 6 / 6 |
| real daemon kill -9, extra (seeds 100 to 119 x 2) | 40 / 40 | 40 / 40 |

The 63 new tests: `test_heartbeat.py` 22, `test_clock_jump.py` 18, `test_rewrite_manifest.py` 23. The first campaign run on
the finished code had 1 failure (seed 683, B69); the whole campaign was run again after the change.

The real area and the real home were identical to their baselines after each stage and before and after the final suite.

Records: `docs/experiments/2026-12-07-2304-q2q4q5-stage0-main.md`, `docs/experiments/2026-12-08-0018-q2q4q5-final.md`,
`docs/experiments/2026-12-08-q2q4q5-campaign-summary.md`.

## Still unproven

- No run against the real area, the real partition or real Drive. `rewrite_manifest`'s Drive check uses the fake Drive's
  MD5 and size; real `rclone lsjson --hash` gives the same fields, but this command has not run against it.
- The heartbeat has not been tried with a real suspend, a real reboot or a real `umount` (the test reads the daemon's
  `/proc` entries: no descriptor, working folder inside the area).
- CLOCK_BOOTTIME behaviour across suspend is the kernel's documented behaviour, tested here with injected clocks only.
- Two daemons on different machines sharing one area (a network mount) fall back to wall-clock age and are not tested.
