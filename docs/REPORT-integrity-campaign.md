# Report: integrity campaign

2026-12-07. Branch `integrity` off `main` (`main` fast-forwarded to `phase7-prep` in Stage 0). Not pushed. Revert point:
`47ee4de` (Stage 0); `main` before this branch: `e976a6a`.

The question was: can hotswap silently damage, corrupt, truncate, lose or wrongly restore a file, or offload something in
use, before real data goes into `/mnt/hotswap`? Every failure must leave the original bytes, or a flagged state that can
be repaired.

## Read this first

1. **Still unresolved (details under "Open questions"; nothing below is decided for you):**
   - Q1: an edit that keeps size and mtime (`rsync --inplace -t`, `touch -r`) is taken for bit rot. The restore puts back
     the Drive copy and keeps your bytes aside. Recommendation: keep it this way.
   - Q2: two daemons with **two different databases** on the same area are not prevented (B59 stops two on one database).
   - Q3: an edit made while a folder is locked PARTIAL stays local-only (flagged DIRTY) until the folder is restored.
   - Q4: a forward clock jump is accepted as real time, so containers can look idle early.
   - Q5: a manifest missing on Drive for a reason the journal does not know (deleted in the Drive web page) still
     leaves an offloaded container with no direct command to bring it back; the files themselves are safe on Drive.
   - Stage 6 (quarantine) was **not built**; the design is below.
   - What the in-use check cannot see (it cannot be closed in a running system): a program that read a file into memory
     and closed it; a program that used a container only between two 1-minute samples and kept nothing open; a working
     folder below a container's root reached through another namespace; other users' processes.
2. **17 bugs fixed, B48 to B64, plus B47 (open since phase7-prep).** Each started as a failing test. Eleven of them could
   lose, hide or wrongly move data:
   - B48, B49: rotten bytes uploaded over the good copy;
   - B57: offloaded files' Drive copies moved to history;
   - B50, B51, B52: times, xattrs, holes and hard links silently lost;
   - B55, B61: a file left missing for good;
   - B60: deletes on the wrong partition;
   - B62: rot hidden after a crash;
   - B64: offloaded files left with no way back after a crash during a manifest rewrite.
   B61 to B64 were found by the Stage 5 random campaign; B63 is a container stuck for good behind a stale flag.
3. **New rules you will notice:**
   - `idle_days` must be at least 3;
   - a folder changed in the last **6 hours** is never offloaded (`activity.recent_change_minutes`);
   - a folder **in use** is never offloaded, `--force` included (`[in_use] ... is in use by firefox (pid 1234, fd)`);
   - `activity.in_use_check` cannot be switched off;
   - these three settings are bound to go-live, so changing one drops to dry-run until `hotswap go-live` is run again;
   - the runbook's "wait 11 minutes" became `hotswap offload hotswap-trial --force --trial` (trial-only override).
4. **New command `hotswap verify [<container> | --all]`.** It is read-only. It re-hashes every local file and compares it
   with the record and the live Drive MD5. Exit code 4 if anything is wrong. Runbook step 4.6b.
5. **Nothing was run on the real area, real Drive `HotSwap/` folder or real launchers.**
   - `scripts/check_real_area_untouched.sh` was unchanged before and after every stage.
   - The real-home check differs only in files written by the Claude desktop app (`~/.config/Claude`), not by these tests.
   - One real-Drive run (fidelity subset): 27 objects, 1.27 MiB, in `HotSwap-TEST-20261207-213109`. Removed and
     confirmed absent from the listing.

## Suite counts

| | run | passed | failed | errors | skipped |
| --- | --- | --- | --- | --- | --- |
| before (Stage 0, `47ee4de`) | 775 | 759 | 0 | 0 | 16 |
| after (`docs/experiments/2026-12-07-2231-integrity-final.md`) | 1517 | 1499 | 0 | 0 | 18 |

Records: `docs/experiments/2026-12-07-*-integrity-*.md`. The skips are the real-Drive tests (gated) and the replay hooks
(`test_one`).

## Bugs (full rows in docs/BUGS.md)

