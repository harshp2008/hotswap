# Report: B78 (recovery replays a stale Drive operation), B75 (cleaner timer), B76 (history-restore order)

2026-12-08, branch `b78-b75` off `main` (fast-forwarded to `clock-purge-grace` first, `1761b7c`). Not pushed.
Code commits `427da01` and `7240e2c`. Revert point for the whole run: `1761b7c`.

## Read this first

**No campaign seed fails.** The full random campaign (2000 seeds x 60 operations) on the final code: **0 of 2000
failed**, seed 1706 included. Invariant I2 is unchanged and strict.

**Unresolved**

1. **B70 is still open** (a manifest replace killed, then dry-run): untouched here; its expected-failure test stays.
2. **B69 is still open** (an interrupted upload can leave an unnamed object on Drive). Untouched.
3. **After the clock is set back, a container changed less than the set-back distance before the step is still
   "recently changed" until the date catches up** (D63, on the side of keeping). The cleaner now runs on schedule
   (B75 fixed) but finds no candidate in that case and says so (`no_candidate`); the area can still fill up then.
4. **Recovery still marks DIRTY in one case without the local bytes differing:** an open container whose Drive copy
   lacks the recorded bytes. DIRTY is how a file is queued for upload, and the sync hashes it again first. Never inside
   a lock. See "The fix".
5. **B80 only for a container that was open.** An offload of a container that is already PARTIAL can still leave a
   file DIRTY inside the lock when the verify finds it missing on Drive (nothing is deleted; a restore and sync clear
   it). Not seen in the campaign.
6. **`history-restore` after a database rebuilt from nothing** may ask for `--version` when it did not need to (the
   counter restarts; D69).

**Two existing tests changed their expectation** (both because of B80, both still check that nothing unverified is
deleted): `test_integrity_faults.py::test_a_partial_listing_at_the_offload_never_counts_as_verified` and
`test_invariants.py::test_inv2_delete_only_when_local_md5_equals_live_drive_md5`. They expected the OTHER files to be
evicted while the bad one stayed DIRTY inside the locked folder; now the offload is cancelled before any delete. I
missed the second one before the first final suite (it failed there, 1 of 1676); the record of that run is kept.
`test_clock_jump.py::test_forty_days_forward_between_two_ticks_pauses_the_cleaner` now advances 61 s of running time,
because a date step alone no longer runs the cleaner (D68).

Nothing weakened verify-before-delete, the journal order, the lock logic, the go-live gate or the mount guard. The
fixes only delete less (B80), refuse more (B76), or add a Drive object back from history (B79), never overwrite one.

## B78: root cause

The journal states involved (campaign seed 1706, steps 26 to 35):

| table | row | state |
|---|---|---|
| `remote_ops` | REPLACE of `Games/C2/n1.bin` | **MOVED**: the old copy went to `.history/`, then the upload failed (an injected transfer fault, no crash). `put_file` and `put_batch` leave the op open when the transfer or its verify fails |
| `files` | `n1.bin` | uploaded and verified by the next sync (step 33): **SYNCED**, `drive_md5` = the live Drive object's MD5 |
| `containers` | C2 | that same offload then removed other files: **PARTIAL**, locked 0000 |
| `txns` | the offload | DONE |

At the next tick (step 35) `recover_remote()` treated every open op as "a crash between the history move and the
new upload" and marked the SYNCED row DIRTY, without looking at Drive. Nothing syncs a locked container, so the row
said "not on Drive" for a file that was, until a restore; invariant I2 caught it (a file not readable locally must be
EVICTED or SYNCED with its MD5 live on Drive). No byte was ever at risk.

The cause is the assumption, not the seed: an open op is a claim about the past, and recovery replayed it against a
state that had moved on.

## The fix (D67)

An open file op is reconciled against what is there now:

