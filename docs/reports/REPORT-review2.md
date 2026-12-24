# Report: second adversarial review (verify-before-delete, offline, go-live, hooks)

Branch `review2`, based on `phase6b` at `0ec409c` (revert point). Not pushed. Every test ran on throwaway areas under
`/tmp/hotswap-sandbox.*` with the fake Drive, or a local folder through the real `rclone` binary (v1.60.1). One real-Drive
check ran inside the throwaway folder `gdrive:HotSwap-TEST-20261207-104011` (about six files of a few bytes each). That
folder was purged, and a listing confirmed it was gone. Nothing touched `/mnt/hotswap`, the real `HotSwap/` Drive folder,
`~/.local/share/applications` or `~/.local/bin`. `scripts/check_real_area_untouched.sh` and
`scripts/check_real_home_untouched.sh` passed before and after every stage. Hook tests use a throwaway `XDG_DATA_HOME` and
`XDG_RUNTIME_DIR`. There was no sudo and nothing was installed.

## Result in one paragraph

The review found 8 new bugs, B32 to B39. Each was fixed with a small change and a regression test. Every test was
checked to fail with only its fix reverted (`git stash` of the source file). Three bugs could lose or hide data:

- **B32:** an I/O error in the middle of a delete batch marked files that were already unlinked as SYNCED. The next scan
  then took them for user deletions, and after the grace period their Drive copies were moved out of the live path.
  This was reproduced end to end.
- **B36:** an unreadable sub-folder was taken for a user deletion, with the same consequence.
- **B33:** a file the scan cannot represent (a control character in its name, an unreadable folder, too many folders
  deep) was locked inside an OFFLOADED container without ever being on Drive.

The other five could mislead or stall the daemon:

- **B34:** the hook time limit did not hold, and hook output was unbounded.
- **B35:** rclone silently skips some names (measured on real Drive too).
- **B37:** the container's own folder name was not checked, and launcher values were not escaped.
- **B38:** two runs of one hook shared one private copy.
- **B39:** a partial offload was reported as a cancelled job.

Two findings need a decision from you and were not fixed: the go-live record does not cover the safety settings, and
unregister deletes an adopted launcher. Both are under "Open questions". The verified "not bugs" cover:

- Drive changing after verification.
- Losing the network between delete batches.
- 340 seeded random verify-before-delete runs.
- 20 random-name round trips through real rclone.
- 150 random crash/fault seeds of 60 steps.
- A tampered `.meta` trying to get a script approved.

All of these held.

## Test counts

| run | tests run | passed | failed | errors | skipped | record |
| --- | --- | --- | --- | --- | --- | --- |
| before (Stage 0, `0ec409c`) | 592 | 576 | 0 | 0 | 16 | `docs/experiments/2026-12-07-1024-review2-stage0-baseline.md` |
| first final run (`fe2cf09`): the B37 behaviour change failed one earlier test | 685 | 668 | 1 | 0 | 16 | `docs/experiments/2026-12-07-1100-review2-final.md` |
| after (Stage 2, `1a38075`) | 685 | 669 | 0 | 0 | 16 | `docs/experiments/2026-12-07-1105-review2-final2.md` |
| full suite at `6595c9a` with the random crash/fault test widened to 150 seeds x 60 steps | 979 | 961 | 1 | 0 | 17 | `docs/experiments/2026-12-07-1110-review2-random-ops-150x60.md` |

About the wide run: 979 run, 961 passed, 1 failed, 17 skipped. The one failure is the odd-name test B37 changed, the same failure as in the first final run (the run collected the tests before that test was updated). `test_random_ops.py` was named on the command line next to `tests`, so pytest collected it twice: each of the 150 seeds ran twice (300 of 300 passed), and its replay test was skipped twice (hence 17 skips, not 16). The 16 skips are unchanged: the gated real-Drive tests and the tests that need root or a second user. New tests are all
in `tests/test_review2.py`. Each earlier regression test (B1 to B31) was re-run in the full suite and passes. One earlier test,
`test_container_names_with_odd_characters_resolve_exactly`, now expects B37's refusal (see B37).

## Findings, ranked

### 1. Could lose or hide data

