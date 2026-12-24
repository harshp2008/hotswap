# Experiment review2-summary: second adversarial review

- **Date:** 2026-12-07, from 10:24 IST (Stage 0) to 11:20 IST (Stage 3)
- **Host:** harsh, Linux 7.0.0-44-generic x86_64, Python 3.12.3, rclone v1.60.1
- **Branch:** `review2` off `phase6b`, not pushed
- **Revert commit hash (last state before this review):** `0ec409c` (Phase 6b: report, experiment records and status)
- **Report:** `docs/reports/REPORT-review2.md`
- **Mode:** throwaway areas under `/tmp/hotswap-sandbox.*` (marker-checked cleaner), with the fake Drive and a local
  folder through the real rclone binary. Hook tests use a throwaway `XDG_DATA_HOME` and `XDG_RUNTIME_DIR`. One real-Drive
  probe ran in a throwaway folder (below). `/mnt/hotswap`, the real `HotSwap/` folder, `~/.local/share/applications` and
  `~/.local/bin` were never written. The area and home checks passed before and after every stage.

## Counts (exact)

| run | tests run | passed | failed | errors | skipped | record |
| --- | --- | --- | --- | --- | --- | --- |
| Stage 0, before (`0ec409c`) | 592 | 576 | 0 | 0 | 16 | `2026-12-07-1024-review2-stage0-baseline.md` |
| first final run (`fe2cf09`) | 685 | 668 | 1 | 0 | 16 | `2026-12-07-1100-review2-final.md` (the earlier odd-name test, changed by B37) |
| full suite + random crash/fault 150 seeds x 60 steps (`6595c9a`) | 979 | 961 | 1 | 0 | 17 | `docs/experiments/2026-12-07-1110-review2-random-ops-150x60.md` |
| Stage 2, after (`1a38075`) | 685 | 669 | 0 | 0 | 16 | `docs/experiments/2026-12-07-1105-review2-final2.md` |
| one-off: random verify-before-delete, seeds 4000 to 4299 (`HOTSWAP_RV2_BASE=4000 HOTSWAP_RV2_SEEDS=300`) | 300 | 300 | 0 | 0 | 0 | this file |

Fixed seeds in the suite: `test_random_verify_before_delete` uses seeds 3000 to 3039. The real-rclone name test uses
the first 20 of them. `test_random_ops` uses `HOTSWAP_RANDOM_SEED_BASE` (default) with 6 seeds, or 150 in the wide run.

Note on the wide run: 979 run, 961 passed, 1 failed, 17 skipped. The one failure is the odd-name test B37 changed, the same failure as in the first final run (the run collected the tests before that test was updated). `test_random_ops.py` was named on the command line next to `tests`, so pytest collected it twice: each of the 150 seeds ran twice (300 of 300 passed), and its replay test was skipped twice (hence 17 skips, not 16).

## Bugs found (all fixed with a regression test that fails without the fix)

| bug | severity | commit |
| --- | --- | --- |
| B32: an error inside a delete batch put unlinked files back to SYNCED, so their Drive copies were later moved to history | could lose a Drive copy | `b850ca4` |
| B33: entries the scan skips (bad name, unreadable, too deep, mount point) were locked away unsynced | could hide the only copy | `b850ca4` |
| B34: the hook time limit did not hold (setsid child, background child), and hook output was unbounded | could stall or OOM the daemon | `34e31ac` |
| B35: rclone silently skips U+201B names and NFC/NFD twins | could mislead, for ever | `c9ca143` |
| B36: an unreadable folder was taken for a user deletion | moved Drive copies of present files | `4cd2fff` |
| B37: the container's own name was not checked, and launcher values were not escaped | could mislead, broken launchers | `fec0cc7` |
| B38: concurrent runs of one hook shared one truncated private copy | ran bytes not hashed for that run | `c86ca12` |
| B39: a partial offload was reported as a cancelled job | misled the user | `6595c9a` |

Open questions, not fixed: Q1, the go-live record does not cover the safety settings. Q2, unregister deletes an adopted
launcher.

## Real-Drive name probe (B35)

- Folder: `gdrive:HotSwap-TEST-20261207-104011`, made for this probe only.
- Uploaded with `rclone copy` (1.60.1): six local files of 0 to 9 bytes, under 1 KB in total:
  - `both-é` in NFC and in NFD
  - `empty`
  - `full／slash` (U+FF0F)
  - `nfd-only-ü`
  - `quote‛x` (U+201B)
- Listed and downloaded back: four came back. The U+201B name and one of the NFC/NFD twins were skipped, with exit code 0.
- Removed with `rclone purge`. A listing of `gdrive:` confirmed the folder was gone. The same result was measured with a
  local folder as the remote.
