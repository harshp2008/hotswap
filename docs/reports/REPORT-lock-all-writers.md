# Report: every command that writes now takes turns with the daemon

2026-12-20, branch `lock-writers` off `main` (`2d21080`). Not pushed, not merged.
**Revert point for the whole run: `2d21080`.**

## Read this first

**B85 to B89 are fixed.** `scan`, `rebuild`, `hook upload`, `keep`, `unkeep`, `undo`, `unregister`, `resolve` and `register` now
wait for the daemon to finish what it is doing, and then run. It is the same waiting as for a typed `sync`.

**What you will notice:** such a command sometimes answers only after the daemon's current upload. That is normal; leave it.
After 60 minutes it gives up with `[busy]` and has done nothing. The wait is for the whole daemon, not for one folder: `keep` on
one game also waits for the upload of another.

**B90 is fixed.** If the file was saved while `history-restore` waited, it stops with "the file changed meanwhile ... Ask again" and
changes nothing. This also means: two restores of the same file typed right after each other, the second one stops.

**Stage 4 found five new problems (B91 to B95).** That is more than two, so I listed them and fixed none, as you asked. One can lose
a save (B91); the others are annoying, not dangerous.

**Before your first real run:** merge this branch. In step 4.7 of the runbook, close the program that writes the file before
you type `history-restore` (B91).

**Needs your decision**

1. **B91: a save made while `history-restore` is already at work is lost.** Example: you type
   `history-restore --replace-local` for a 2 GB save file. Nothing is in the way, so it starts at once and downloads the old version
   for a minute. The game saves in that minute. Then the old version replaces that save, and no copy of it is on Drive. B90 only
   covers the time *before* the command starts. It was like this before this run too.
   *Options:* (A) leave it, and close the game first. (B) **Recommended:** look at the file once more right before replacing it; if
   it changed, keep your save and say so. The next sync then uploads it, and the old version stays in the history.
2. **B92 to B95: fix them, or leave them?** Example for B94: you type `hotswap unregister`, it waits, you change your mind and press
   Ctrl-C. A minute later the folder is unregistered all the same. *Options:* (A) leave all four. (B) **Recommended:** fix B92, B93
   and B94 together with B91 in one small run, and leave B95, which only costs waiting time.

**B81** stays open, "watch after the first real run". **D2 was not widened.**

**Nothing weakened** verify-before-delete, the journal order, the lock logic, the go-live gate or the mount guard.

## Counts

| | before (`main`, `2d21080`) | after (this branch, code `ca9e956`) |
|---|---|---|
| full suite: run / passed / failed / errors / skipped | 2053 / 2035 / 0 / 0 / 18, 1078 s | 2159 / 2141 / 0 / 0 / 18, 1244 s, and 2159 / 2141 / 0 / 0 / 18, 1254 s (2) |
| random campaign, 2000 seeds x 60 steps | 0 failed, 1342 s (1) | 0 failed, 1368 s |
| daemon kills, seeds 100 to 119 x 2 | 40 / 40 (1) | 40 / 40 |
| the new tests (`tests/test_lock_writers.py`) | 69 of 106 failed | 106 of 106 pass |
| mutation checks | | 21 of 21 caught |

(1) Recorded in the last run at `46e6db1`. Since then only three ticks in `tests/harness/audit_probe.py` changed, which no test uses.
The campaign has a new step and a longer one, so the same seed number no longer makes the same steps as before.
(2) The two final suites ran at the same time, so their duration cannot be compared with the first one.

## The nine commands (D79)

All use the helper `_turn` in `hotswap/service.py` that `history-restore` already used; there is no second lock.

| command | waits | does not wait |
|---|---|---|
| `scan`, `register`, `unregister` | always | |
| `rebuild` | when it writes | `--dry` |
| `hook` | `upload`, `form`, `reset`, `approve` | all other operations; also in observe mode |
| `keep`, `unkeep` | when something changes | already pinned, or not pinned |
| `undo` | rename, mark, unmark, pin, unpin | of an offload or a restore: it only queues a job |
| `resolve` | all actions on a container | `clock-ok` |

A request that has to be refused is refused at once, and asked again after the wait. `keep` typed during an offload waits, pins the
container, and says that it is offloaded and how to get it back.

