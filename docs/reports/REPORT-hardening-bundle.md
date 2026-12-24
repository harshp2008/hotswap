# Report: hardening bundle (B69, B70, B80 for a locked container; runbook; real-area check)

2026-12-10, branch `hardening-bundle` off `main` (`7d133b5`). Not pushed, not merged.
**Revert point for the whole run: `7d133b5`.**

## Read this first

**Fixed**

- **B69**: an upload killed half-way no longer leaves an object on Drive that nothing names. hotswap writes the name down
  before the transfer, and recovery moves its own leftover to the Drive history.
- **B70**: a manifest replace killed half-way repairs itself in dry-run too, and `go-live` then works.
- **B80 for a container already locked**: an offload that finds one of its files missing or different on Drive is
  cancelled before any delete, and nothing is marked DIRTY inside the lock.

**Needs your decision** (nothing was changed for these)

1. **The date was wrong (ahead) and is corrected: a container changed meanwhile cannot be offloaded until the date catches
   up.** Example: the laptop shows 20 December for an hour, you edit a game's save, the date goes back to 10 December. Until
   20 December the cleaner skips that game, and a manual `hotswap offload --force` is refused too. The notice you get says
   only "no container can be offloaded". Way out today: change any file of that container once; it is then an ordinary
   "just changed" container.
   *Options:* (A) leave it; (B) **recommended:** an urgent notice that names the container, the reason and the date it
   ends, with that way out; (C) when the date is corrected, treat a stamp in the future as "changed just now". (C) also
   frees space sooner, but it touches D63's choice, so it is yours.
2. **B81, new (already in `main`): after the daemon was killed while it wrote a manifest, `hotswap verify` can say `EXTRA` and
   exit 4 for a minute or more.** Example: an upload fails once, so hotswap waits a minute before it tries again; the daemon is killed in that
   minute; you start it and run `verify`: it lists `.hotswap-manifest.json.hotswap-tmp` as `EXTRA` until the minute is over
   (up to 30 minutes after several failures). Every file is right.
   *Options:* (A) leave it and run `verify` again later; (B) **recommended:** report that one name as `PENDING` while the
   manifest is due to be written again; every other unexpected object stays `EXTRA`. (B) makes `verify` say less, so I did
   not do it unasked.

**Leave as is** (analysed, tested): recovery's DIRTY mark in an open container, and `history-restore` asking for
`--version` after a rebuild. See "Stage 4".

**Still open, small** (details under each stage)

- An *open* container with a file that is *different* on Drive still loses its other, verified files and ends PARTIAL
  with attention `drive_changed` (an existing test expects it). Missing on Drive cancels everything; different does not.
- If Drive loses a file between the verify and the delete of an offload of an *open* container, that file can still be
  DIRTY inside the lock. `hotswap resolve --action reupload`, and a file that changed during an interrupted offload, can
  do the same. Nothing is deleted; a restore clears it.
- A container's very first manifest write, killed half-way: dry-run still refuses to write over the scratch object
  (nothing in the journal names it). Live mode repairs it and `go-live` is not blocked.

**Tests whose expectation changed:** two, both B70, listed below.

Nothing weakened verify-before-delete, the journal order, the lock logic, the go-live gate or the mount guard.

## The one failing test in the final suite

The suite of 17:11 failed one real-daemon kill, `offload-2`; the baseline suite had failed none. **Its traceback was not kept**, so
its cause is inferred: with the same steps, killed near the same moment on a loaded machine, it failed **10 of 80 times on this branch and 12 of
80 on `7d133b5`**, all 22 in the same way (B81). So this branch did not add it. Details, and a *suspected* overlap between a typed `hotswap sync`
and the daemon's own sync: `docs/experiments/2026-12-10-hardening-b81-cause.md`.

## Counts

