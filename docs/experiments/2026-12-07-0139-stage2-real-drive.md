# Stage 2 (phase 6): the model against the real Google Drive

- Date: 2026-12-07, run between about 00:46 and 01:39 IST. Starting commit of this stage: `13f5d56` (phase 5, stage 1).
- Machine: the owner's laptop, `rclone` remote `gdrive:` (the owner's own Drive, not a shared drive), one rclone process per call.
- Target: ONE throwaway folder, `gdrive:HotSwap-TEST-20261207-004613`. The real `HotSwap/` folder and `/mnt/hotswap` were
  never named by any command (the test module and `scripts/real_drive_cleanup.py` both refuse any name that is not
  `<remote>:HotSwap-TEST-YYYYMMDD-HHMMSS`). `scripts/check_real_area_untouched.sh verify` printed
  "REAL AREA UNTOUCHED" before and after every run.
- Size: 25 056 622 bytes uploaded in the last full run (cap 50 MB, asserted by `test_zz_the_budget_was_respected`);
  104 files were in the folder when it was removed.
- Cleanup: `python3 scripts/real_drive_cleanup.py gdrive:HotSwap-TEST-20261207-004613` -> `purge rc 0`,
  "listing of gdrive: after removal (38 folders): folder NOT present", "listing of the folder itself: rc 3 -> directory
  not found". Drive keeps a purged folder in its **trash**; the daemon never empties the trash (D25), so the owner may
  want to empty it by hand.

## How the runs went (honestly)

| run | result | why |
|---|---|---|
| 1 (stopped by `-x`) | 4 passed, then 1 failed | `test_verified_delete_refuses_...`: my test used `os.path.exists` inside a container the daemon had locked (`chmod 0`), which is always False. The code was right (`x.bin` SYNCED and kept, `y.bin` EVICTED, `attention = drive_changed`, the Drive object carried the tampered MD5). Test fixed: it unlocks for the look and re-locks. |
| 2 (same test alone) | failed at the start | my new `tests/conftest.py` redirects `HOME` and `XDG_*` to the sandbox, so rclone could not find its config. The real-Drive module now sets `RCLONE_CONFIG` to the real file by path (read only by rclone, never printed or copied). |
| 3 (whole module) | 10 passed, 2 failed | (a) `test_server_side_move_...` saw 3 history versions instead of 1: leftovers of run 1 in the fixed sub-folder `t2`; (b) `test_duplicate_names_...` expected an exception but the service returns a refused job as a result (`state: failed`, `error.code: duplicate_names`), which is the correct behaviour. Both were test mistakes, not code bugs. Every sub-folder now carries a per-run id. |
| 4 (those two) | 2 passed | |
| 5 (interrupted upload alone) | passed | run 3's observation of that test was contaminated by run 1's `t4/big.bin`; the clean result is below. |

The module therefore passed as 12 tests in total over runs 3, 4 and 5 (a single run with every test was not repeated after
the per-run ids were added, to avoid hitting the owner's Drive quota again; the code under test did not change between them).

## Model against real Drive

| Behaviour | Model said | Real Drive said | Action |
|---|---|---|---|
| `copyto`, `check`, `md5sum`, `lsjson --hash`, download agree on bytes and MD5 | yes | yes | none |
| Server-side move into `.history/<datetime>-<seq>/` keeps the bytes and uploads nothing | yes | yes (`moveto` 8.6 to 17.2 s each, no bytes sent) | none |
| Edit after sync: old version lands in history, live object is the new one | yes | yes | none |
| Offload verifies the live Drive MD5, then deletes; restore downloads, verifies, unlocks | yes | yes (4 files, byte-identical tree) | none |
| Offload refuses to delete a file whose Drive copy changed out of band | yes | yes, `drive_changed` and a notice, other file still offloaded | none |
| Interrupted upload (killed after 4 s at 2 MB/s) | nothing under the final name | **nothing under the final name**; retry of 10 MiB took 5.4 s and left no stray objects | none |
| Offline | `Offline` | unknown remote name: `RemoteError` "didn't find section in config file" (instant, not Offline: a typo is not an outage); dead proxy: `Offline`, but only after 15 s (`reachable`) or **82 s** (`stat`) | recorded; the 82 s is a performance finding, see below |
| Google-native documents | size 0 and no MD5 can never equal a real MD5 | a CSV imported by Drive became `doc.xlsx`, size reported as -1 -> 0, `md5` None; the container still offloads and restores | none (adapter already maps -1 to 0) |
| Duplicate names | `stat` raises `DuplicateName` | **`lsjson --stat` returned one of them silently** | **B25**: `stat` now lists the parent and raises `DuplicateName`; regression test `tests/test_rclone_stat.py` |
| Duplicate name inside a container's Drive folder | offload refused | offload job `failed` with `duplicate_names` after 14.8 s, nothing deleted locally, `attention = duplicate_names` | none |
| Trailing and leading spaces, `..`, case variants, `:` `\` `?`, non-ASCII | round trip | round trip; `UPPER.TXT`, `upper.txt`, `Upper.txt` are three distinct objects | none |
| Control characters in names (newline, tab, 0x7f) | round trip | **rewritten by rclone/Drive**, so the upload can never be verified against the local name | **B24**: such names are flagged as unsupported at scan time |
| Rate limits | retried with back-off | **not provoked** (would hammer the owner's quota); the real error texts `rateLimitExceeded` and `userRateLimitExceeded` are classified as `RateLimited` by a unit test | still only modelled |

## Timings (seconds, each call is one rclone process)

| Step | n | min | avg | max |
|---|---|---|---|---|
| `stat` (list the parent) | 126 | 1.6 | 3.4 | 82.0 (dead proxy) |
| 12 sequential `stat` calls | 12 | 1.59 | 1.75 | 2.05 |
| `upload` of a small file | 46 | 1.6 | 5.4 | 11.5 |
| 10 MiB upload (retry) | 1 | | 5.4 | |
| `download` of a small file | 9 | 4.0 | 6.4 | 10.5 |
| server-side `moveto` | 19 | 8.6 | 12.7 | 17.2 |
| manifest write (`rcat`) | 8 | 4.5 | 5.1 | 5.3 |
| `put_file` overwrite of 1 MiB (history move + upload) | 2 | 23.5 | 26.1 | 28.7 |
| sync of 4 files + manifest | 1 | | 101.3 | |
| offload of that container (verify against live MD5, delete) | 1 | | 42.1 | |
| restore of 4 files | 1 | | 83.8 | |
| resync after one edit (history move + upload + manifest) | 1 | | 75.1 | |

**Finding (performance, not a bug):** because every operation is its own rclone process, a small file costs about 8 s to
upload and about 6 s to download, and a four-file container needs about 100 s to sync. Correctness does not depend on
this, but a game of tens of thousands of files would not be practical with one process per file. Batching (`rclone copy
--files-from`, one `lsjson -R` per container) is the obvious next step. The 82 s `stat` through a dead proxy suggests
adding `--contimeout` and `--timeout` to the rclone defaults, so an outage is noticed quickly.

## Files

`tests/test_real_drive.py` (gated: skipped unless `HOTSWAP_REAL_DRIVE_BASE` names a `HotSwap-TEST-<timestamp>` folder),
`tests/test_rclone_stat.py` (always runs, stub `rclone` script), `scripts/real_drive_cleanup.py`.
Raw timing lines were written to JSON-lines files in the session scratchpad (not kept in the repo).
