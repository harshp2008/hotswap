# Report: clock offset (forward clock jumps are taken off idle time)

2026-12-08, branch `clock-offset` off `main` (which was fast-forwarded to `q2-q4-q5` first). Not pushed.
Revert point for the whole run: `ad92750`.

## Read this first

**A wrong date can still offload something early in three ways.**

1. **After a reboot, 24 hours of running accept a wrong date by themselves.** The daemon cannot tell a wrong date from
   real time there, so it holds automatic offloads and says so. If you do nothing, the hold ends after 24 running hours,
   and a date 40 days ahead then makes everything look 40 days idler. `clock-ok` on a wrong date does the same. This is the
   rule you specified. A stricter one would be to end this hold only on `clock-ok`.
2. **Steps of 24 hours or less are not subtracted** (`clock_jump_hours`), and they add up. One date 23 hours ahead lets a
   container go 23 hours early. Related corner: if several such small steps are later undone by one large step back, that
   step can cancel part of an older recorded fault, by at most the sum of the small steps.
3. **A wrong date set by the hardware clock during suspend** moves both clocks and looks like time asleep.

In all three, in-use, the 6-hour quiet window and verify-before-delete still apply: the cost is an unwanted offload, not
lost bytes.

**Also open**

- **The Drive history purge and the delete grace still follow the wall clock** (not changed here; they are not offloads).
  With a date 40 days ahead, the daily purge moves superseded history versions older than `keep_days` to the Drive trash,
  never the newest version of a file, and the grace for files you deleted ends at once.
- **B70, found by this run and already in `main`:** a daemon killed while replacing a manifest, then back in dry-run, cannot
  write the manifest again, so that container cannot be restored until you go live. No bytes are lost. I did not fix it:
  the fix lets dry-run overwrite a Drive object, which loosens a guard.
- **The first Stage 0 suite run was not green** (2 failures on unchanged `main`): one race in a test, now removed, and B70.
  The rerun of the same code passed, and I branched after that. The test that exposed B70 can fail again when its kill
  lands in that short window.
- **If you have already gone live, run `hotswap go-live` again:** `activity.clock_jump_hours` is now part of the record.

Nothing here required weakening verify-before-delete, the journal order, the lock logic, the go-live gate or the mount
guard. The go-live gate binds one setting more.

## What changed

`hotswap/clockguard.py` (new), table `clock_ledger`, D58 to D62.

- The clock is compared with `CLOCK_BOOTTIME` at every tick and before every command and job.
- **Ahead, same boot:** recorded and taken off idle time and the 6-hour window of everything last used before it. A long
  suspend moves both clocks and is not subtracted. As before, automatic offloads also pause until the next tick.
- **Set back:** recorded with a minus sign, which cancels what it undoes.
- **Cannot be told:** nothing subtracted; urgent notice; held until `hotswap resolve --action clock-ok` or 24 running hours.
  Time asleep or switched off hardly counts towards them. Manual offload works.
- `hotswap go-live --check` names `clock-ok` when a jump is unconfirmed.

**Where this differs from your wording.** You asked for the ledger entry to be closed or reversed on a correction. The
first version did that and had a hole that the new campaign invariant found (B71): used, clock set back a day, then 40 days
ahead, and nothing was subtracted. Now a step back is its own entry with a minus sign and old entries stay. Idle time is
still "now, minus last use, minus what was recorded after that use".

## Costs, all in the safe direction

- After a correction, whatever was used while the date was wrong looks just used until the date catches up.
- A laptop whose hardware clock loses the date, with the daemon starting before the network sets it, does not count the
  time it was switched off as idle (checked with injected clocks: 10 days off, 40 days idle where the truth is 50).
- A restore that needs room while a jump is recorded may now say `area_full` where it said `clock_hold`, because what was
  recently used is no longer a candidate at all.
- While a jump is unconfirmed, the idle days shown include it.

## Counts

| | before (`ad92750`) | after |
|---|---|---|
| full suite: run / passed / failed / errors / skipped | 1580 / 1562 / 0 / 0 / 18 | **1619 / 1600 / 0 / 0 / 19** (18 skipped, 1 expected failure: B70) |
| random campaign, 2000 seeds x 60 ops | 0 failed, 1166 s | **0 failed**, 1483 s |
| crash-state enumeration (in the suite) | 601 / 601 | 601 / 601 |
| real daemon kill -9, in the suite (3 seeds x 2) | 6 / 6 | 6 / 6 |
| real daemon kill -9, extra (seeds 100 to 119 x 2) | 40 / 40 | 40 / 40 (1323 s) |

The 39 new tests: `test_clock_offset.py` 33, two more go-live bound values in two parametrised tests (4), B70 (2).

Mutation check: with the ledger switched off, 109 of 400 campaign seeds fail on the new invariant; with it, none.

**Existing tests that I changed**

- `test_clock_jump.py`: after a reboot or without `CLOCK_BOOTTIME`, the notice is urgent and the hold stays (two tests);
  the restore-needs-room test uses a container that is really idle, so it still reaches the pause.
- The two lists of go-live bound settings: `clock_jump_hours` added.
- The in-use test named above: no longer depends on timing.
- The campaign harness: edited files carry the fake clock's time, a crash child continues the parent's clock exactly, and
  `settle()` clears `last_change_seen` where it used to move it back.

Records: `docs/experiments/2026-12-08-clockoffset-summary.md`, `docs/experiments/2026-12-08-0838-clockoffset-final.md`.

## Still unproven

- Injected clocks only. No real suspend, reboot, NTP step or dead hardware clock was tried.
- No run against the real area, the real partition or real Drive.