| | before (`7d133b5`) | after (code of `9a900f9`) |
|---|---|---|
| full suite: run / passed / failed / errors / skipped | 1676 / 1657 / 0 / 0 / 19 (18 skipped, 1 expected failure: B70) | first run 1791 / 1772 / **1** / 0 / 18 (`offload-2`, see above), 1298 s; second run **1791 / 1773 / 0 / 0 / 18**, 918 s |
| random campaign, 2000 seeds x 60 | 0 failed, 1589 s | **0 failed**, 1342 s |
| real daemon kill -9, extra (seeds 100 to 119 x 2) | 39 of 40 (offload-108: B81), 1879 s | **40 of 40**, 1208 s |

## Stage 1: B69 (D70)

New table `uploads`: path on Drive, container, MD5, size. One commit before the transfer; removed in the same commit that
makes the row SYNCED. `recover_remote()` (at the start, and on every tick while Drive answers) looks only at those names:

| the entry's file | what recovery does |
|---|---|
| has a row NEW or DIRTY | nothing: the next sync uploads it again |
| has any other row, or its container is gone | drops the entry, touches nothing on Drive |
| has no row, live mode, the object's MD5 and size match, the file is not back on the laptop, and the container's manifest does not name it | moves the object to the Drive history (`remote_ops` LEFTOVER) |
| has no row, the object is missing or different | drops the entry, touches nothing on Drive |
| Drive down, manifest unreadable, container busy or held for a mass delete, dry-run | keeps the entry for later |

`tests/test_b69_leftover_uploads.py`, 35 tests: kill after the transfer, then renamed, deleted, two leftovers, the owner's
own object beside it, Drive down, and real kill points inside the recovery itself. On the unchanged code all 31 tests of
the first version failed (4 of them with `['new.bin'] == []`). The campaign has a new operation `leftover`.

| switched off | tests that fail |
|---|---|
| the entry before the transfer | 30 |
| recovery reads the entries | 25 (and 37 of 60 campaign seeds) |
| MD5 and size compared | 2 |
| the manifest asked | 1 |
| entries left out of the database copy on Drive | 1 |

Not covered: an rclone child that outlives a `kill -9` of a daemon started by hand and finishes after recovery looked; a
file that changed, or a transfer that was corrupted, during the upload (its MD5 was never written down: left alone); a
database rebuilt from nothing (it has no entries); two objects of the same name on Drive (left alone). Identical bytes you
put yourself under exactly that name would go to the Drive history, from where they can be restored.

## Stage 2: B70 (D71)

`DriveStore.put_bytes` lets dry-run write over one object only: the one named exactly `.hotswap-manifest.json.hotswap-tmp`
in a container's own folder, while the journal holds an open replace of that container's manifest. `go-live` itself is
unchanged: it refuses an open Drive operation, and the repair closes it.

`tests/test_b70_dry_run_repair.py`: before the fix 6 failed; now all pass. Wrong name, another container and no open
journal entry are still refused; live and dry-run end the same. Five mutations, each caught.

**Expectations changed, both in `tests/test_integrity_faults.py`:**

- `test_b70_the_manifest_is_whole_again_in_dry_run`: the expected-failure mark is gone; it passes.
- `test_b70_go_live_refuses_the_state_and_removing_the_leftover_repairs_it` said "refused until you repair it by hand". It
  is now `test_b70_go_live_accepts_the_repaired_state_and_refuses_only_while_the_repair_is_open`.

## Stage 3: B80 for a PARTIAL container (D72)

When the verify pass of an offload of a locked container finds a planned file missing or different on Drive, the offload
is cancelled before any delete. The container stays PARTIAL and locked with every file's state as it was, and an urgent
notice `drive_missing` names it (a *different* file gives the existing `drive_changed`). The cleaner skips it until you
restore; the next sync then uploads the file. If Drive changes between the verify and the delete, the delete stops there.

