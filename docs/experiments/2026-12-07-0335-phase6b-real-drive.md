# Experiment phase6b-real-drive

- **Date:** 2026-12-07 (record written after the run)
- **Commit tested:** `6a7be0f` (later commit `6ba69bf` changes only the go-live unit-file check and an install comment)
- **Starting point of phase 6b (revert hash):** `105e580`
- **Setup:** throwaway `gdrive:HotSwap-TEST-20261207-021838`, per-run sub-folders; rclone v1.60.1-DEV with its own client ID;
  daemon defaults: transfers 4, checkers 8, tpslimit 4, bwlimit 5M

## Counts (exact)

| run | tests | passed | failed | skipped | time | uploaded |
|---|---|---|---|---|---|---|
| batch subset (1 transfer, see below) | 4 | 4 | 0 | 0 | | 4,246,686 bytes |
| full module | 15 | 15 | 0 | 0 | 1856 s | 29,215,086 bytes |

A 20-file probe (three settings, about 0.3 MB) was also uploaded. Total about 34 MB (limit 100 MB).

## 200 small files (about 1 MB in all)

| step | 1 transfer | 4 transfers (default) | old per-file path, extrapolated from 10 files |
|---|---|---|---|
| sync (upload + verify + manifest) | 513 s | 175 s | upload + verify about 2150 s |
| of which the batch upload | 478 s | 139 s | |
| offload (verify all, then delete) | 52 s | 67 s | not measured |
| restore (download + verify) | 292 s | 123 s | download about 1340 s |

Old path measured in the same run: 10 uploads 107.6 s, 10 downloads 67.2 s.

Interruption (4 transfers): upload killed at 30 s left 34 of 200 complete, each with a matching MD5; resume 147 s.
Download killed at 25 s had placed 64 of 200, the container stayed locked; resume 92 s.

## Compared with phase 6 (4 files)

sync + manifest 101.3 s to 49.1 s; restore 83.8 s to 58.0 s.

## Dead proxy

`reachable()`: 0.04 s (closed port), 8.0 s (unroutable). Phase 6: 15 s, and 82 s for `stat`.

## Probe: 20 files, 4 transfers

tpslimit 4: 19.4 s; tpslimit 10: 16.5 s; tpslimit 4 with `--no-traverse`: 27.3 s. No throttle or retry lines. Defaults kept.

## Bugs

No product failure in these runs. One harness fault: the tests had set `transfers=1`, so the first batch timings were
three times too slow (fixed in `6a7be0f`).

## Cleanup

`scripts/real_drive_cleanup.py`: 950 files inside, purged (to the Drive trash), folder absent from the top-level listing and
"directory not found" on its own listing. The empty `HotSwap-TEST/` from phase 0 remains. Real area and home unchanged.