**B32: an error inside a delete batch put already-unlinked files back to SYNCED (fixed, 5 tests).**
Example: an offload of 12 files with `batch_files = 50`. File 7 raises `EIO` on read, or it vanishes between its
`lstat` and its `open`. The OSError escaped `_one`, and `_abort` set every EVICTING row back to SYNCED, including files
1 to 6, which were already unlinked. The container went back to LOCAL and was unlocked. The next scan saw six SYNCED
files missing and recorded them as USER_DELETED. After `delete_grace_hours` the propagation moved their Drive copies
into `.history`, so the only copies were now outside the live path, and the files were shown as deleted by the user.
`/tmp/claude-1000/.../b32_consequence.py` reproduced this end to end before the fix.
Fix: an OSError is now that file's own outcome (`_one_guarded`):
- If the file is still present, it stays and nothing is deleted.
- If it is gone, it becomes EVICTED only if the live Drive entry has the verified size and MD5.

The batch then commits normally. `_abort` sets a row back to SYNCED only if its file is still there. Otherwise the row
stays EVICTING and the transaction stays open for crash recovery: the container stays locked and an urgent
`offload_interrupted` notice is raised. A read error during verification now cancels only that file, where before it
failed the whole offload.
Tests: `test_b32_error_mid_batch_*` (EIO, FileNotFoundError), `test_b32_error_after_an_unlink_*`,
`test_b32_abort_outside_a_file_leaves_the_gone_files_to_recovery`, `test_b32_unreadable_file_at_verification_*`.

**B36: an unreadable folder was a user deletion (fixed, 1 test).**
Example: `saves/` is synced, then becomes mode 000 (a tool or a permission mistake). The walk skipped it with an
`unreadable` notice, and the scan took every file under it for a user deletion. After the grace period the propagation
moved their Drive copies into history. Its B17 `lexists` check also fails inside an unreadable folder, so that check did
not stop it. The rows were dropped. When the folder was readable again, the files were uploaded as new, and their
history was split.
Fix: `Walk.unseen` lists what could not be read. Rows under it are neither deleted nor changed. B33 keeps such a
container from being offloaded.

**B33: entries the scan skips were locked away unsynced (fixed, 6 cases).**
Example: `Games/g/save\x07.dat` (a control character, B24), an unreadable `cache/`, or a file 101 folders deep. The scan
skips these with a notice only. Neither the rescan before the lock nor the B19 walk after it looked at the skipped
entries. The offload locked the container and showed OFFLOADED although these entries had never been uploaded, and a
locked container is never synced. B24 had only been tested at registration, not at offload.
Fix: any walk problem of kind `bad_name`, `unreadable`, `depth` or `mountpoint` refuses the offload with code
`unsyncable`, both before the lock and inside it. The container stays LOCAL and open.
Tests: `test_b33_*` covers the three kinds, each before an offload and during the offboard hook.

### 2. Could mislead or stall the daemon

**B34: the hook time limit and output bound (fixed, 3 tests).**
1. A hook that starts a child in its own session (`setsid sleep 60 &`, or anything that daemonizes) while the child
   keeps stdout open. `killpg` at the limit could not reach the child, and the second `communicate()` had no limit. The
   worker thread waited 60 s on a 2 s limit, and no offload, restore or sync ran meanwhile.
2. A script that exits at once but leaves `sleep 30 &` holding the pipe was reported as timed out after the full limit.
3. `yes | head -c 100M` held 286 MB, because the output was collected in full before it was cut to 8 KB. `yes` for the
   60 s default would be many GB, enough for the OOM killer to kill the daemon.

Fix: `_collect` reads with a hard deadline and keeps only the last 8 KB. After the script exits, it reads for 1 s more,
then kills the process group. Exit is checked with `waitid(WNOWAIT)`, so the group id cannot have been reused before the
kill. A child in its own session is no longer waited for. It is not killed either: see "Still unproven".

**B35: names rclone silently skips (fixed, 2 cases; measured locally and on real Drive).**
rclone 1.60.1 exits 0 but does not upload:
- A name containing U+201B, rclone's own escape character.
- One of two names in one folder that differ only by Unicode normal form, for example `café` in NFC and NFD. rclone
  logs "Duplicate object found in source - ignoring".

Both were measured with a local folder and in the throwaway real Drive folder. Such a file can never be verified: it
stayed NEW for ever with "Drive copy does not match", and the container could never be offloaded, with no reason given.
Fix:
- U+201B counts as a bad name (B24).
- Normal-form twins are a `bad_name` problem, and both stay in the walk, so neither looks deleted.
- The preflight refuses both, and the `bad_names` notice now names both cases.

