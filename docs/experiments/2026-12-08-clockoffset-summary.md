# Experiment clockoffset: forward clock jumps taken off idle time

- **Date:** 2026-12-08 (IST)   **Host:** harsh, Linux 7.0.0-44-generic, Python 3.12.3, 20 jobs
- **Branch:** `clock-offset`, code commit `56f9059`; not pushed
- **Revert commit hash (state before this run):** `ad92750`
- **Mode:** throwaway sandboxes `/tmp/hotswap-sandbox.*` only, fake Drive, fake clock with injected CLOCK_BOOTTIME and boot
  id, real filesystem, real kill -9
- **Campaign command:** `python3 -m tests.harness.campaign --seeds 2000 --base 0 --steps 60 --jobs 20`

## Counts (exact)

| | before (`ad92750`) | after |
|---|---|---|
| full suite: run / passed / failed / errors / skipped | 1580 / 1562 / 0 / 0 / 18 | **1619 / 1600 / 0 / 0 / 19** (18 skipped, 1 expected failure: B70) |
| random campaign, 2000 seeds x 60 ops | 0 failed, 1166 s | **0 failed**, 1483 s |
| crash-state enumeration (in the suite) | 601 / 601 | 601 / 601 |
| real daemon kill -9, in the suite (3 seeds x 2) | 6 / 6 | 6 / 6 |
| real daemon kill -9, extra (seeds 100 to 119 x 2) | 40 / 40 | 40 / 40 (1323 s) |

The 39 new tests: `test_clock_offset.py` 33, two more go-live bound values in two parametrised tests (4), B70 (2).

"Before" is the last run of q2-q4-q5; the suite figure was reproduced by the Stage 0 rerun below.

## Stage 0 (code `ad92750`, on `main`)

| run | tests run | passed | failed | skipped | time | record |
|---|---|---|---|---|---|---|
| first | 1580 | 1560 | **2** | 18 | 1301 s | `2026-12-08-0113-clockoffset-stage0-main.md` |
| rerun, same code | 1580 | 1562 | 0 | 18 | 972 s | `2026-12-08-0732-clockoffset-stage0-main-rerun.md` |

The first run had the machine loaded by other work. Its two failures:

- `test_integrity_inuse.py::test_a_process_that_exits_during_the_offload_...`: a race in the test (the helper held the file
  for 0.5 s only and was gone before the check ran). The test now ends the helper right after the check has seen it.
- `test_integrity_concurrency.py::test_a_daemon_killed_right_after_a_revoke_...[0.3]`: a real bug in the code of `main`,
  reproduced deterministically: B70, open.

## Campaign

New operations: a forward fault that stays, its correction, a reboot with a jump that cannot be classified (sometimes
with a wrong date on top; then `clock-ok`, a day of ticks, or left pending), `touch`. New invariant **I8**: no automatic
offload picks a container whose true idle time, by the harness's own clock, is under `idle_days` (slack 0.05 days).

| run | code | result |
|---|---|---|
| 100 seeds | first design | 1 failed (seed 6): **I8**, a real flaw (B71) |
| 400 seeds | fixed design | 23 failed, all one harness artefact (its `settle()` moved a stamp into a skipped stretch of the clock) |
| 400 seeds | harness fixed | 0 failed |
| 400 seeds | ledger switched off on purpose | **109 failed, all on I8**: the invariant bites |
| **2000 seeds** | **final** | **0 failed**, 1483 s wall (29,356 s of seed time) |

Operations of the final run: offload 12,552, restore 11,846, sync 9,574, kill -9 of a child 9,412, edit 8,095, tick 6,371,
touch 6,193, add 5,483, program holding a file 5,345, bit rot 4,784, Drive fault 4,731, make-room 3,214, forward jump and
pause 3,209, verify 3,190, reboot with unclassified jump 3,176, forward fault that stays 3,160, clock set back 3,129,
restart 3,090, second daemon 3,088, unregister/register 2,719, rename 2,636, delete 2,632, manifest deleted 1,816,
correction of a fault 1,633.

Replay one seed: `HOTSWAP_IRANDOM_SEED=<seed> HOTSWAP_IRANDOM_STEPS=60 python3 -m pytest tests/test_integrity_random.py -k one`

## Bugs and decisions

B70 (open, in `main`), B71 (found and fixed in this run), B72 (fixed); B66 completed. Decisions D58 to D62.

## Real area and home

`check_real_area_untouched.sh`: identical to its baseline before and after each stage and around the final suite.
The committed home baseline no longer matched before this run: only the modification times of the Claude, GSConnect and
MIME desktop files differed (same sizes, stamped minutes earlier, no hotswap entry). Both suite runs of 07:16 and later
used a fresh baseline taken then and kept outside the repository; the committed baseline was left as it was.
