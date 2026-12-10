# Experiment hardening-stage0-daemon-kills

- **Date:** 2026-12-10   **Time:** 16:16:53 IST   **Duration:** 1879 s
- **Host:** harsh  Linux-7.0.0-44-generic-x86_64-with-glibc2.39  Python 3.12.3
- **Commit tested:** `7d133b5` (b78-b75: Stage 4 counts and Stage 5 report (suite 1676, campaign 2000 x 60 with 0 failures, 40 daemon kills)) + uncommitted changes
- **Revert commit hash (last state before this run):** `7d133b5`; its parent is `7240e2c`
- **Mode:** all tests run on throwaway areas under `/tmp/hotswap-sandbox.*`; modes observe/dry-run/live on throwaway data only; fake Drive and local-folder rclone only

## Counts (exact)

| tests run | passed | failed | errors | skipped |
|---|---|---|---|---|
| 40 | 39 | 1 | 0 | 0 |

pytest exit code: 1

| test file | run | failed |
|---|---|---|
| test_integrity_daemon_kill | 40 | 1 |

## Failures

- `tests.test_integrity_daemon_kill::test_sigkill_the_real_daemon_at_a_seeded_moment[offload-108]`

## Real area (/mnt/hotswap)

- not checked by this run: the recorder was called without the check results, and its default text "unchanged" would
  have been a claim with nothing behind it. See the Stage 0 suite record and the hardening summary for real results.

## Cause of the one failure (B81, in `main` already)

`offload-108` failed at `test_integrity_daemon_kill.py:142` (`verify` must exit 0). This run kept no evidence, so the
same case was run 6 more times on the same code with the sandbox kept: 1 of the 6 failed at the same line.
What was there: the daemon was killed after the manifest's scratch copy was written and before anything moved
(`remote_ops` row 3 CANCELLED, live manifest in place, `generation` 30, `manifest_gen` 28). The test asked `verify` before the
next sync had rewritten the manifest, and `verify` counted `.hotswap-manifest.json.hotswap-tmp` as EXTRA: counts
`{EXTRA: 1, OK: 27}`. A daemon started again on that very state: `verify` at 4 s, 8 s, ... 24 s each `{OK: 27}`, the scratch
copy gone. No file was wrong. A game was running on the machine during the run (duration 1879 s, against 1143 s before).

## Bugs

80 bug(s) logged so far in `docs/BUGS.md` (the entries for this run are listed there).

## Correction (20:50 the same day)

"Before the next sync" above is wrong. `verify` was job 6 of that daemon, about 25 s after its start. In every case reproduced
later, the syncs were held off by a back-off stored before the kill: `2026-12-10-hardening-b81-cause.md`.
