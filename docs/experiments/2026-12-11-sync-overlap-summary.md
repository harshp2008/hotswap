# Experiment sync-overlap: a typed sync beside the daemon's own, the set-back notice, PENDING_REPAIR

- **Date:** 2026-12-10 23:34 to 2026-12-11 01:30 IST   **Host:** harsh, Linux 7.0.0-44-generic, Python 3.12.3, 20 campaign jobs
- **Branch:** `sync-overlap` off `main`; code commit `461f003`, tested as it is (later commits: docs only); not pushed
- **Revert commit hash (state before this run):** `f3ca830`
- **Mode:** throwaway sandboxes `/tmp/hotswap-sandbox.*`, fake Drive or a local folder, real filesystem, real kill -9
- **Game running?** `pgrep -x WatchDogs2.exe` printed nothing before each suite, the load test, the campaign and the kills
- **Campaign:** `python3 -m tests.harness.campaign --seeds 2000 --base 0 --steps 60 --jobs 20 --out <file>`
- **Kills:** `HOTSWAP_DAEMON_KILL_SEEDS=20 HOTSWAP_DAEMON_KILL_BASE=100 python3 -m pytest tests/test_integrity_daemon_kill.py`

## Counts (exact)

| | before (`f3ca830`) | after (`461f003`) |
|---|---|---|
| full suite: run / passed / failed / errors / skipped | 1791 / 1773 / 0 / 0 / 18, 978 s | 1965 / 1947 / 0 / 0 / 18, 993 s; again 1965 / 1947 / 0 / 0 / 18, 998 s |
| random campaign, 2000 seeds x 60 steps | 0 failed, 1342 s (recorded at `9a900f9`, same code) | 0 failed, 1454 s |
| daemon kills, seeds 100 to 119 x 2 | 40 / 40 (recorded at `9a900f9`, same code) | 40 / 40 (B81 wait: none); 41 passed with the forced-failure test, 624 s |
| 80 kills, 20 at a time: B81 seen | 5 | 0 |

Campaign: `overlap` ran 4,896 times (856 times there was no file to edit); I9 judged 49,883 purges, 11,006 grace
removals and 8,384 objects of whole-container deletes; 8,623 children killed. The list of steps changed, so seed N is not the
same sequence as in earlier campaigns.

## Stages

| stage | result |
|---|---|
| 0 baseline | suite on `main`: 0 failed |
| 1 overlap | real: 104 of 108 cases failed on the unchanged code; 115 of 115 pass now. Mutations: 6 of 6 caught |
| 2 notice (D1) | 24 of the first 30 tests failed before, 31 pass now. Mutations: 11 of 11 caught (one only after its test was made stricter) |
| 3 `PENDING_REPAIR` (D2) | 8 of 27 failed before, 27 pass now. Mutations: 9 of 9 caught |
| 4 kill tests | evidence kept and named; shown with a forced failure |

## Bugs and decisions

B82 found and fixed. B83, B84 found, open. B81 partly. Decisions D74 to D76. NEEDS_DECISION: three, in `../reports/REPORT-sync-overlap.md`.

## Real area and home

Real area: `REAL AREA UNTOUCHED` before the first stage and after the last. Home: before the first stage it differed from the
baseline of 7 December by things not from hotswap (launchers of other programs, the game setup); after the last stage it is identical to the
listing taken at the start of this run.

## Done / to do / bugs

- Done: stages 0 to 5. To do: the owner's three decisions; merge before runbook step 3.3. Open bugs: B81, B83, B84.
