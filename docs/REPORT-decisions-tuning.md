# Report: decisions and transfer tuning

2026-12-07. Branch `decisions-tuning` off `review2` at `f5e84fc` (the revert point). Not pushed.

## Read this first

All five stages are done. Nothing was stopped early, and no change loosens verify-before-delete, the journal order or the
go-live gate.

1. **One open decision.** `hotswap hook adopt --on-offload remove` still deletes an installer's launcher when the container
   is offloaded, and nothing can write it again. The default is `park`, so you have to ask for it. Your Q2 decision covered
   unregister only. I recommend removing the `remove` choice for adopted launchers.
2. **A bug that could damage a Drive copy was found and fixed (B45).** It was there before this branch.
3. **22 earlier tests had been passing in dry-run** after Stage 1 (the 20 random-name round trips and the 2 B35 cases in
   `test_review2.py`): the test harness did not put the swapped remote in the config, so the new gate held them back. The
   harness is fixed, they run live and pass.
4. **There are no `sync.mass_delete_*` settings.** The two that do that job are bound:
   `sync.max_user_delete_pct` and `sync.max_user_delete_files`.

## Suite counts

| | run | passed | failed | errors | skipped |
| --- | --- | --- | --- | --- | --- |
| before (`f5e84fc`) | 685 | 669 | 0 | 0 | 16 |
| after | 764 | 748 | 0 | 0 | 16 |

Records: `docs/experiments/2026-12-07-1133-decisions-tuning-baseline.md` and `docs/experiments/2026-12-07-1213-decisions-tuning-final2.md`. The skips are the real-Drive tests,
which need `HOTSWAP_REAL_DRIVE_BASE` and were not run. One earlier final run had 1 failure (the test that every CLI
subcommand is exercised did not know `scan-stats`; `docs/experiments/2026-12-07-1209-decisions-tuning-final.md`). The real area and the real home were unchanged at every check.

## What changed

Every behaviour change had its test written first and seen failing.

**Stage 1, go-live binds the safety settings (D34).** The record stores the values of `area.require_mountpoint`,
`history.enabled`, `history.keep_days`, `sync.delete_grace_hours`, `sync.max_user_delete_pct` and
`sync.max_user_delete_files`. At start, on reload and wherever the mode is read, a difference drops the daemon to dry-run
with an urgent notice that names the setting and both values, and the record is suspended until `hotswap go-live` is run
again. Setting the value back does not bring live mode back. A change in either direction counts. Other settings stay free.
A record made before this change does not allow live. The go-live help and DESIGN.md say that the record is a plain
database value: it protects against mistakes, not against an attacker. `tests/test_decisions_golive.py` (28).

**Stage 2, unregister gives an adopted launcher back (D35).** It is unparked if parked, its `X-Hotswap-*` keys are removed
and the file stays. If another file has taken its place, the parked copy is kept and a notice says where. Only generated
launchers are deleted. Two bugs found on the way: adopting rewrote the installer's file (B40), and two launchers with one
name shared a record (B41). `tests/test_decisions_unadopt.py` (16).

**Stage 3, the three minor items.** `tests/test_decisions_minor.py` (26).

- **Folder names (B42).** Checked at start, at each full scan, after a rebuild and after anything that clears another
  attention reason. A bad one is ATTENTION `bad_folder_name`: not offloaded, still restorable. A container registered
  before B37, whose Drive path itself holds the bad name, can be unregistered, renamed and registered again; it then gets a
  new Drive folder and uploads everything afresh. The old Drive folder is left as it is.
- **Form names (B43).** Colliding slugs and names starting with `-` are refused when the form is saved.
- **Stopping a restore (B44).** A revoke or a reload into dry-run stops it at the next batch boundary. The container stays
  PARTIAL and locked, finished files stay, the rest are EVICTED.
- **B45.** A restore re-downloads a present file that fails its re-hash. If it stopped first (network, cancel, crash), the
  file was marked EVICTED although it was still there, and the next restore kept it as your edit and would sync the rotten
  bytes over the good Drive copy. It now goes back to SYNCED and is repaired next time.