**B37: the container's own name was not checked, and launcher values were not escaped (fixed, 7 cases).**
Names inside a container were checked, but the container's folder name and its collection's were not, although both are
part of every Drive path (`<collection>/<name>--<id8>`). A tab, a newline or U+201B there made every upload unverifiable.
Separately, a container path with a newline or a backslash (renamed after registration) went verbatim into `Path=`,
`Icon=` and `Exec=` of a generated `.desktop` file. A newline ended the line and could add a key, such as a second
`Exec=`.
Fix: the preflight checks the folder's own name. Launcher values are escaped as the Desktop Entry spec requires.
Behaviour change: the earlier test `test_review_adversarial.py::test_container_names_with_odd_characters_resolve_exactly`
registered a container named `new\nline`. The first final run caught this (1 failed,
`docs/experiments/2026-12-07-1100-review2-final.md`). The test now expects that name to be refused at registration, and
the other odd names (`100% done`, `-dash`, `sp ace`) still resolve exactly. A container already registered under such a
name, from before this fix, is not re-checked. Its uploads stay unverifiable, so it is never offloaded and nothing is
lost, but no notice says why. This is listed under "Still unproven".

**B38: concurrent runs of one hook shared one private copy (fixed, 1 test).**
Example: a manual `hotswap hook run` on an API thread while the worker's reconciler runs the same hook, or a newly
approved version runs while the old one is still running. Both runs wrote `<container>-<event>.<pid>` with `O_TRUNC`, so
the first run's bash read the second run's bytes. In the test it silently skipped its own last line and still reported
exit 0. The second run's cleanup also removed the first run's copy. Each run executes the bytes it hashed only if it has
its own copy.
Fix: `mkstemp` gives each run its own exclusive copy in the private 0700 run folder.

**B39: a partial offload was reported as a cancelled job (fixed, 1 test).**
Example: an offload deletes 4 files and keeps 1 (changed during the job). The result lists the kept file under
`cancelled`, and the job runner called every non-empty `cancelled` a cancelled job. The user saw "cancelled", meaning
nothing happened, and the undo was not linked. This was found while writing the B32 tests.
Fix: a job counts as cancelled only for `cancelled: True` (a restore or a dropped job), or when an offload removed
nothing.

### 3. Minor (noted, not fixed)

- **A revoke or a reload to dry-run does not stop a running restore.** The offload loop checks `ctx.dry_run` at every
  batch. A restore runs to its end and can still replace a present file proven corrupt (stat unchanged, live Drive copy
  matching). The replaced file goes to the stage dir and is never deleted, so nothing is lost. It is still a write after
  the user said "stop".
- **`_delete_disposables` checks `realpath` and then calls `rmtree`.** A component swapped for a symlink in between, a
  window of microseconds, could redirect the removal. This is the same residual class as the accepted unlink window
  (B8 notes), and the area is locked at that point.
- **A form entry name that starts with `-`** makes the generated script fail cleanly at the first primitive call.
- **Two form entries with the same slug** (`My Game` and `my-game`) share one `.desktop` file, and the second overwrites
  the first.
- **The manual `hook run` op runs regardless of container state**, even while the container is locked or being
  restored. The script then sees a locked folder and usually fails. This is intended as a debugging aid, but it is not
  documented.
- **Waiting jobs are held in memory (D32, known).** A daemon restart while offline drops them. Nothing is lost: the
  files stay local and SYNCED.
- **The delete batch of an offload is fixed at 50 files** (`OffloadEngine.batch_files`), while `sync.batch_files` sets
  only upload and download batches. This is harmless but not documented.

## Open questions (need your decision)

### Q1. Should the go-live record cover the safety settings, not only the identity?

`golive.record_allows` compares only the identity (`mount`, `drive_remote`, `area_id`, UUID). The record stores
`config_hash`, but nothing checks it. Measured with `golive_hash.py`: after `hotswap go-live`, I edited the config to

```toml
[area]    require_mountpoint = false
[history] enabled = false
[sync]    delete_grace_hours = 0
```

`hotswap reload` accepted it, and the daemon stayed live after a restart. With `require_mountpoint = false`, an unmounted
area lets the empty mount-point folder look like the area. With history off and no grace period, a user deletion removes
the Drive copy outright at the next sync.

**Recommendation:** bind the safety-relevant settings to the record (`area.require_mountpoint`, `history.enabled`,
`history.keep_days`, `sync.delete_grace_hours`, `sync.mass_delete_*`). A change to any of them while live drops to
dry-run with a notice, until `hotswap go-live` is run again. Other settings stay free to change. A smaller step would be
to refuse `require_mountpoint = false` while live.
Tamper evidence: the record is a plain JSON value in the database, so anything running as you can write it. It protects
against mistakes, not against an attacker, and the docs should say so.

