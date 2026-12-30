# Report: preparation for phase 7

2026-12-07. Branch `phase7-prep` off `main`. Not pushed. Starting point (revert): `57cf12c`.

## Read this first

1. **One bug is open (B47).** If a corrupt local file cannot be downloaded again while the rest of its batch can, the
   container ends LOCAL (still locked) with the corrupt file marked SYNCED. The Drive copy is good, and running the
   restore again repairs it. It was found while reading the code for Stage 2 and confirmed with a throwaway test. It does
   not affect the runbook trial. Not fixed: it was not in this run's scope.
2. **A revoke can leave OFFLOADED instead of PARTIAL.** Files of the interrupted batch that had arrived but were not yet
   in place are discarded. If no earlier file was in place, the container is as offloaded as before. A later restore
   downloads them again.
3. **Decision ids start at D38,** because D36 and D37 already existed.
4. **Nothing in the runbook was run on your machine's real area, Drive folder or desktop.**

## Stage 0: merge

`phase6b`, `review2` and `decisions-tuning` went into `main` in that order. All three were fast-forwards, so there was
nothing to conflict. `main` is at `57cf12c`; this branch is not merged into it.

## Suite counts

| | run | passed | failed | errors | skipped |
| --- | --- | --- | --- | --- | --- |
| before (`main`, `57cf12c`) | 764 | 748 | 0 | 0 | 16 |
| after | 775 | 759 | 0 | 0 | 16 |

Records: `docs/experiments/2026-12-07-1223-phase7-prep-stage0.md`, `docs/experiments/2026-12-07-1242-phase7-prep-final.md`.
The skips are the real-Drive tests; no real-Drive work was done. The real area and home were unchanged at every check.

## What changed

**Adopted launchers can only be parked (D38).** `hook adopt --on-offload remove` is refused with the reason. Stored
adoptions with `remove` become `park` at daemon start, with a notice; one already deleted by an earlier offload is named
as lost. The offload path also parks an adopted launcher whatever is stored. Generated launchers keep all three choices.
There was nothing to change in the form: `hook form` only creates generated launchers. CLI help and DESIGN.md updated.
`tests/test_adopt_park_only.py`.

**A revoke stops a restore quickly (B46).** The cancel flag and the mode are checked before every file, and about once a
second while rclone is transferring, which is then ended. The go-live gate, the journal order and verify-before-delete are
unchanged: the stop uses the same path as a cancel. In `tests/test_restore_stop.py`, with real rclone slowed to
100 KiB/s, a restore stops within 4 s of a revoke in the middle of a batch and in the middle of one 2 MB file (before:
10.3 s and 4.4 s on a smaller file). Older tests that expected the arrived batch to be placed first were updated.

**The harness fails a silent dry-run (D39).** A test that the go-live gate holds back fails unless it is marked
`expects_dry_run`. With the old harness fix disabled, the 22 tests that once passed silently fail by name. 26 test cases
now declare it.

**Runbook.** `docs/PHASE7-RUNBOOK.md`. Expected outputs come from a sandbox rehearsal of the trial with the real CLI and
daemon, a local folder as Drive and the mount check faked.

## Bugs and decisions

| id | one line |
| --- | --- |
| B46 | a revoke took effect only between restore batches (fixed) |
| B47 | a failed re-download of a corrupt file can leave it marked SYNCED (**open**) |
| D38 | adopted launchers can only be parked |
| D39 | a test held back to dry-run fails unless it says so |

## Unproven

- **The runbook's sudo steps** (unmount, `chattr +i`, mount), `pipx install --editable .`, the real Drive and GNOME
  search were not run. Whether the editable install lets the `unit file` pre-flight pass is inferred from the code; the
  rehearsal ran from the repo.
- **Stop time** was measured against a local folder only. If the network is dead, the reachability probe can delay a stop
  by about 20 s (calculated). The re-hash and listing at the start of a restore are not interrupted.
- **The harness guard** does not see a daemon subprocess.
- **Cosmetic:** `hotswap list` shows a container outside any collection as `None/<name>`.
- Carried over: see `docs/reports/REPORT-decisions-tuning.md`, except the batch-boundary and adopted-`remove` points.