| id | stage | what could happen before | fix |
| --- | --- | --- | --- |
| B47 | 1 | corrupt file left SYNCED after a failed re-download | UNVERIFIED state (D41) |
| B48 | 1 | rot found before a delete became DIRTY and was uploaded over the good copy | UNVERIFIED, never uploaded |
| B49 | 1 | after a rebuild, a rotten file at the name was kept as the user's edit | locked: replaced, kept aside (D40) |
| B50 | 2 | every mtime lost on restore | mtimes recorded and set back |
| B51 | 2 | xattrs/ACLs and holes lost (sparse VM image fully allocated) | recorded, set back, holes punched |
| B52 | 2 | a hard link made after registration silently split | refused at every offload |
| B53 | 3 | kill between `chmod 000` and recording the mode: folder came back 0755 | mode recorded first |
| B54 | 3 | power cut after "restore done": symlinks / empty folders gone | folders and symlinks fsynced first |
| B55 | 3 | file missing from one stale listing stayed missing for good | LOST retried by every restore |
| B56 | 3 | no space for the staging folder: open transaction, internal error | parked like any failure |
| B57 | 3 | lost DB commits: offloaded files taken for user deletions, Drive copies moved to history | orphan plan files read at start |
| B58 | 3 | lost DB commit: wrong folder mode | mode also on the folder (xattr, D48) |
| B59 | 4 | a second daemon with another runtime dir ran on the same DB | lock beside the database |
| B60 | 4 | area swapped mid-offload: deletes on the other partition | area and device checked every batch |
| B61 | 5 | container held for a LOST file opened at start; restore said "already local" | held containers stay closed; LOST counts |
| B62 | 5 | rot found by an offload killed right after: no flag, no notice | flagged at every start |
| B63 | 5 | restore killed after its done mark: stale `lost_files`, never offloadable again | stale flag cleared at start; an UNVERIFIED file behind it stays flagged |
| B64 | 5 | offload killed mid manifest rewrite: no live manifest, restore refused for good | recovery writes the manifest from the DB at once |

Decisions D40 to D48 are in docs/DECISIONS.md.

## Stage 2: fidelity table

Compared with a full manifest (type, mode, size, SHA-256, mtime_ns, symlink target, xattrs, link count, sparseness) of a
"nasty" tree. The tree has:

- empty files and folders;
- read-only files and folders;
- names with spaces, unicode, leading dots and 254 bytes;
- relative, absolute, dangling and folder symlinks;
- executable bits;
- past and future mtimes;
- `user.*` xattrs and a POSIX ACL;
- a 16 MiB sparse file.

| round trip | result | test |
| --- | --- | --- |
| whole container offload + restore | identical | `test_integrity_fidelity.py::test_whole_container_round_trip_*` |
| partial offload (some files) | identical | `test_partial_offload_then_restore_*` |
| make-room (cleaner picks the files) | identical | `test_make_room_then_restore_*` |
| restore interrupted (killed), then resumed | identical | `test_interrupted_restore_then_resumed_*` |
| restore after `rebuild` (catalog lost) | identical | `test_restore_after_a_rebuild_*`, `test_partial_container_rebuilt_then_restored_*` |
| real rclone binary, local folder | identical | `test_round_trip_through_the_real_rclone_binary_*` |
| 1 GiB file | identical | `test_a_one_gib_file_round_trips_*` |
| real Drive subset (under 5 MB) | identical | `test_real_drive.py::test_integrity_fidelity_subset_round_trips_on_real_drive` (1.27 MiB, run once) |

**Kept:**

- bytes, type and permission bits (including read-only);
- mtimes of files, folders, symlinks and the container folder;
- symlink targets;
- empty files and folders;
- awkward names;
- `user.*` xattrs and POSIX ACLs;
- sparseness.

**Refused** (registration and every offload, nothing locked or deleted):

- hard links;
- FIFOs, sockets and devices;
- xattrs in other namespaces (`security.capability`, `trusted.*`).

A value that cannot be set back raises an urgent `restore_fidelity` notice.

**Not kept, by design (D43):**

- atime and ctime;
- owner and group;
- `security.selinux`.

A file with an mtime in the future makes its container never idle, so it is never offloaded automatically.

## Stage 3: fault table

Fake Drive unless noted. "Kept" means the original bytes are still on disk. "Flagged" means an ATTENTION or UNVERIFIED
state plus an urgent notice.

