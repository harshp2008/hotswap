# Experiment decisions-tuning (summary)

- **Date:** 2026-12-07, about 11:30 to 12:20 IST
- **Branch:** `decisions-tuning` off `review2`; not pushed
- **Starting point / revert commit hash:** `f5e84fc`
- **Code under test at the end:** `ab722ba`
- **Host:** Linux 7.0.0-44-generic, Python 3.12.3, rclone 1.60.1-DEV
- **Mode:** throwaway areas under `/tmp/hotswap-sandbox.*`; one throwaway real-Drive folder for the sweep

## Counts (exact)

| run | tests | passed | failed | errors | skipped | record |
|---|---|---|---|---|---|---|
| before | 685 | 669 | 0 | 0 | 16 | `2026-12-07-1133-decisions-tuning-baseline.md` |
| first final | 764 | 747 | 1 | 0 | 16 | `2026-12-07-1209-decisions-tuning-final.md` |
| final | 764 | 748 | 0 | 0 | 16 | `2026-12-07-1213-decisions-tuning-final2.md` |

## Real-Drive sweep

200 files of 50 KB, upload and verify: 179.9 s (4 transfers), 146.2 s (8), 146.6 s (16); one `tar.zst`: 9.9 s up and
9.7 s down. No error or throttling lines. Folder `HotSwap-TEST-20261207-115428` removed and confirmed gone by listing.
Raw figures: `2026-12-07-1154-transfer-sweep.json`.

## Bugs and decisions

B40 to B45 (45 in total in `docs/BUGS.md`); D34 to D37 (`docs/DECISIONS.md`).

## Checks

`/mnt/hotswap` and the real home were identical to their baselines at every check. Report: `docs/reports/REPORT-decisions-tuning.md`.