### Q2. Should unregister delete a launcher that an installer made and hotswap adopted?

Measured with `adopt_unreg.py`: an installer-made `metro.desktop` is adopted (hotswap adds its `X-Hotswap-*` keys so it
can park the launcher while the container is offloaded). Then `hotswap unregister metro`. The container folder stays
local and the app still works, but the installer's launcher is deleted, because the offboard treats every artifact with a
`final` reason as its own.

**Recommendation:** on unregister, un-adopt instead: unpark the launcher if it is parked, strip the `X-Hotswap-*` keys,
and leave the file. Delete only launchers hotswap generated itself (`origin = generated`).

## Verified not to be bugs

| claim checked | how | result |
| --- | --- | --- |
| A Drive change after verification never deletes a file whose copy is not the verified one | `test_drive_change_after_verification_*`: a duplicate name appears, the file is edited on the web, or deleted on the web, between `_verify_all` and the batch, with batch size 1 and 50 | every case keeps the local file. A duplicate name sets ATTENTION, and an edit or deletion fails the per-batch live listing check |
| Losing the network between delete batches keeps every file and the job | `test_connection_lost_between_delete_batches_keeps_every_file_and_the_job`: batch 1 deleted, then Drive offline | batch 1 EVICTED, the rest SYNCED and on disk, the job `waiting_network`, and it finishes when the network is back |
| Verify-before-delete under random edits, deletions, replacements, I/O errors and restarts at 6 points of the transaction | `test_random_verify_before_delete`: seeds 3000 to 3039 in the suite, plus 4000 to 4299 run once (`HOTSWAP_RV2_BASE=4000 HOTSWAP_RV2_SEEDS=300`), random batch size 1 to 3, random names | 340 of 340 pass. Every deleted file has a live Drive copy with its MD5, and every changed file is kept |
| Random names (control-free Unicode, spaces, quotes, NFC/NFD, very long names) survive the real rclone binary | `test_random_names_round_trip_through_the_real_rclone_binary`, 20 seeds | 20 of 20 pass, once B35's names are refused |
| Random crashes and faults across offload, restore, sync, edits and restarts | `tests/test_random_ops.py` with `HOTSWAP_RANDOM_SEEDS=150 HOTSWAP_RANDOM_STEPS=60`, inside a full-suite run | 150 seeds x 60 steps, each seed run twice: 300 of 300 pass. No open EVICT or RESTORE transaction, no EVICTING row, and an empty stage dir after every seed |
| Threads cannot interleave inside a database transaction | read `db.tx()`: one RLock held for the whole transaction, with `synchronous=FULL` | holds |
| A REMOTE_DELETE planned before a container is re-registered never runs | read plus the existing `test_journal` case | cancelled on re-register |
| `hotswap rebuild` from a tampered Drive `.meta` cannot get a script approved | read `hooks.adopt_meta` plus the existing tests | a script counts as approved only if it equals what the form generates, and form scripts call only primitives with quoted, validated arguments. Any other text needs a hash approval |
| Every rclone call has time limits, and an offline probe cannot become a destructive failure | `test_offline.py` (20) plus a reading of `rclone.py` and `service._execute` | holds |

## Scope, item by item

1. **Batching and verify-before-delete.** Checked:
   - Odd names, which led to B35 and B37.
   - Normalisation and case: case is already refused at registration, and NFC/NFD twins are now refused (B35).
   - Symlinks, compared by target (B21).
   - Hardlinks: each name is hashed and unlinked on its own; the other name keeps the data.
   - Empty and sparse files: MD5 of the bytes read, with the size checked.
   - Files changing during a batch: random test plus B19.
   - What "verified" means: per batch against a fresh live listing, with the local MD5 computed on the same inode at
     delete time (`_one` with `fstat` equal to `lstat`, then a second `lstat`).
   - Partial batch failure: B32.
   - Kills at journal boundaries: the random tests and `test_crash.py`.
   - Duplicate names on Drive: ATTENTION.
   - Google-native docs: no MD5, never verified, so never deleted.
   - Files only on Drive (ignored) or only local (NEW, which blocks the offload).
2. **Offline probe and queueing.** Read `rclone.probe`, `_classify` and the waiting-job loop. The 20 tests in
   `test_offline.py` cover false offline, hung calls and the time limits. The new delete-phase test covers "the probe
   succeeds, the transfer fails mid-delete". Flapping only delays the job, and every attempt re-plans from the database.
   No path found where offline becomes a FAILED destructive job or a lost one, except a daemon restart while waiting
   (D32, known).
