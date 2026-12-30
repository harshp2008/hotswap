# Experiment lock-writers: every command that writes takes turns with the daemon; `history-restore` looks again after its wait

- **Date:** 2026-12-20, 06:21 to 07:47 IST   **Host:** harsh, Linux 7.0.0-44-generic, Python 3.12.3, 20 campaign jobs
- **Branch:** `lock-writers` off `main`; code commit `ca9e956`, tested as it is (later: docs only); not pushed, not merged
- **Revert commit hash (state before this run):** `2d21080`
- **Mode:** throwaway sandboxes `/tmp/hotswap-sandbox.*`, fake Drive or a local folder, real filesystem, real kill -9.
  `tests/test_real_drive.py` not run (its 16 tests are among the 18 skipped)
- **Game running?** `pgrep -x WatchDogs2.exe` printed nothing at the start, before the final suites, the campaign and the kills, and after them
- **Campaign:** `python3 -m tests.harness.campaign --seeds 2000 --base 0 --steps 60 --jobs 20 --out <file>`
- **Kills:** `HOTSWAP_DAEMON_KILL_SEEDS=20 HOTSWAP_DAEMON_KILL_BASE=100 python3 -m pytest tests/test_integrity_daemon_kill.py`

## Counts (exact)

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

Suite: 106 tests added. Daemon kills: 41 passed with the forced-failure test, 566 s. Campaign: `overlap-command` ran 6,529 times (836 times nothing to do),
`overlap-restore` 2,786 (2,160 times no older version to put back), `overlap` 4,377, `future-save` 2,013; I9 judged 65,060 purges,
10,166 grace removals and 7,380 objects of whole-container deletes.

## Stages

| stage | result |
|---|---|
| 0 baseline | suite on `main`: 0 failed. The source was not edited while it ran: the fix was written in a copy in the scratch folder |
| 1 tests first | 69 of 106 fail on the unchanged code |
| 2 fix | B85 to B89 (D79), B90 (D80), all in `hotswap/service.py`. 106 of 106 pass |
| 3 mutations | 21 of 21 caught. Campaign sample 200 x 60 (seeds from 700000): 0 failed. Fix off, 40 seeds each: 30 fail (nine commands), 10 fail (B90) |
| 4 audit | 16 forced cases; five findings (B91 to B95): listed, none fixed |
| 5 final | counts above |

One existing test changed its expectation: `test_history_restore_overlap.py`, two restores of one file in a row. The second is now
refused with `file_changed`, which follows from the owner's rule for B90.

## Commits

- `76fb0eb` lock-writers: Stage 0 baseline (suite 2053, 0 failed) and the tests first: 69 of 106 fail on the code of main (B85 to B90)
- `ce21635` lock-writers: scan, rebuild, hook upload, keep, unkeep, undo, unregister, resolve and register take turns with the worker (B85 to B89); history-restore stops when the file changed while it waited (B90); 21 mutations caught; campaign step overlap-command; Stage 4 probes
- `ca9e956` lock-writers: Stage 4 evidence (the small writes and the other actions of resolve, undo and hook, forced beside the daemon)
- the commit with this record: docs only

## Bugs and decisions

B85 to B90 fixed (D79, D80). B91 to B95 new, open. B81 open, watch after the first real run.
NEEDS_DECISION: two, in `../reports/REPORT-lock-all-writers.md`.

## Real area and home

Real area: `REAL AREA UNTOUCHED` at the start and after the last stage (see also the false alarm below). Home: at the start it differed from the
baseline of 7 December by programs not from hotswap (uscreen, Claude, GSConnect, Wine/Ubisoft, evdi); after the last stage it is identical to the
listing taken at the start of this run. The suite records compare with 7 December and therefore say DIFFERS for the home.

## Commands the guard stopped

One: a command with a redirect to a path held in a variable. It did not run; it was done with a script file and literal paths.

## A false alarm in the area check

The record of `final-1` says "baseline check before the run: DIFFERS". `final-2` started in the same second and says "unchanged". The
check writes its listing to one file, `real-area-baseline.txt.now`, and deletes it afterwards. Two checks that start 2 to 8 ms apart
disturb each other: 21 gaps from 0 to 20 ms, 40 pairs each, gave false differences only in that range (and once at 1 and twice at 9 ms); one check at
a time gave none in 200. The output of that one check was not kept, so this is the likely cause, not a proven one. The area itself: the checks after both suites and the
last one, alone, say untouched, and its folders carry dates of 6 and 8 December. Not changed, so that the tested code stays as it is:
start two suites a second apart.

## Done / to do / bugs

- Done: stages 0 to 5. To do: the owner's two decisions; merge before the runbook. Open bugs: B81, B91 to B95.
