# Experiment phase7-prep (summary)

- **Date:** 2026-12-07, about 12:20 to 12:50 IST
- **Branch:** `phase7-prep` off `main`; not pushed
- **Starting point / revert commit hash:** `57cf12c`
- **Code under test at the end:** `d44b3a3`
- **Host:** Linux 7.0.0-44-generic, Python 3.12.3, rclone 1.60.1-DEV
- **Mode:** throwaway areas under `/tmp/hotswap-sandbox.*`; no real Drive

## Counts (exact)

| run | tests | passed | failed | errors | skipped | record |
|---|---|---|---|---|---|---|
| before | 764 | 748 | 0 | 0 | 16 | `2026-12-07-1223-phase7-prep-stage0.md` |
| final | 775 | 759 | 0 | 0 | 16 | `2026-12-07-1242-phase7-prep-final.md` |

## Bugs and decisions

B46 fixed, B47 open; D38, D39.

## Checks

`/mnt/hotswap` and the real home matched their baselines at every check. Report: `docs/reports/REPORT-phase7-prep.md`.
