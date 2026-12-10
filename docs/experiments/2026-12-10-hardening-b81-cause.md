# Experiment hardening-b81-cause: why a real-daemon kill test fails now and then

- **Date:** 2026-12-10, 18:15 to 20:50 IST   **Commit tested:** `9a900f9` (final) beside `7d133b5` (revert commit of the run)
- **Why:** the final suite (`2026-12-10-1732-hardening-final.md`) had one failure, `offload-2`, where the baseline had none
- **Mode:** throwaway sandboxes only, real daemon, real `kill -9`, a local folder as the Drive

**The traceback of that failure is lost** (the suite removes its sandbox, and the run script kept only the last four lines).
What follows is the cause found by making the same test step fail again, not a reading of that one failure.

## Runs (exact)

| what | final `9a900f9` | base `7d133b5` |
|---|---|---|
| `offload-2` alone, idle machine | 0 of 40 failed | not run |
| kills at 18 to 45 % of the offload, idle | 0 of 100 | 0 of 100 |
| kills aimed at the manifest replace (24 on the scratch object, 24 on the journal row), idle | 0 of 48 | 0 of 48 |
| as the row above, first tick 3 s slower, `verify` after the test's wait | 0 of 4 | 0 of 4 |
| as the row above, `verify` at once, before the first sync | 4 of 4 | 4 of 4 |
| **the test's own steps, 20 at a time (loaded machine)** | **10 of 80** | **12 of 80** |

Not counted: 80 kills with slowed rclone, because 78 of them missed the manifest replace and so proved nothing; and one sweep
that was stopped because it ran the wrong helper.

## Cause

All 22 failures of the last row are alike: `verify` says `{OK: 27, EXTRA: 1}`; the container already had `retry_count` 1
and a `next_retry_at` in the future **before the kill** (set 13 to 28 s before the restart; every case in `2026-12-10-hardening-b81-load.txt`); `verify` was right again 1.5
to 10.4 s after that time passed; no file differed.

Full suite again on the same code (`2026-12-10-2106-hardening-final-rerun.md`): 1791 run, 1773 passed, 0 failed.

1. A sync fails once, and the container gets a back-off (1 minute at first, up to 30). It is stored in the database.
2. The daemon is killed while it replaces the manifest, which leaves `.hotswap-manifest.json.hotswap-tmp` on Drive.
3. The new daemon obeys the stored back-off, so it does not write the manifest again until it ends.
4. `verify` lists the scratch object as `EXTRA` until then.

This corrects the first record of B81, which said "until the next sync, seconds". It is **until the back-off ends**.

## Seen on the way, not changed

- The test's wait loop calls `hotswap status NAME`, but `status` takes no name (exit 2). So it never sees `LOCAL` and always runs
  its full 30 rounds, about 25 s. That is long enough for a normal sync and too short for a 1-minute back-off.
- Which error started the back-off is not known: the restore clears `last_error`. **Suspected, not tested:** `cmd_sync` runs on
  the connection's thread, and nothing keeps it from overlapping the worker's sync of the same container; the test does
  both at once right after `register`.