**Can they block each other for ever?** No, for this reason: a command that has its turn never waits for a job of the daemon.
`resolve --action restore` is the only one of the nine that waits for a job, and it does so after giving its turn back. The daemon
runs hook scripts while it has the turn, and those call `hotswap hook desktop-entry` and `bin-link`, so these two never wait. Each
of these rules has a test and a mutation. One limit stays: a hook script that itself types one of the nine waits for its own job
until the hook's time limit (60 s), as with `sync` since D74.

**Is the command line patient enough?** Yes: it waits 2 hours for an answer, the turn at most 1 hour. Tested for all nine.

`rebuild` can take long, and the daemon's ticks wait for it meanwhile. Its sign of life for other computers has its own thread and
goes on.

## B90 (D80)

When `history-restore` is typed it notes which file is there. When its turn comes it looks again before it does anything. A file that
was saved, replaced, deleted or created meanwhile stops it, also when size and date are the same. A file that hotswap itself offloaded
meanwhile does not. The old test for two restores in a row expected both to run; it now expects the second to be refused.

## Tests, mutations, campaign

`tests/test_lock_writers.py`, 106 tests. On the unchanged code 69 fail (raw output: `../experiments/2026-12-20-lockwriters-before.txt`);
the other 37 check things that were right and have to stay right. Mutations: 21 of 21 caught, one for each of the nine commands, three
for blocking, four for asking again, one for the command line, four for B90.

Campaign: the new step `overlap-command` runs one of the nine beside the daemon, either one first; `overlap-restore` now also saves the
file at random during the wait. With the nine fixes switched off 30 of 40 seeds fail, with the B90 check off 10 of 40.

## Stage 4: what was only read last time, now forced beside the daemon

`python3 -m tests.harness.audit_probe_small`; raw output in `../experiments/2026-12-20-lockwriters-stage4-probe.txt`.

| command | what happened | |
|---|---|---|
| `touch` | beside a sync: fine. After the cleaner made its list: accepted, offloaded all the same | B92 |
| `launch` (used by `hotswap run`) | after the cleaner made its list: the same | B92 |
| `notices --ack` | a notice that arrives in between is marked as read and never shown | B93 |
| `cancel` | at four steps of an offload: before the delete the folder stays as it was; after it, the offload is finished. Beside a sync: the sync finishes | |
| `go-live`, `--revoke`, `reload` | beside a tick or an offload: a revoke and a reload to dry-run stop the offload, nothing deleted | |
| `resolve`: `restore`, `confirm_delete`, `reupload`, `clear` | wait for their turn, `verify` clean, in both orders | |
| `resolve --action clock-ok` | does not wait; the confirmation is kept, also when the daemon is counting the hours at that moment | |
| `undo` of pin, unpin, mark, unmark | wait for their turn | |
| `undo` of an offload or a restore | only queues a job, runs after the sync | |
| `hook desktop-entry`, `bin-link` by hand, in the middle of an offload | the launcher is there although the folder is offloaded; the next tick takes it away | |
| `hook enable`, `disable`, `run`, `watch`, `dismiss`, `adopt` | beside the daemon's own hook run or an offload: the right state after one tick | |

Two things about the waiting itself: B94 (Ctrl-C) and B95 (a waiting command is not always next). In B95 up to 72 short jobs started
first when jobs were queued without a pause; with an empty queue the command is next.

The ten overlaps of the last audit were run again on the new code: none of them runs beside the daemon any more
(`../experiments/2026-12-20-lockwriters-audit-probe-after.txt`).

All 32 commands now: 4 only queue a job, 12 take turns, 6 make one small write, 10 only read.

## Where things are

| | |
|---|---|
| run record | `../experiments/2026-12-20-lockwriters-summary.md` |
| suites | `../experiments/2026-12-20-0639-lockwriters-stage0-main.md`, `../experiments/2026-12-20-0713-lockwriters-final-1.md`, `../experiments/2026-12-20-0713-lockwriters-final-2.md` |
| failures before the fix | `../experiments/2026-12-20-lockwriters-before.txt` |
| mutations, campaign with the fix off | `../experiments/2026-12-20-lockwriters-mutations.txt`, `2026-12-20-lockwriters-campaign-fix-off.txt` |
| Stage 4 | `../experiments/2026-12-20-lockwriters-stage4-probe.txt` |
| runbook | step 3.3 (`scan` at any time; which commands may wait), step 4.7 (`file_changed`; close the program first) |
