# Report: the history purge and the delete grace use the corrected clock

2026-12-08, branch `clock-purge-grace` off `main` (which was fast-forwarded to `clock-offset` first). Not pushed.
Final code: `40f1a78`. Revert point for the whole run: `a06a29d`.

## Read this first

**Unresolved**

1. **One campaign seed of 2000 still fails: 1706 (B78).** The bug is older than this run (the same happens on `main`). A
   Drive replace that failed leaves its operation open; if the file is then uploaded again and the folder partly offloaded
   before the next tick, recovery marks the verified file DIRTY inside the locked folder, where it is never synced. No bytes
   are affected, and a restore and sync clear it. I did not fix it: it is crash recovery, outside this change.
2. **The B70 repair you described does not work.** `hotswap go-live` refuses that state ("1 unfinished Drive operation(s)").
   The old test that says going live repairs it writes the go-live record directly. I did not change the go-live gate. The
   runbook note gives a repair that I tested instead: move `.hotswap-manifest.json.hotswap-tmp` in that container's Drive
   folder to the Drive trash, and dry-run writes the manifest again. B70 stays open with its expected-failure test.
3. **B75, open:** after the clock is set back, a running daemon stops checking free space until the date catches up or it
   restarts. Nothing is removed; the area can fill up.
4. **B76, open:** after a date that was wrong, `history-restore` without `--version` (or with `--at`) can offer an older
   version. `history-list` shows all of them.

**What can still end a limit early**

- **A date up to 24 hours ahead is not subtracted** (`clock_jump_hours`). The delete grace is 24 hours by default, so such
  a step can end it at once, and history can go up to a day early. An early grace end moves the Drive copy into history,
  where `keep_days` still applies.
- **After a jump that cannot be classified, 24 running hours accept the date**, and so does `clock-ok`. If the date is
  wrong, purge and grace follow it.

**Costs, all on the side of keeping**

- While the clock pause lasts, Drive history can grow past `max_gb`. On a laptop that is rarely running, the 24 hours can
  take a long time.
- A deletion or history version stamped while the date was ahead waits until the date has caught up.

The corrected age is never older than the plain wall-clock age, so neither removal can happen earlier than before this
change. Nothing weakened verify-before-delete, the journal order, the lock logic, the go-live gate or the mount guard.

## What changed

- **History purge** (`keep_days`, `max_gb`) and **delete grace** (single files and whole containers) measure time with the
  clock ledger, the same function idle time uses (D63).
- Both **do nothing during a clock pause** and log one notice per pause, across ticks and restarts. The purge that met a
  pause runs at the first tick after it (D64).
- In dry-run and observe they still remove nothing. This is tested, including after a revoke.

Bugs found on the way:

| bug | what | state |
|---|---|---|
| B73 | the purge could remove the **newest** version of a file, because a version written under a wrong date sorted as newer | fixed (D65) |
| B74 | after the clock was set back, a running daemon stopped scanning and purging | fixed |
| B77 | the ledger could read a stamp as days older than it was. Found by the new campaign invariant. The idle-time half of this was already in `main`: a container used minutes before could look 8 days idle | fixed (D66) |
| B75, B76, B78 | see "Read this first" | open |

Decisions D63 to D66. (You wrote D51+ and B71+; those ids were taken, so these are the next free ones.)

## Counts

"Before" is the code of `a06a29d`. The suite was rerun in this run's Stage 0; the other "before" figures are from the
clock-offset run on the same code.

| | before (`a06a29d`) | after (`40f1a78`) |
|---|---|---|
| full suite: run / passed / failed / errors / skipped | 1619 / 1600 / 0 / 0 / 19 | **1645 / 1626 / 0 / 0 / 19** (18 skipped, 1 expected failure: B70) |
| random campaign, 2000 seeds x 60 ops | 0 failed, 1483 s | **1 failed (seed 1706, B78)**, 1447 s |
| crash-state enumeration (in the suite) | 601 / 601 | 601 / 601 |
| real daemon kill -9, in the suite (3 seeds x 2) | 6 / 6 | 6 / 6 |
| real daemon kill -9, extra (seeds 100 to 119 x 2) | 40 / 40 | 40 / 40 |

**The new campaign invariant, I9:** no history version is purged, and no delete grace removes a Drive copy, before the
configured time has really passed (by the harness's own clock) or during a clock pause. In the final run it judged 42,042
purges, 11,672 grace removals and 9,187 objects of whole-container deletes.

**It can fail.** On 400 seeds, with the clock correction switched off, 284 failed on I9; with the pause switched off, 325
failed. Both were restored afterwards (checksums compared). Those two runs were made before the B77 fix.

The first campaign on the finished change (`cfab9df`) had 6 failures: five were B77, one B78.

## Real area and home

- `/mnt/hotswap`: identical to its baseline at every check.
- The committed **home baseline does not match**, as already at this run's Stage 0. The differences are only the
  modification times of the Claude, GSConnect and MIME desktop files, stamped 07:12 to 07:13, before this run. None is a
  hotswap file. I did not rewrite the baseline. (The clock-offset records say "unchanged" because those runs used a fresh
  baseline kept outside the repository.)

## Still unproven

- Injected clocks and the fake Drive only. No real suspend, reboot, clock step or dead hardware clock, and nothing against
  real Drive.

Records: `docs/experiments/2026-12-08-purgegrace-summary.md`, `docs/experiments/2026-12-08-1101-purgegrace-final.md`.