**Stage 4.** `hotswap scan-stats <path>` (D36): read-only, no daemon, thresholds in `[scan_stats]` (more than 2000 files
and a median under 1 MB) or on the command line. `tests/test_scan_stats.py` (9). `sync.transfers` already existed; DESIGN.md
now documents it, including that it is read at daemon start and a reload does not apply it.

## Transfer sweep on real Drive

`scripts/measure_transfers.py`, 200 files of 50 KB (10 MB), the same bytes each run, each run in its own prefix, through the
daemon's own remote and sync engine with every other setting at its default (`tpslimit` 4, `bwlimit` 5M, 8 checkers).

| transfers | upload and verify | files per second | of which the `rclone copy` call | files verified | error or throttling lines |
| --- | --- | --- | --- | --- | --- |
| 4 | 179.9 s | 1.11 | 143.6 s | 200 / 200 | 0 |
| 8 | 146.2 s | 1.37 | 111.1 s | 200 / 200 | 0 |
| 16 | 146.6 s | 1.36 | 110.3 s | 200 / 200 | 0 |

The same 200 files as one `tar.zst` (10,342,278 bytes), for comparison only:

| direction | steps | total |
| --- | --- | --- |
| up | pack 0.03 s, upload 8.01 s, listing check 1.88 s | 9.9 s |
| down | download 9.66 s, MD5 0.01 s, unpack 0.01 s, 200 file hashes 0.01 s (all matched) | 9.7 s |

About 51 MB moved in total. The folder `HotSwap-TEST-20261207-115428` was removed (607 files) and a listing of the remote
confirmed it is gone. Raw figures: `docs/experiments/2026-12-07-1154-transfer-sweep.json`.

**Recommendation: keep `transfers = 4`** (D37). 8 and 16 are 1.23 times faster, below the 1.5 times needed to change it,
and 16 adds nothing over 8. My inference is that `tpslimit` (4 API calls a second) is what limits them; it was not varied.

**Packed mode.** The archive went up about 15 times faster than the best mirror run. The comparison is not like for like:
the mirror time includes about 35 s of other daemon work (listings, manifest), random data does not compress, and
downloading the 200 files one by one was not measured. At 1.1 files a second, 2000 new files would take about half an hour
(extrapolated). Run `hotswap scan-stats` on your real folders before deciding whether packed mode is worth building. It was
not built.

## Bugs and decisions logged

| id | one line |
| --- | --- |
| B40 | adopting a launcher rewrote its bytes, permissions or symlink |
| B41 | launchers with the same name shared one record |
| B42 | bad folder names of registered containers were never re-checked |
| B43 | form entries could collide on one file, or be read as an option |
| B44 | a revoke or reload did not stop a running restore |
| B45 | a stopped restore could turn a corrupt file into "your edit" |
| D34 | go-live binds the safety settings |
| D35 | unregister un-adopts instead of deleting |
| D36 | `scan-stats`: where its thresholds live and what it does not do |
| D37 | `transfers` stays 4 |

## Still unproven or limited

- **A restore stops only between batches.** A batch is up to 1000 files or 2 GB, so at 5 MB a second a revoke can take
  about 7 minutes to bite (calculated). A revoke during the last batch lets the restore finish. Restores delete nothing.
- **B44 was tested** with the fake Drive and with the real rclone binary against a local folder, not against real Drive.
- **`history.max_gb` and `history.auto_purge` are not bound** to the go-live record (they were not in the list). Lowering
  `max_gb` while live can purge old versions; the newest version of a file is never purged.
- **The sweep is one sample per setting,** upload only, on one connection.
- **A flagged folder name blocks `hotswap go-live`,** like any other attention reason, until renamed or unregistered.
- **In dry-run, unregister leaves the adopted keys in the file** (hooks only act in live mode, D28).
- Carried over from review2: power loss, real Drive at scale (rate limits, listing delays), the two microsecond windows,
  rclone behaviour on other versions than 1.60.1, `setsid` hook children, hooks under systemd and a real desktop, the
  limits of the random tests, and waiting jobs lost on a daemon restart (D32).

## Where docs/DESIGN.md and the code still disagree

The unregister row of review2 is resolved (D35). The last row was not in that table.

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
| `bwlimit_idle` limits bandwidth when idle | parsed, unused | — |
| go-live checks that the invariants test passes | the command does not run it; it is part of the test suite | D33 |