| phase | fault | outcome | test |
| --- | --- | --- | --- |
| sync/upload | upload fails / wrong MD5 / truncated | stays DIRTY, local kept | `test_faults.py::test_failed_upload_*`, `test_wrong_md5_*`, `test_truncated_upload_*` |
| sync/upload | file changes during upload | stays DIRTY, next sync | `test_faults.py::test_file_changes_during_upload_*`, `test_batching.py::test_a_file_that_changes_during_the_batch_*` |
| sync/upload | EIO while hashing | nothing uploaded, nothing SYNCED | `test_integrity_faults.py::test_a_read_error_while_hashing_for_upload_*` |
| sync/upload | duplicates on Drive | every write stops | `test_review2.py::test_duplicate_names_are_seen_*`, `test_batching.py::test_duplicate_name_on_a_target_*` |
| verify | Drive copy corrupted / missing after sync | that file not deleted | `test_faults.py::test_drive_copy_corrupted_*`, `test_drive_copy_missing_*` |
| verify | stale / partial listing at offload | never counts as verified | `test_integrity_faults.py::test_a_partial_listing_at_the_offload_*` |
| verify | Drive replaced between full verify and delete | local kept | `test_integrity_faults.py::test_drive_copy_replaced_between_*` |
| verify | rot with same size/time/inode, or EIO | UNVERIFIED, flagged, repaired by restore | `test_integrity_unverified.py` (13) |
| offload delete | unlink EROFS / EACCES / EPERM | file and record kept | `test_integrity_faults.py::test_an_unlink_that_fails_*` |
| offload delete | file grows / vanishes / rewritten mid-hash | not deleted | `test_integrity_faults.py::test_a_file_that_changes_while_it_is_hashed_*` |
| offload delete | network drop mid-offload | PARTIAL, nothing lost | `test_faults.py::test_network_drops_mid_offload_*` |
| offload delete | area swapped between batches | stops, no delete there (B60) | `test_integrity_concurrency.py::test_b60_*` |
| restore download | truncated / flipped bits | never gets the final name | `test_integrity_faults.py::test_a_damaged_transfer_*` |
| restore download | stale listing | LOST, flagged, retried (B55, B61) | `test_integrity_faults.py::test_b55_*`, `test_b61_*` |
| restore placement | ENOSPC at link, stage mkdir, stage write | parked, nothing lost (B56) | `test_integrity_faults.py::test_no_space_during_a_restore_*` |
| restore placement | EIO on the staged file | not accepted | `test_integrity_faults.py::test_a_read_error_on_the_staged_file_*` |
| restore placement | read-only sub-folder | comes back read-only | `test_integrity_faults.py::test_a_read_only_sub_folder_*` |
| history move | move fails | new version never overwrites the old | `test_integrity_faults.py::test_a_failed_history_move_*` |
| rebuild | garbage manifest / offline midway | that container skipped / nothing changed | `test_integrity_faults.py::test_a_garbage_manifest_*`, `test_offline_in_the_middle_of_a_rebuild_*` |
| any | clock backwards | cleaner paused until sane | `test_faults.py::test_clock_backwards_*`; random campaign `op_clock_back` |
| any | DB read-only / locked | nothing deleted without its record | `test_integrity_faults.py::test_a_read_only_database_*`, `test_a_locked_database_*` |
| any | DB WAL truncated / garbage tail | survived | `test_integrity_faults.py::test_a_damaged_tail_of_the_database_journal_*` |
| any | garbage plan file | recovery goes on | `test_integrity_faults.py::test_a_garbage_plan_file_*` |
| any | DB lost its last commits | offload recovered from plan files (B57) | `test_integrity_faults.py::test_b57_*` |

**Crash after every write step** (`test_integrity_crash_steps.py`). A real child process is killed after each write step
of an offload (72 steps) and a restore (128 steps): unlink, rename, link, mkdir, rmdir, chmod, utime, setxattr, fsync,
open for write, every DB commit, every Drive write. Each step runs three variants:

- `kill`: kill -9 only;
- `lostfs`: kill, then every directory operation not followed by a directory fsync is undone (a lost fsync of the
  filesystem);
- `lostdb`: kill, then the last DB commit is undone (a lying flush).

After each case recovery runs. Then the invariants are checked (no lying record, every byte recoverable, lock matches
state), and a full restore must give back a byte-identical tree. **600 cases plus an enumeration check: 601 of 601 pass**
(after B53, B54, B57, B58).