`tests/test_b80_partial_container.py`, 23 tests: missing, wrong MD5, stale listing, Drive down, each with real kill
points. Before the fix 10 failed. Five mutations, each caught.

## Stage 4: analysed, not changed (`tests/test_hardening_stage4.py`, 16 tests)

**(a) The date set back: NEEDS_DECISION**, see point 1 at the top. The notice `no_candidate` exists and is urgent, but
gives no reason. Tested: the wait ends when the date catches up, or at once when a file of the container changes.

**(b) Recovery's DIRTY mark: leave as is.** Six cases (PARTIAL, a folder at 0000 by hand, only the locked flag; with
nothing or with other bytes on Drive): never DIRTY in a lock, the operation waits. In an open container the file becomes
DIRTY, the sync hashes it first, and Drive ends with the laptop's bytes. With the lock check switched off, the six lock cases fail.

**(c) `history-restore` after a rebuild from nothing: leave as is.** It asks for `--version` exactly when a path has
versions from both before and after the rebuild and one from before carries a higher counter than one written after. The
counter is shared by all files and restarts at 0. Example: a save has an old version numbered 40 from before the rebuild
and a new one numbered 3: it asks. With versions from one side only, or once the new counter has passed 40, it picks by
itself. It never picks wrong.

## Stage 5: the runbook

Every command of sections 0 to 4 that does not need the real partition, `sudo`, `pipx` or GNOME was run in a throwaway
setup (a `/tmp` venv, a folder as the area, a local folder as Drive):
`docs/experiments/2026-12-10-1651-hardening-runbook-rehearsal.txt`. Every "Expect" matched, `scan-stats` and `setup-area`
included, except:

| runbook said | now |
|---|---|
| branch `phase7-prep` | `main` |
| only `lost+found` on the partition | also `_unmanaged`; section added |
| nothing about a busy partition | `umount` in 2.2 and 2.6 needs Heroic and its games closed |
| repair B70 by hand | repairs itself |
| `[active] hotswap-trial ...`, `[in_use] ...` | the code stands at the end of the line |

Not checked: the GNOME steps (4.1, 4.5, 4.6), `sudo`, `pipx`, the real partition and the real Drive.

**`_unmanaged`:** no bug. In the rehearsal (an area with an `_unmanaged` folder) the trace of `setup-area` (1,032 system
calls) and of the daemon (436,454) has no call that names it and none that lists the top of the area; all 16 entries kept
their times, mode and size. `tests/test_unmanaged_folder.py` (5) keeps it so. One thing the trace does show: to see
whether a program is using a container, the daemon reads `/proc`, so it sees the *paths* of a game running from the real
`_unmanaged`. It reads those links, not the files.

## Stage 6: the real-area check (D73)

`scripts/check_real_area_untouched.sh` now compares the mount, the top folder's inode, owner and mode, the names at the
top except exactly `_unmanaged`, and `lost+found` with its times. It no longer compares the top folder's times and the
used bytes: `_unmanaged` changes them all the time. So something created *and* removed again at the top between two
checks is no longer seen. Against the old baseline
the new check found no real difference (`lost+found` still has the times recorded on 6 December). `tests/test_real_area_check.py`
has 17 tests; on the old script the 3 that need the new rule failed, and without the filter 1 fails.

## Real area and home

`check_real_area_untouched.sh`: before the first stage the old script differed only through `_unmanaged`; with the Stage 6
rule, at 17:11, 18:15 and 21:06: `REAL AREA UNTOUCHED`.

`check_real_home_untouched.sh` differs from its baseline of 7 December: newer times on the Claude, GSConnect and MIME desktop
files, and a Heroic launcher and Ubisoft menu folders from 8 December. All of that was there when this run began, and the
home listing at 21:06 is identical to the one at the start. No hotswap file is in it.

## Still unproven

Fake Drive, injected clocks and fake faults only. Nothing ran against the real Drive, partition or desktop;
`tests/test_real_drive.py` was not run.
