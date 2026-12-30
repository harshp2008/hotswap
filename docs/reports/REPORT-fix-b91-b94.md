# Report: B91 to B94 fixed

2026-12-20, branch `fix-b91-b94` off `main` (`21d7ac4`). Not pushed, not merged.
**Revert point for the whole run: `21d7ac4`.**

## Read this first

**What is different now**

- **B91:** if you save a file while `history-restore` is fetching the old version, your save stays. The command stops with
  `[file_changed]` and says so. The next sync puts your save on Drive, and the old version stays in the history.
- **B92:** `hotswap touch` and `hotswap run` cancel an automatic offload that is planned for that folder, also when it has begun
  but has deleted nothing yet. `hotswap run` then waits until the folder is open again before it starts the program.
- **B93:** `hotswap notices --ack` marks only the notices it showed you. The command line had no `--ack` until now; it was
  only in the daemon's interface.
- **B94:** Ctrl-C (or closing the terminal) while a command waits for its turn takes it back, and nothing is done. If it had already
  started, it runs to its end, and `hotswap log` shows the result.

**Two small gaps are left in B91, both found in Stage 4 and both already in `main`.** I fixed neither, because each needs a
choice of yours (below). Until then: close the program that writes the file before you type `history-restore`.

**Needs your decision** (decided on 2026-12-24: 1 option B, built in run fix-b96-docs, D85; 2 option A, D86; 3 option A, D87)

1. **B96: a program that keeps the file open.** Example: the game opened `save.dat` at its start and keeps it open. You type
   `history-restore --replace-local`; the old version is put in place. An hour later the game writes its save into the file it still
   has open, which is no longer the one in the folder. That save is gone, without a message.
   *Options:* (A) leave it, and close the game first. (B) **Recommended:** refuse `history-restore` while a program has the
   file open and name the program, as an offload already does. It costs you closing the program first.
2. **B97: a save in the last few microseconds.** Example: the game saves exactly between the last look at the file and its
   replacement. I could show it only by forcing it. *Options:* (A) leave it; with B96 (B) the usual cause is gone too.
   **Recommended.** (B) Swap the two files in one step, look at the one that came out, and swap back if it is a new save: closes the
   gap, but is more code in the most delicate place.
3. **Ctrl-C on `offload`, `restore`, `make-room` and `verify`.** These do not wait for a turn; they put a job into the queue. Example:
   you type `hotswap offload BigGame`, it is third in the queue, you press Ctrl-C. The job stays and BigGame is offloaded later.
   Ctrl-C now says so and names `hotswap cancel`. *Options:* (A) leave it: you can start a long restore and close the terminal.
   **Recommended.** (B) Remove a job that has not started when its terminal goes away, as B94 does.

**Two consequences of B92:** less space is freed than was planned (the next cleaner run plans again), and a restore that needed exactly
that space fails with `area_full`. If the offload had already deleted files when you typed `touch`, it stops there; the folder is then
partly offloaded and needs a `hotswap restore`.

**One consequence of B94:** a hook script that itself types a waiting command waits for its own job until the time limit ends it.
The command then does nothing; before, it ran afterwards. One existing test expected the old behaviour and was changed.

**B95** stays open as you decided, **D2** was not widened, **B81** stays open ("watch after the first real run").
**Nothing weakened** verify-before-delete, the journal order, the lock logic, the go-live gate or the mount guard.

## Counts

| | before (`main`, `21d7ac4`) | after (this branch) |
|---|---|---|
| full suite: run / passed / failed / errors / skipped | 2159 / 2141 / 0 / 0 / 18, 1093 s | 2234 / 2216 / 0 / 0 / 18, 1224 s, and 2234 / 2216 / 0 / 0 / 18, 1235 s (2) (3) |
| random campaign, 2000 seeds x 60 steps | 0 failed, 1368 s (1) | 0 failed, 1226 s |
| daemon kills, seeds 100 to 119 x 2 | 40 / 40 (1) | 40 / 40 |
| the new tests (`tests/test_fix_b91_b94.py`) | 64 of 73 failed | 75 of 75 pass |
| mutation checks | | 20 of 20 caught |