| found | action |
|---|---|
| old copy never moved (PLANNED) | cancelled (unchanged) |
| manifest | unchanged (B64) |
| row not SYNCED / EVICTED (NEW, DIRTY, USER_DELETED, LOST, UNVERIFIED, RESTORING, none) | closed; the sync, delete propagation or restore owns it (unchanged) |
| live Drive object = record (MD5 and size) | **closed, nothing changes** (B78: a later upload finished it) |
| nothing live, history copy = record | **copied back server side** (`DriveStore.put_back`: only adds, refused if anything is at the path, verified) (B79) |
| Drive lacks the recorded bytes, container open and LOCAL | DIRTY, the next sync uploads it (unchanged) |
| Drive lacks the recorded bytes, container locked | **nothing marked, nothing read**; op stays open, notice `drive_op_waiting`; handled when the container is open again |
| a job is running on the container | left for a later pass (its own op may be in flight) |

Recovery never reads from, uploads from or writes into a locked folder here; the put-back is a server-side copy.

On "mark DIRTY only when the local bytes really differ": in an open container whose Drive copy lacks the recorded
bytes, the file still becomes DIRTY, because DIRTY is how a file is queued for upload; the sync hashes it again before
it uploads. That is the only DIRTY recovery still makes, and never inside a lock.

## The class sweep

`tests/test_b78_remote_ops.py`: every Drive journal step crashed (real kill -9 of a child) or failed, then recovered on
a PARTIAL locked container; each case checks no NEW/DIRTY row in the lock, every SYNCED/EVICTED row's MD5 live on
Drive, no open op, a restore giving the exact tree, and no overwrite without a history move.

| journal operation | how it is left open | test (all on a PARTIAL locked container) | before the fix |
|---|---|---|---|
| upload (REPLACE), op left open by a FAILED transfer | `fail_next("upload")` | `test_b78_a_replace_left_open_by_a_failed_upload_*` [tick, restart] | **failed (B78)** |
| upload (REPLACE), killed | kill -9 at `history.after_op_planned`, `history.after_move`, `upload.after_transfer`; recover; sync; partial offload; restart | `test_class_an_upload_killed_then_the_container_partly_offloaded_*` (3) | passed |
| move-to-history, record still SYNCED, live copy gone | op MOVED with the history copy = record | `test_b78_a_synced_file_whose_drive_copy_is_gone_*` | **failed** |
| move-to-history, no copy matches the record | history copy removed too | `test_b78_a_synced_file_with_no_copy_on_drive_*` | **failed** |
| move-to-history by `history-restore` | kill -9 at `history.after_op_planned`, `history.after_move`, `history_restore.after_move`; EVICTED and local file | `test_class_a_history_restore_killed_on_a_partial_container` (6) | **4 failed (B79)** |
| manifest write | kill -9 at `manifest.after_tmp_written`, `.after_history_move`, `.after_rename` | `test_class_a_manifest_write_killed_on_a_partial_container` (3); B64 tests | passed |
| delete (REMOVE, grace ended) | kill -9 of a tick at `history.after_op_planned`, `history.after_move`, `remote_delete.after_history_move` | `test_class_a_user_delete_propagation_killed_on_a_partial_container` (3) | passed |
| whole-container delete (`remove_tree`) | one REMOVE per object, same path as delete | campaign operation "delete a whole container" (3,074 in the final run) | passed |
| rename | a local rename is a delete plus an add; on Drive only the REMOVE above (there is no Drive rename) | delete case above | n/a |
| op of a container with a running job | ctx.busy | `test_an_open_op_of_a_container_with_a_running_job_*` | **failed** |
| offload verify (not a journal replay, same symptom) | SYNCED file missing on Drive | `test_b80_*` | **failed (B80)** |

"Before the fix" is the original `recovery.py` (and `offload.py` for B80) run against these tests. 22 tests in the
file.

**Mutation proofs** (each fix switched off in turn; the tests that then fail):

| switched off | failing tests |
|---|---|
| "live copy equals the record: stale, close it" | both `test_b78_a_replace_*` |
| the put-back from history | `..._gets_it_back_from_history` and 4 history-restore cases |
| "DIRTY only in an open container" (the old DIRTY everywhere) | `..._no_copy_on_drive_..._waits_*` |
| the busy-container skip | `..._running_job_*` |
| B80's cancel before the lock | `test_b80_*` |
| B75: the original wall-clock timer | all 4 behaviour tests of `test_b75_cleaner_timer.py` (the restart one passes both ways, as it should) |
| B76: the ordering check | the `--version`-less and `--at` tests |

