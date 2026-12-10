# Experiment hardening-final-daemon-kills

- **Date:** 2026-12-10   **Time:** 18:15:20 IST   **Duration:** 1208 s
- **Host:** harsh  Linux-7.0.0-44-generic-x86_64-with-glibc2.39  Python 3.12.3
- **Commit tested:** `9a900f9` (hardening: the real-area check ignores the owner's _unmanaged folder, baseline refreshed (D73); decisions D70 to D73, bugs B69, B70, B80, B81) + uncommitted changes
- **Revert commit hash (last state before this run):** `9a900f9`; its parent is `2f93724`
- **Mode:** all tests run on throwaway areas under `/tmp/hotswap-sandbox.*`; modes observe/dry-run/live on throwaway data only; fake Drive and local-folder rclone only

## Counts (exact)

| tests run | passed | failed | errors | skipped |
|---|---|---|---|---|
| 40 | 40 | 0 | 0 | 0 |

pytest exit code: 0

| test file | run | failed |
|---|---|---|
| test_integrity_daemon_kill | 40 | 0 |

## Failures

none

## Real area (/mnt/hotswap)

- baseline check before the run: unchanged (checked at 17:11, before the suite that ran ahead of this; the line itself was filled in
  from the check after the run)
- baseline check after the run: unchanged
- real home (launchers, ~/.local/bin, hotswap folders) before / after the run: DIFFERS / DIFFERS (from the baseline of 7 December; identical to the start of this run)
- the tests never reference the real mount; this check only runs stat/ls/findmnt/df

## Bugs

81 bug(s) logged so far in `docs/BUGS.md` (the entries for this run are listed there).