(1) Recorded in the last run on `ca9e956`; only docs changed since. The campaign has four new steps, so the same seed number no
longer makes the same steps as before.
(2) The two suites ran side by side, started 30 s apart, so their duration cannot be compared with the first one.
(3) **A first pair of final suites had 1 failure each** (2234 / 2215 / 1 / 0 / 18), the same new test: Ctrl-C on the real command
line. The cause was the test, not hotswap: a script that starts a suite with `&` makes everything below it ignore Ctrl-C.
Shown by running the test both ways; the test now sets Ctrl-C back itself. Nothing in `hotswap/` changed after `f9ae506`, the
code of the campaign and the kills. The records of the failed pair are kept.

## The fixes

| | where | what | decision |
|---|---|---|---|
| B91 | `safepath.place`, `service._kept_the_save` | the file is looked at once more right before the rename, after the download and after comparing the contents | D81 |
| B92 | `policy.Action.used`, `service._UnlessUsed`, `launch.py` | the plan remembers the last touch and start; a new one cancels the offload through the cancel check it already had | D82 |
| B93 | `service.cmd_notices`, `cli.py` | marks by id, time and text of what was shown | D83 |
| B94 | `service._turn`, `api.py`, `events.Asker` | a waiting command looks at its connection twice a second, and once more when its turn comes | D84 |

**Can anything block for ever?** There is no new lock and no new wait for the daemon. B94 cuts the same wait of at most 60 minutes into
short pieces; the limit stays 60 minutes (tested). Who has the turn still never waits for a job. `touch` and `run` do not take the turn.
40 waiting clients that leave at once leave nothing behind.

## Tests, mutations, campaign

The 9 new tests that also pass on the old code check what must stay right, such as "an untouched file is still replaced".
One mutation survived the first round (marking the kept save for upload); a test for a save that no scan can see was added, and it
is caught now. Stage 4 also showed that when Drive failed just after a save was kept, the user read only the Drive error; fixed, with a
test and a mutation.

Four new campaign steps: `restore-save`, `planned-use`, `ack`, `client-gone`. With one fix switched off, 40 seeds each, 28 (B91), 20 (B92),
28 (B93) and 33 (B94) seeds fail, each naming its own bug.

## Stage 4

`python3 -m tests.harness.audit_probe_fixes`, ten forced cases, output in `../experiments/2026-12-20-fix-b91-b94-stage4-probe.txt`.

| case | what happened |
|---|---|
| a program keeps the file open | B96; the same on `main` |
| a save between the last look and the rename | B97; the same on `main` |
| daemon killed after it kept a save, before it wrote that down | the save is on Drive after the restart, `verify` clean |
| Drive fails right after the save was kept | the user reads that the file was kept; the next tick finishes |
| `touch` after the first batch was deleted | the offload stops, the folder is PARTIAL, `verify` clean, a restore brings it back |
| a restore needs the room of a folder that is started meanwhile | the folder stays, the restore fails with `area_full` |
| the client leaves while `history-restore` is at work | it finishes; the log shows it |
| the client leaves while `resolve --action restore` waits for its job | it finishes; the log shows it |
| the client of `offload`, `restore`, `make-room` leaves | the job stays and runs (decision 3) |
| 40 waiting clients leave at once | nothing stays behind |

The 26 cases of the last two audits were run again: the ten of `audit_probe` still never run beside the daemon; in `audit_probe_small`
the cases of B91 to B94 now end well and the others are as before. One case there looked for the old database statement and was adjusted.

## Where things are

| | |
|---|---|
| run record | `../experiments/2026-12-20-fix-b91-b94-summary.md` |
| suites | `../experiments/2026-12-20-0821-fix-b91-b94-stage0-main.md`, `2026-12-20-0904-fix-b91-b94-final-1.md` and `-final-2.md` (1 failed), `2026-12-20-0956-fix-b91-b94-final-3.md`, `2026-12-20-0956-fix-b91-b94-final-4.md` |
| failures before the fix | `../experiments/2026-12-20-fix-b91-b94-before.txt` |
| mutations, campaign with a fix off | `../experiments/2026-12-20-fix-b91-b94-mutations.txt`, `2026-12-20-fix-b91-b94-campaign-fix-off.txt` |
| Stage 4 | `../experiments/2026-12-20-fix-b91-b94-stage4-probe.txt`, `-audit-probe-after.txt`, `-audit-probe-small-after.txt` |
| runbook | step 3.3 (Ctrl-C), step 4.7 (a save during `history-restore`) |
