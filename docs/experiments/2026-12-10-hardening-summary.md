# Experiment hardening-bundle: B69, B70, B80 for a locked container, runbook, real-area check

- **Date:** 2026-12-10 (IST)   **Time:** Stage 0 suite recorded at 15:19; final suite 17:11 to 17:32; campaign 17:32 to
  17:55; daemon kills 17:55 to 18:15; B81 investigation 18:15 to 20:50; suite again to 21:06   **Host:** harsh, Linux 7.0.0-44-generic, Python 3.12.3,
  20 campaign jobs
- **Branch:** `hardening-bundle` off `main`; code commits `bd06ade`, `1012fe4`, `a51d974`; tested at `9a900f9`; not pushed
- **Revert commit hash (state before this run):** `7d133b5`
- **Mode:** throwaway sandboxes `/tmp/hotswap-sandbox.*`, fake Drive or a local folder, real filesystem, real kill -9
- **Campaign command:** `python3 -m tests.harness.campaign --seeds 2000 --base 0 --steps 60 --jobs 20 --out <file>`
- **Extra daemon kills:** `HOTSWAP_DAEMON_KILL_SEEDS=20 HOTSWAP_DAEMON_KILL_BASE=100 python3 -m pytest tests/test_integrity_daemon_kill.py`

## Counts (exact)

| | before (`7d133b5`) | after (`9a900f9`) |
|---|---|---|
| full suite: run / passed / failed / errors / skipped | 1676 / 1657 / 0 / 0 / 19 (18 skipped, 1 expected failure: B70) | first 1791 / 1772 / **1** / 0 / 18 (`offload-2`); again **1791 / 1773 / 0 / 0 / 18** |
| random campaign, 2000 seeds x 60 ops | 0 failed, 1589 s | **0 failed**, 1342 s |
| real daemon kill -9, in the suite | 6 / 6 | 5 / 6, again 6 / 6 |
| real daemon kill -9, extra (seeds 100 to 119 x 2) | 39 / 40 (offload-108) | 40 / 40 |

The one failure: `2026-12-10-hardening-b81-cause.md`. Its own traceback is lost; the same steps under load fail 10 of 80
times on `9a900f9` and 12 of 80 on `7d133b5`.

I9 judged in the final campaign: 43,747 purges, 11,501 grace removals, 8,941 objects of whole-container deletes; the new
operation `leftover` ran 2,152 times.

## Bugs and decisions

B69, B70 and B80 for a PARTIAL container fixed; B81 found, open. Decisions D70 to D73.

## Real area and home

Real area: `REAL AREA UNTOUCHED` at 17:11, 18:15 and 21:06 (rule of D73). Home: identical at the start and at 21:06.
