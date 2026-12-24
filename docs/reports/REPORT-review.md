# Report: independent review of every path that deletes, overwrites or locks data

Branch `review-fixes`, based on `6ed9bc8` (end of phases 0 to 4). Every test ran on throwaway areas under
`/tmp/hotswap-sandbox.*` with the fake Drive (and the local-folder rclone remote). Nothing touched `/mnt/hotswap`,
no sudo, no real Google Drive. Exact counts per run are in `docs/experiments/` (see the list at the end).

## Result in one paragraph

The review found 15 new bugs (B8 to B22), all in paths that delete, overwrite or lock data, and fixed each with a small
change plus a regression test that fails without the fix (checked by re-running each test with only its fix reverted). The
most serious: a crash inside the daemon's one-file window, followed by a restore, replaced a user's newer edit with the older
Drive copy (B22); offload deleted files outside the area when a sub-folder was swapped for a symlink (B8); restore
overwrote a file the user had recreated (B12); and a file added or edited after the last scan could be hidden, unsynced,
inside a locked container (B19). B19 to B22 were found by the new seeded random test (random operations, real SIGKILLs at
crash points, Drive faults, checked against an in-memory model); B8 to B18 by targeted integration tests. The owner's
decisions are in: three modes (`observe`, `dry-run`, `live`), container state from the database only (markers never count),
`hotswap setup-area`, and the `hotswap-sandbox` test prefix whose cleaner only removes directories carrying this project's
marker. Power-loss durability is still not proven.

## What was reviewed, and the proofs each destructive path now requires

### Offload: deleting a local file
A local file is unlinked only when ALL of these hold, checked in this order:

| # | proof | where |
| --- | --- | --- |
| 1 | the area is the real area (mount point, `.hotswap-area-id`, UUID) | `OffloadEngine.offload` -> `AreaGuard.check` |
| 2 | the container is managed, not pinned, not in ATTENTION, not RESTORING/OFFLOADED, not busy | `OffloadEngine.offload` (re-checked when the job runs, B10) |
| 3 | Drive answers | `OffloadEngine.offload` |
| 4 | the container was rescanned and holds no NEW/DIRTY file (B19) | `OffloadEngine._run`, before the plan |
| 5 | the live Drive manifest describes every planned file with the recorded MD5 | `OffloadEngine._run` |
| 6 | the transaction and every plan row are committed (invariant 1) and the plan file is written | `Journal.begin_txn` |
| 7 | the root is locked, no process holds a handle inside it | `_run` after `lock_dir` |
| 8 | nothing in the locked container is unknown, unsynced or changed since the scan (B19) | `OffloadEngine._unknown_entries` |
| 9 | per file: every parent component is a real folder, reached without following a symlink (B8) | `_one` -> `safepath.open_dir` |
| 10 | per file: `lstat` equals the database record (type, size, mtime, inode); a symlink's target equals the record | `_one` |
| 11 | per file: the live Drive object exists with the recorded size and MD5 | `_one` with `_live_listing` |
| 12 | per file: the local MD5, computed on the same inode (`fstat` equals the `lstat`), equals the live MD5 | `_one` -> `safepath.md5_at` |
| 13 | per file: a second `lstat` after hashing is unchanged | `_one` |
| 14 | per batch: still no open handle | `_run` |
| 15 | after the unlink (`unlinkat` on the verified parent fd), DONE and EVICTED are committed per batch | `_run` |

### Restore
Files are placed only in the stage dir and then moved with `link(2)`, which never replaces an entry (B12). A different file at
the path makes the row DIRTY and raises a `restore_conflict` notice. A path through a symlinked folder writes nothing (B9).
Folders, modes and symlinks are rebuilt with `*at` calls only; the root is unlocked last. A present file is replaced as
"corrupt" only when its stat is unchanged since it was recorded and the live Drive copy matches the manifest; a changed
file is the user's edit and is kept as DIRTY (B22). Manifest entries without a database row are skipped when the catalog
is newer than the manifest (B20).