**Real daemon killed with SIGKILL** at a seeded moment of a real-rclone offload or restore. It is restarted, restored,
checked with `verify`, and the manifest compared (`test_integrity_daemon_kill.py`). 3 seeds × 2 ops in the suite pass.
Extra run: 20 seeds × 2 ops (seeds 100 to 119), **40 of 40 pass**. The kill
landed with the database at: offload LOCAL 11, mid-transaction 7, OFFLOADED 2; restore mid-transaction (RESTORING) 13,
OFFLOADED 5, LOCAL 2. A revoke followed at once by kill -9, three timings (`test_integrity_concurrency.py`):
comes back in dry-run, `verify` clean, exact tree after going live again.

## Stage 4: in-use table

Real child processes and the real /proc scan; fake clock.

| case | result | test |
| --- | --- | --- |
| executable inside the folder runs | refused `in_use` (name + pid), even with `--force`, before the lock | `test_integrity_inuse.py::test_a_container_in_use_*[exe]` |
| working folder inside | refused | `...[cwd]` |
| file memory-mapped (file closed) | refused | `...[mmap]` |
| file open for write | refused | `...[write]` |
| file open for read | refused | `...[read]` |
| file read into memory and closed | **not detectable** (documented: DESIGN, D46) | `test_read_into_memory_and_closed_is_not_detectable` |
| program starts after the first check | caught by the re-check after the lock / before the first delete | `test_a_process_that_starts_after_the_first_check_*` |
| program exits during the offload | refused when asked, consistent, offloadable after | `test_a_process_that_exits_during_the_offload_*` |
| other user/mount/PID namespace, area bind-mounted elsewhere (Flatpak, containers, portal) | refused (matched by device + inode, D47); the path-only scan misses it | `test_d47_*[fd, cwd, mmap]` (`unshare -Urm --pid`) |
| file-mode container open | refused | `test_a_file_mode_container_in_use_*` |
| make-room / cleaner with the only candidate in use | nothing touched, urgent notice | `test_make_room_and_the_cleaner_skip_*` |
| lock reconciler, folder opened by hand and in use | not closed (urgent `lock_in_use`), closed once free | `test_the_lock_reconciler_does_not_lock_*` |
| noatime | irrelevant: atime never read; a reading process keeps it not idle; idle counts from the last sample | `test_noatime_does_not_matter_*` |
| sampling cost | at most one `last_active` write per container per 10 min | `test_sampling_writes_last_used_at_most_once_per_ten_minutes` |
| settings | `idle_days` ≥ 3, `in_use_check` only true, `recent_change_minutes` default 360 / min 10, all bound to go-live | `test_idle_days_*`, `test_the_in_use_check_*`, `test_recent_change_window_*`, `test_the_guarding_settings_*` |
| changed 1 h ago, `--force` | refused `active` | `test_a_container_changed_within_the_window_*` |
| below idle_days | needs confirmation; never overrides in-use | `test_manual_offload_below_idle_days_*` |
| `--trial` | skips only the quiet window; live only for `hotswap-trial` | `test_the_trial_override_*`, `test_daemon_process.py` |

**Concurrency** (`test_integrity_concurrency.py`):

| case | result |
| --- | --- |
| second daemon, another runtime dir, same DB | refused `already running` (B59) |
| second job for a container with one queued | refused (`already_queued`/`busy`) |
| edit after the full verify, before the delete | kept, DIRTY; synced after the next restore (Q3) |
| a file saved into the folder during a restore | your bytes win; the Drive copy stays on Drive / kept aside |
| renamed, or moved to another collection, mid-offload | nothing lost, followed, exact tree after restore |
| area replaced by a copy mid-offload | nothing deleted on the copy |
| area identity changes between batches | stops before the next delete (B60) |
| daemon killed right after a revoke (3 timings) | dry-run, `verify` clean, exact tree |

Edits during a sync are the existing `test_faults.py` / `test_batching.py` tests (named in the fault table).

## Stage 5: invariants and the random campaign

`tests/test_integrity_random.py` builds on `test_random_ops.py`. Each seed starts with 3 containers and then runs 60
random operations:

