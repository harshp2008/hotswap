# Experiment purgegrace: history purge and delete grace on the corrected clock

- **Date:** 2026-12-08 (IST)   **Time:** Stage 0 suite at 09:21; final suite at 11:01 (`2026-12-08-1101-purgegrace-final.md`)   **Host:** harsh, Linux
  7.0.0-44-generic, Python 3.12.3, 20 jobs
- **Branch:** `clock-purge-grace`, final code commit `40f1a78`; not pushed
- **Revert commit hash (state before this run):** `a06a29d`
- **Mode:** throwaway sandboxes `/tmp/hotswap-sandbox.*` only, fake Drive, fake clock with injected CLOCK_BOOTTIME and boot
  id, real filesystem, real kill -9
- **Campaign command:** `python3 -m tests.harness.campaign --seeds 2000 --base 0 --steps 60 --jobs 20`
- **Extra daemon kills:** `HOTSWAP_DAEMON_KILL_SEEDS=20 HOTSWAP_DAEMON_KILL_BASE=100 python3 -m pytest tests/test_integrity_daemon_kill.py`

## Counts (exact)

| | before (`a06a29d`) | after (`40f1a78`) |
|---|---|---|
| full suite: run / passed / failed / errors / skipped | 1619 / 1600 / 0 / 0 / 19 | **1645 / 1626 / 0 / 0 / 19** (18 skipped, 1 expected failure: B70) |
| random campaign, 2000 seeds x 60 ops | 0 failed, 1483 s | **1 failed (seed 1706, B78)**, 1447 s |
| crash-state enumeration (in the suite) | 601 / 601 | 601 / 601 |
| real daemon kill -9, in the suite (3 seeds x 2) | 6 / 6 | 6 / 6 |
| real daemon kill -9, extra (seeds 100 to 119 x 2) | 40 / 40 | 40 / 40 |

The suite "before" was run here (`2026-12-08-0921-purgegrace-stage0-main.md`); the other "before" figures are those of the
clock-offset run on the same code.

New tests: `test_clock_purge_grace.py` (25 cases) and one B70 repair test in `test_integrity_faults.py`. Before the change,
13 of the new behaviour tests failed.

## Campaign

New invariant **I9**: no Drive history version is purged and no delete-grace expiry removes a Drive copy before the
configured time has passed by the harness's own clock, or during a clock pause. Campaign settings: `keep_days` 5,
`delete_grace_hours` 72. New operation: delete a whole container from Drive.

| run | code | result |
|---|---|---|
| 400 seeds | clock correction switched off on purpose | **284 failed** on I9 (146 on a grace, 263 on a purge) |
| 400 seeds | pause switched off on purpose | **325 failed** on I9 (323 "in a pause", 35 too early) |
| 2000 seeds | `cfab9df` | 6 failed: 557, 1255, 1418, 1510, 1583 (I9: B77) and 1706 (I2: B78), 1293 s |
| **2000 seeds** | **`40f1a78`, final** | **1999 ok, 1 failed (1706, B78)**, 1447 s wall (31,484 s of seed time) |

The two switched-off runs predate the B77 fix; the sources were restored and their checksums compared.

I9 judged in the final run: 42,042 purges (1999 seeds), 11,672 grace removals (1838 seeds), 9,187 objects of
whole-container deletes (1549 seeds).

Operations of the final run: offload 12,364, restore 11,437, sync 9,294, kill -9 of a child 9,132, edit 7,934, touch 6,119,
tick 6,092, add 5,342, program holding a file 5,240, bit rot 4,666, Drive fault 4,608, forward fault that stays 3,130,
forward jump and pause 3,126, make-room 3,119, clock set back 3,104, verify 3,097, delete a whole container 3,073, reboot
with unclassified jump 3,017, second daemon 3,005, restart 2,986, unregister/register 2,663, delete 2,573, rename 2,558,
manifest deleted 1,749, correction of a fault 1,605.

Replay one seed: `HOTSWAP_IRANDOM_SEED=<seed> HOTSWAP_IRANDOM_STEPS=60 python3 -m pytest tests/test_integrity_random.py -k one`

## Bugs and decisions

B73, B74, B77 found and fixed; B75, B76, B78 found and left open; B70 still open (its entry now says that `go-live` refuses
the state). B71 and B72 belong to the clock-offset run. Decisions D63 to D66.

## Real area and home

`check_real_area_untouched.sh`: identical to its baseline at every check. `check_real_home_untouched.sh`: differs from the
committed baseline, as at Stage 0. Only the modification times of the Claude, GSConnect and MIME desktop files differ
(stamped 07:12 to 07:13, before this run); no hotswap entry. The baseline was left as it was.