### Crash recovery
Move detection by id/inode runs before any transaction is resumed (B14). A symlink of an interrupted offload is compared
by its target (B21). A LOCAL container left open by a crash inside the window gets its saved mode back and `locked = 0`
(B22). In `observe` mode recovery changes nothing and
reports the unfinished transactions. Random SIGKILLs at 24 distinct crash points (`tests/test_random_ops.py`) end with no open
EVICT/RESTORE transaction, no EVICTING row and an empty stage dir.

### Drive history moves
`DriveStore._guard` refuses every Drive write in `observe` and every overwrite or removal in `dry-run`. Purge and
history-restore share one lock (B11). The fake Drive's strict mode records any overwrite or removal without a history move;
every test ends with that list empty.

### User-delete propagation and the mass-delete guard
A deletion is propagated only if the path is still absent (B17), and the manifest is rewritten right after, also for a
locked container (B20). The mass-delete guard was re-tested through the real scan.

### Cleaner, quota and make-room
They go through the same offload engine, so proofs 1 to 15 apply. Markers are never planned (D24).

### Rebuild
Only UUID ids from markers and manifests are trusted (B16).

### Lock and unlock
The lock is `chmod 000` on the root, which is an accident guard, not security (D25). Reconciliation does nothing in `observe`.

### API argument validation
Container references: id prefixes are matched with `substr` on hex refs only, and `Collection/name` matches one level only
(B15). Paths: `split_rel` refuses `..`, `.`, empty and absolute components (B18). Commands that change what a container is
are refused while a transfer for it is queued (B10).

## Every bug found in this review

See `docs/BUGS.md` rows B8 to B22 (what was wrong, the test that found it, the fix).

| id | class | found by |
| --- | --- | --- |
| B8 | symlink swap -> unlink outside the area | integration test |
| B9 | symlink swap -> write/chmod outside the container on restore | integration test |
| B10 | two jobs on one container (API thread vs worker) | integration test |
| B11 | purge racing history-restore | threaded test with a fault hook |
| B12 | restore overwrote a file the user recreated | integration test |
| B13 | trusting a name instead of an id (scan) | integration test |
| B14 | recovery on the old path after a rename while down | real SIGKILL child |
| B15 | trusting a name: `LIKE` wildcards in id lookup | integration test |
| B16 | rebuild trusted any marker text | integration test |
| B17 | user delete propagated after the file came back | integration test |
| B18 | `..` in history-restore paths | integration test |
| B19 | file added or edited after the plan hidden in the lock | seeded random test, seed 1000 |
| B20 | propagated user deletion came back as a false LOST and left the container locked | seeded random test, seed 1073 |
| B21 | recovery marked present symlinks DIRTY inside the lock | seeded random test, seed 1065 |
| B22 | crash in the window + restore replaced a user's edit with the old Drive copy | seeded random test, seed 1041 |

## The seeded random test

`tests/test_random_ops.py`: 12 operations (edit, add, delete, rename, keep/unkeep, offload, restore, sync, make-room,
tick with clock jumps, unregister + register, restart); 30% of offload/restore/sync calls run in a child process that is
SIGKILLed at a random one of 24 crash points; 15% of steps inject a Drive fault. After every step it checks: no Drive
overwrite/removal without a history move, every model file recoverable (local bytes equal, or SYNCED/EVICTED with the live
Drive MD5 equal), OFFLOADED is locked and LOCAL is not, the folder outside the area unchanged; after every restart no open
EVICT/RESTORE transaction, no EVICTING row, no stage leftovers; at the end everything is restored and compared byte for
byte. A failure prints the seed and the step log with each container's state and mode. The default run is 6 seeds x 45
steps; the review ran seeds 1000-1149 x 60 steps three times (twice while fixing, once in the final recorded run) and seeds
2000-2199 once, see the runs.