- user edits, adds, deletes and renames;
- pin and unpin;
- offload, restore, sync, make-room and ticks;
- re-register;
- restarts;
- about 30 % of transfers run in a child killed with kill -9 at a random crash point;
- random Drive faults;
- **new:** bit rot keeping size, time and inode; a program holding a file during an offload or make-room; the clock
  jumping back; a stale Drive listing during a restore; `verify`.

After **every** operation, I1 to I7 are checked:

| | invariant |
| --- | --- |
| I1 | Drive saw no overwrite or removal without a history move |
| I2 | every file is recoverable: present with its bytes, or EVICTED / flagged LOST with the right MD5 live on Drive |
| I3 | OFFLOADED / PARTIAL / RESTORING are locked; LOCAL is open unless held for attention |
| I4 | after every restart: no open transaction, no EVICTING row, no stale stage |
| I5 | nothing outside the area changes |
| I6 | no lying record: SYNCED means those bytes and that Drive MD5; EVICTED means absent with the Drive MD5; UNVERIFIED only flagged; rot never reaches Drive |
| I7 | an open LOCAL folder has its own mode back and no lock xattr; a folder in use is never locked or deleted from |

At the end, rot must be reported by `verify`, repaired by offload + restore, and every tree must equal the model.

Results:

- **Campaign (final code): 2000 seeds × 60 ops, 0 failed** (120,000 operations, 12,026 of them a kill -9 child, 6,312 bit
  rot, 7,430 a program holding a file; 1028 s on 20 workers).
- Seeds `0` to `1999`, 60 ops each, 20 workers, about one op in ten a crash child.
- Summary and op counts: `docs/experiments/2026-12-07-integrity-campaign-summary.md`.
- Before the campaign: 200 development seeds (`500000`+); B61 and B62 came from seeds 500001 and 500008.
- First full run (before B64; the first B63 fix landed while it ran): 2000 seeds, 15 failed. Triage:
  - B63: seeds 116, 467, 519, 577, 634 and 834 (stale `lost_files`, rot behind it never repaired);
  - B64: seed 70 (no live manifest after a kill mid-rewrite);
  - the first B63 fix hid an UNVERIFIED file behind the cleared flag: seeds 1499, 1577, 1628, 1691, 1712, 1854 and 1869
    (I6 caught it; fixed before commit, regression test added);
  - harness: seed 556. Five clock jumps back put recorded changes more than 2 days in the future, so the container was
    rightly `active` at the final offload; the final step now advances past the total jump.
  All 15 pass after the fixes.
- Replay any seed:
  `HOTSWAP_IRANDOM_SEED=<seed> HOTSWAP_IRANDOM_STEPS=60 python3 -m pytest tests/test_integrity_random.py -k one`.
- Rerun the campaign:
  `python3 -m tests.harness.campaign --seeds 2000 --base 0 --steps 60 --jobs 20 --out results.jsonl`.

## Stage 6: quarantine (design only, not built)

It was not built. It changes when bytes are finally deleted, and a change like that deserves its own review run rather
than the tail of this one. Proposed design:

- **What:** `eviction.quarantine_days` (default 0 = off). An offload does not unlink a verified file; it renames it
  (same filesystem, `renameat2(RENAME_NOREPLACE)`) into `<area>/.hotswap-quarantine/<txn>/<rel>`. The row becomes
  EVICTED with a `quarantined_until` time.
- **Free space:** quarantined bytes still use the disk. The cleaner counts them as freeable and deletes the oldest
  quarantine first, before any new offload, and only past its time unless space is below `low_free_gb`.
- **Restore:** for a quarantined file, first `link` it back from quarantine (after an MD5 check against the record),
  then download whatever is not there. This also makes a mistaken offload instant to undo.
- **Safety:** quarantine lives on the area, so the mount guard and the per-batch area check (B60) apply. Deletion
  inside quarantine goes through the same window, and the in-use check runs at quarantine time.
- **Tests needed:** the crash-step matrix over the new rename and delete steps; the random campaign with an op that
  expires quarantine.

## Open questions (your decision)

