# Experiment fix-b96-docs: B96, the open decisions, the runbook rehearsed again, the docs brought up to date

- **Date:** 2026-12-24, start 17:44 IST, end (running)
- **Work queue item:** `hotswap-b96-docs`, attempt 1, unattended
- **Branch:** `fix-b96-docs` off `origin/main` (`aafbefd`), worktree `../hotswap-wq-b96`. Draft PR to `main`, not merged
  (`main` is the owner's `pipx --editable` install).
- **Revert point for the whole run:** `aafbefd` (nothing of this run is on `main`)
- **Mode:** throwaway sandboxes `/tmp/hotswap-sandbox.*`, fake Drive or a local folder, real filesystem, real processes and kill -9.
  `/mnt/hotswap`, `~/.config/hotswap`, the real `state.db` and the tmux session `hotswapd` were not touched.

## Machine

| | |
|---|---|
| hostname | `harsh` (main laptop), HP Laptop 15-fd1xxx |
| CPU | Intel Core Ultra 7 155H, 16 cores, 22 threads |
| RAM | 22 GiB |
| OS | Ubuntu 24.04.5 LTS, GNOME Shell 46.0, kernel 7.0.0-56-generic |
| tools | Python 3.12.3, pytest 7.4.4, rclone v1.60.1-DEV, git 2.43.0 |
| load at the start | `uptime` load 15.87 / 11.21 / 7.11, 20 `claude` processes; another project's pytest suite (8 workers) running |

## Done / To do / Bugs (kept up to date during the run)

- Done: worktree and branch; B96 tests first (20 of 24 fail on `main`); B96 fix (D85); related files 326 / 326 pass.
- To do: mutations, probe, campaign, kills, two full suites; decisions D86 to D88 and the old open ones; runbook rehearsal;
  docs reorganisation; STATUS, BUGS, README; PR; report.
- Bugs: B96 fixed on this branch. Open: B81, B95, B97 (B97 kept as built, D86).

## Stage 1: tests first

`tests/test_fix_b96.py`, 24 tests, on the unchanged code: 20 failed, 4 passed (the four check what must stay right: a program
that uses another file of the container or has its working folder there does not stop a restore; no local file, nothing to
protect). Evidence: `2026-12-24-fix-b96-docs-before.txt`.

## Stage 2: the fix (B96, D85)

`history-restore --replace-local` looks in `/proc` for a program that holds the file itself (open, mapped, or run from it; also
through another mount namespace, by inode, D47) three times: when it is typed (also in dry-run), when its turn comes (before anything
on Drive moves), and inside `safepath.place` right before the last look at the file and the rename. The first two refuse with
`in_use`, name the program, and change nothing. The third keeps the local file exactly as B91 keeps a save (the older version is
live on Drive, the one before it in the history, the file is marked DIRTY and the next sync uploads it once the program has closed it).

Related files after the fix (`test_fix_b96`, `test_fix_b91_b94`, `test_history`, `test_history_restore_overlap`,
`test_b76_history_restore_order`, `test_integrity_inuse`, `test_lock_writers`, `test_remote_history`): 326 run, 326 passed, 243 s.

## Choices and their undo

| choice | why | undo |
|---|---|---|
| No Stage 0 suite on `main`: the baseline is the last run's final suites (2234 / 2216 / 0 / 0 / 18 on `6dd795f`) | since `6dd795f` only README, docs, LICENSE and `pyproject.toml` (licence field) changed; the machine was loaded by another run | run `scripts/run_suite.sh stage0-main` on `aafbefd` |
| Only the file itself counts for B96, not a working folder or another file of the container | the lost save comes from a program that holds that file; refusing for any use of the folder would block restores while a launcher or a shell sits in the folder | widen `Service._holders` to every handle of `ctx.handles_fn(c["path"])` |
| The third look (inside `place`) keeps the file instead of refusing before Drive moved | at that point Drive already holds the older version; the B91 path (keep, mark DIRTY, upload later) loses nothing and is tested | none needed; revert the branch's code commit to drop B96 as a whole |