Observations that are not bugs (documented behaviour, listed so they are not mistaken for one):
- A container whose only non-evicted rows are USER_DELETED (a deletion still in its grace period) shows PARTIAL, not
  OFFLOADED, until the deletion is propagated (`container_state` counts only EVICTED/RESTORING as absent).
- A restore that finds real LOST files leaves the container locked with ATTENTION `lost_files` while its base state is
  LOCAL; the lock reconciliation then opens it only if every expected file is present.

## What could not be proven

- **Power-loss durability.** SIGKILL stops the process, but the page cache survives, so a missing `fsync` cannot show up.
  The code fsyncs the journal (SQLite `synchronous=FULL`), plan files, manifests, placed files and their folders, but no
  test cuts the power or drops unflushed writes (that needs a block-device fault layer such as dm-flakey, which needs root).
- **The last microseconds before an unlink.** Between the final `lstat` and the `unlinkat`, while the one-file window
  (0700) is open, a process of the same user could swap the file. Linux has no "unlink only if it is still this inode".
  The window is one file long and a handle check runs per batch; this is accepted residual risk.
- **The post-lock walk (B19) runs inside the window too**, with the same microsecond exposure.
- **A crash between history-restore's move and its copy back, or before the manifest rewrite**, can show an offloaded file
  as LOST on the next restore. The bytes are still in `.history` (proved by the B11 test); a manual history-restore brings
  them back. Making this automatic is open.
- **Concurrency.** API commands run on connection threads next to the single worker. The races found (B10, B11) are fixed
  one by one; there is no global lock, and there is no stress test with many clients.
- **The real Drive** (rate limits, eventual consistency, duplicate names) is only modelled by the fake.
- **The random test's coverage** is what its operation mix reaches: history-restore, undo, resolve and rebuild are covered
  by targeted tests, not by the random model. It finds bugs reachable within 60 steps from three small containers.

## Decisions still open

**Closed on 2026-12-24 (run fix-b96-docs): all four, in `../DECISIONS.md` D88.** (1) and (3) stay as built, with a backlog item each;
(2) was done by D74, D78 and D79; (4) no.

1. Should a history-restore interrupted by a crash be finished automatically by recovery (today it can leave a LOST row
   until a manual history-restore)?
2. Should the daemon take one global lock for every state-changing API command instead of the targeted `busy` checks?
3. When an offload is cancelled because files appeared (B19), should it be retried automatically after the next sync
   (today the next cleaner run or a manual offload does it)?
4. `setup-area` creates `Files` as a folder, and the owner registers it with `--mode file`. Should `setup-area` also
   register the three collections once the daemon is running?

## Runs

| record | what | result |
| --- | --- | --- |
| `docs/experiments/2026-12-06-2330-review-random-batches.md` | random batches while fixing B19 to B22 | 6/150/150/200 seeds: 1, 64, 2, 0 failed |
| `docs/experiments/2026-12-07-0002-review-full-150seeds.md` | whole suite with seeds 1000-1149 x 60 steps, all fixes in | 542 run, 541 passed, 0 failed, 1 skipped; real area unchanged |

Commits on `review-fixes` (each one is a revert point): `4cb3d64` B8-B18, observe mode, D24 counts, sandbox helper;
`39a64ff` setup-area; `8805818` mode and D24 tests; `4d5073e` random test and B19-B22; `9b39631` BUGS/DECISIONS.

## Summary

- Reviewed: offload deletion, restore, crash recovery, Drive history moves, user-delete propagation and the mass-delete
  guard, cleaner/quota/make-room, rebuild, lock/unlock, API argument validation.
- Bugs: 15 found and fixed (B8 to B22), each with a regression test; 4 of them by the new random test.
- Not proven: power-loss durability; the microsecond window before an unlink; automatic repair of an interrupted
  history-restore; concurrency beyond the targeted fixes; real Drive behaviour.
- Open decisions: listed above (4).