Every mutation was undone and the file compared with the saved fixed copy (checksum).

## B75 (D68)

The cleaner's 60-second interval is measured on `Clock.monotonic()` (CLOCK_BOOTTIME, else CLOCK_MONOTONIC). Set back
3 days it still runs every 60 s of running time; a step forward no longer runs it early; a restart checks at once;
the low-space case still submits make-room and frees to the target.

What remains: a container **changed less than the set-back distance before the step** still counts as recently
changed until the date catches up (D63: a corrected age is never more than the wall clock's). The cleaner then runs,
finds no candidate and raises `no_candidate`. That is the deliberate "side of keeping" of D63, not changed here.

## B76 (D69)

Small and local to history-restore ordering, so fixed: when the names of a path's versions do not sort in the order
they were written (the counter in each name), `history-restore` without `--version` (and with `--at`) refuses with
`version_order` and lists the versions in the order written. Nothing is moved before the refusal. No delete or
overwrite guard changed. After a database rebuilt from nothing the counter restarts, so it may then ask for
`--version` when it did not need to (it asks more; it never picks wrong).

## Counts

"Before" is the code of `1761b7c` (this run's Stage 0 suite; the campaign and daemon-kill figures are those of the
clock-purge-grace run on the same code).

| | before (`1761b7c`) | after (final code) |
|---|---|---|
| full suite: run / passed / failed / errors / skipped | 1645 / 1626 / 0 / 0 / 19 | **1676 / 1657 / 0 / 0 / 19 (18 skipped, 1 expected failure: B70)** |
| random campaign, 2000 seeds x 60 ops | 1 failed (1706, B78), 1447 s | **0 failed**, 1375 s wall (27,212 s of seed time) |
| crash-state enumeration (in the suite) | 601 / 601 | 601 / 601 |
| real daemon kill -9, in the suite (3 seeds x 2) | 6 / 6 | 6 / 6 |
| real daemon kill -9, extra (seeds 100 to 119 x 2) | 40 / 40 | **40 / 40** (1143 s) |
| seed 1706 alone | fails (I2) | passes |

The first suite on the final code (`docs/experiments/2026-12-08-1227-b78b75-final.md`): 1676 run, 1656 passed,
**1 failed** (`test_inv2_...`, see "Read this first"), 19 skipped. After that test was updated:
`docs/experiments/2026-12-08-1303-b78b75-final2.md` (code `7240e2c`; its "uncommitted changes" are this report only).

Campaign judged in the final run (I9): 42,067 purges, 11,675 grace removals, 9,190 objects of whole-container deletes.
Operations: offload 12,371, restore 11,445, sync 9,302, kill -9 of a child 9,134, edit 7,936, touch 6,123, tick 6,099,
add 5,345, a program holding a file 5,241, bit rot 4,668, Drive fault 4,615, clock fault that stays 3,131, forward jump
3,128, make-room 3,119, clock set back 3,105, verify 3,097, delete a whole container 3,074, reboot 3,018, second daemon
3,008, restart 2,987.

Commands: `python3 -m tests.harness.campaign --seeds 2000 --base 0 --steps 60 --jobs 20 --out <file>`;
`HOTSWAP_DAEMON_KILL_SEEDS=20 HOTSWAP_DAEMON_KILL_BASE=100 python3 -m pytest tests/test_integrity_daemon_kill.py`.

## Real area and home

- `/mnt/hotswap`: identical to its baseline before and after every stage.
- The committed home baseline does not match, exactly as in the last run: only the modification times of the Claude,
  GSConnect and MIME desktop files (07:13 IST today, before this run started). No hotswap file. Baseline not rewritten.

## Still unproven

Fake Drive, injected clocks and fake faults only. Nothing ran against real Drive or a real clock step.

Records: `docs/experiments/2026-12-08-b78b75-summary.md`, `docs/experiments/2026-12-08-1148-b78b75-stage0-main.md`,
`docs/experiments/2026-12-08-1227-b78b75-final.md`, `docs/experiments/2026-12-08-1303-b78b75-final2.md`.