- **Q1. An edit that keeps size and mtime.**
  - Example: `rsync --inplace -t`, or an editor followed by `touch -r original`, changes `save.dat` but keeps its size
    and mtime.
  - At the next offload the re-hash sees different bytes with the recorded stat. Since B48 the file becomes UNVERIFIED:
    never uploaded, never deleted, container flagged. The restore puts back the Drive copy and keeps your bytes in
    `.hotswap-kept/`.
  - The alternative is to trust such a file as an edit. That brings back B48: a rotten file would then be uploaded over
    the good copy.
  - **Recommendation: keep the current rule.** No bytes are lost either way, and the notice says where the kept copy is.
- **Q2. Two daemons with two different databases on one area.**
  - Example: a second config file whose `[paths] db` differs, pointing at `/mnt/hotswap`.
  - B59 stops a second daemon on the **same** database only. A lock file kept open on the area would make `umount`
    fail with "target is busy".
  - **Recommendation:** a heartbeat file `<area>/.hotswap-daemon`, holding the database path, pid and time and
    rewritten every tick. A daemon refuses to start when another database's heartbeat is less than 3 minutes old, and
    an offload re-checks it before the first delete.
- **Q3. An edit inside a locked PARTIAL folder stays local-only.**
  - Example: the user `chmod`s a PARTIAL folder open, edits `a.bin`, and closes it again, or an offload keeps a file it
    found changed.
  - The file is DIRTY and kept, but a locked container is never scanned or synced (B19), so the edit reaches Drive only
    after the next restore.
  - **Recommendation:** let the sync upload DIRTY rows of a locked container through the daemon's window (the rows are
    known; stat-checked before and after the upload).
- **Q4. A forward clock jump.**
  - Example: an RTC fault moves the clock forward 40 days. Every container then looks idle.
  - A cleaner run (only when space is low) could offload containers that are really in daily use. The in-use check and
    the 6 h window still hold, but a game you closed yesterday could go.
  - **Recommendation:** treat a jump of more than 1 day between two ticks like a backwards jump (pause the cleaner until
    a sane tick) and log it.
- **Q5. A manifest missing for a reason the journal does not know.**
  - Example: someone deletes `Games/<name>--<id>/.hotswap-manifest.json` in the Drive web page while the container is
    OFFLOADED.
  - B64 covers the case the journal knows about (a crash mid-rewrite). Here `restore` reads no manifest, sets ATTENTION
    `manifest_missing` and refuses. `resolve --action clear` removes the flag, but the next restore refuses again, and
    nothing rewrites the manifest of a container that is not LOCAL. The bytes are safe on Drive and the database has
    every row, so nothing is lost, but no command is meant for this case (a history restore of one of its files
    happens to rewrite the manifest, which is not something a user would guess).
  - **Recommendation:** a `resolve --action rewrite_manifest` that writes the manifest from the database (as B64's
    recovery does) and then restores. A missing file then shows up as LOST, flagged, as usual. Not done automatically
    in `restore`, because an unexplained missing manifest may mean someone is changing the Drive folder by hand.

## Still not proven

- **The undetectable in-use cases (D46, D47):** read into memory and closed; use between two samples; a working folder
  below a container root through another namespace; other users' processes.
- **Real power loss.** Lost fsyncs are simulated: directory operations without a directory fsync are undone, and so is
  the last DB commit. Torn writes inside a file, reordering across files, and firmware that lies about flushes are not
  modelled. ext4 `data=ordered` is assumed.
- **Real Drive under faults.** The fault matrix uses the fake Drive and the real rclone binary against a local folder.
  On real Drive only the fidelity subset ran here (plus phase 6's tests).
- **Flatpak Steam on this machine.** The namespace detection was tested with `unshare`, not with a real Flatpak app.
- **The real partition.** ext4 on `/dev/nvme0n1p3` was not used. The sandbox is on the root filesystem (also ext4,
  relatime), and xattrs and sparse files behaved the same there.
- **Hard links and other refused types** are refused, not preserved (D43).

## Runbook changes

- 3.4 and 4.4 use `hotswap offload hotswap-trial --force --trial`, and say what `[active]` and `[in_use]` look like.
- 4.6b is the new optional `hotswap verify` step.

## Housekeeping

- Experiment records are in `docs/experiments/`. Stage 0's record is committed.
- Sandboxes are removed with `python3 -m tests.harness.sandbox clean`: 24 leftovers (kept failing seeds, earlier stages)
  were removed at the end, none is left. The real-Drive test folder was removed and confirmed absent.
- Not pushed.