3. **Go-live gate.** Checked on the CLI, the API socket (`reload`, `handle`) and a daemon restart (`daemon_mode`):
   - No record: the daemon stays in dry-run.
   - After revoke: dry-run.
   - Identity changed: refused.
   - Config hash changed: accepted, see Q1.
4. **Hooks and the reconciler.**
   - Hash versus exec: B38. A private copy is hashed and executed.
   - Path traversal: names are validated, and `rundir` is 0700.
   - Env injection: minimal environment, values not from the script.
   - Locked or mid-restore: the reconciler skips such containers; the manual run does not (minor).
   - Offboard twice or after a crash: idempotent, through `hook_artifacts`.
   - Removal of a launcher hotswap did not make: only adopted ones, see Q2.
   - Time limit and process group: B34.
   - Huge or binary output: B34; bytes are decoded with `replace`.
   - Missing script: skipped and logged (`no_script`).
   - Missing script folder (the working directory): the start fails as rc 126 and is logged.
   - Read-only run folder: `fire` catches the error, raises a `hook_failed` notice, and the transaction goes on.
   - `rebuild` and `.meta`: cannot auto-approve, see above.
5. **Cross-cutting.**
   - Locking order: the DB RLock is innermost, and the job lock and the area lock are taken before it.
   - The global job lock with batching: one job at a time, batches inside it.
   - `synchronous=FULL` on every connection.
   - Every earlier regression test re-run.
6. **DESIGN.md versus the code.** See the next section.

## Where docs/DESIGN.md and the code disagree (reported, not changed)

| DESIGN.md says | the code does | decided in |
| --- | --- | --- |
| uploads go one file at a time with `copyto` | batches with `copy --files-from-raw` | D29 |
| rclone retries 3, low-level retries 10 | 2 and 3, with time limits | D31 |
| a restore's temp file sits beside the final path | a stage dir on the same filesystem, then `link(2)` | D7 |
| user deletions go to the Drive trash (invariant 7 too) | moved into `.history` on Drive | D4 |
| offload: lock, then verify and delete file by file | offboard hook, then lock, verify every file, then delete in batches with a fresh live listing per batch | D30 |
| a weekly `rclone check` | not implemented | — |
| `pause_below_battery_pct` pauses transfers | only parsed | — |
| warn when the main disk falls below 10 GB | not implemented | — |
| "mount point backed by the expected loop file" | a partition with a UUID and label check | D27 |
| `hook.sh` and the `.hotswap-hooks` mirror | form.json, primitives, hash approval (DESIGN itself marks the old text as superseded) | D28 |
| unregister removes every hook artifact | also deletes adopted launchers, see Q2 | — |
| `bwlimit_idle` limits bandwidth when idle | parsed, unused | — |

## Still unproven

- **Power loss.** SIGKILL keeps the page cache. fsync calls are in place, but a real power cut was never simulated.
- **Real Drive behaviour at scale:** rate limits, 403 back-off, eventual consistency in listings after an upload. Only a
  few small files were used on real Drive.
- **The microsecond windows:** between the final `lstat` and `unlinkat` (accepted since B8), and the
  `_delete_disposables` realpath-then-rmtree gap. Both are inside a locked container.
- **The rclone name behaviour is version-specific.** B35 was measured on 1.60.1, and a newer rclone may skip other
  names. The random name test, run against whatever binary is installed, is the guard.
- **A hook child in its own session (`setsid`) is not killed.** It is no longer waited for, but it keeps running. It is
  the hook author's own process; killing it would need a cgroup, that is, systemd scope units.
- **Hooks under systemd and `.desktop` files shown by a real desktop** were never exercised.
- **The random tests cover only their operation mix:** edits, deletes, replaces, I/O errors, restarts and Drive faults.
  Concurrent API clients beyond one writer thread, and clock jumps during a batch, are not covered.
- **A container registered under a bad folder name before B37 is not re-checked.** It cannot be offloaded, because
  its uploads never verify, but nothing tells the user why.
- **Waiting jobs are lost on a daemon restart (D32).** Nothing is lost on disk, but the job is not redone automatically.

## Records

- `docs/experiments/2026-12-07-1024-review2-stage0-baseline.md`: Stage 0, before.
- `docs/experiments/2026-12-07-1110-review2-random-ops-150x60.md`: full suite with random crash/fault 150 x 60.
- `docs/experiments/2026-12-07-1105-review2-final2.md`: Stage 2, final suite.
- `docs/experiments/2026-12-07-review2-summary.md`: the review summary, with the bug list, the real-Drive probe and the
  revert hash.
