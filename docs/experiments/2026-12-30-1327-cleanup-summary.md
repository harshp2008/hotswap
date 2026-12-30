# Cleanup run (work-queue item cleanup-hotswap): run record, IN PROGRESS

- Date: 2026-12-30. Start 13:27 IST. End: not yet (paused at the usage limit).
- Branch `cleanup/2026-12`, worktree `../hotswap-wq-cleanup`. Base `005d9e0` (`origin/fix-b96-docs`).
- Rule: no behaviour changes. Anything that would change behaviour goes under NEEDS_DECISION.

## Base and open branches

- PR #2 (`fix-b96-docs`, draft) changes files this cleanup touches, so this branch is based on it, not on `main`.
- PR #1 (`docs/ux-audit-2026-12-24`, draft) edits `docs/README.md` and `docs/STATUS.md`: make only edits there that merge cleanly with it.
- `steam-onboard` (no PR; the main checkout is on it, so the live install runs it; 2 of its commits are local only)
  changes `hotswap/cli.py`, adds `hotswap/steam.py`, edits README and STATUS. `service.py` and `hooks.py` are untouched by it.
  Check every removal against it and test-merge at the end.

## Done

- Worktree and branch made. The main checkout and the running `hotswapd` were not touched.
- Baseline suite started as `scripts/run_suite.sh cleanup-baseline` (writes its record into this folder).
  `HOTSWAP_BASELINE_FILE` pointed at a scratch file: the committed `real-area-baseline.txt` is older than the live area
  setup, so `verify` against it reports a difference.
- Baseline (commit `8358e10`, same code as the base), 1502 s: 2260 results, 2241 passed, 0 failed, 18 skipped, 1 error
  (`2026-12-30-1353-cleanup-baseline.md`). The error is the `real_home_untouched` session fixture: the live `hotswapd`
  wrote its own `state.db` and `plans/` during the run (a restore the owner asked for). Tests run with a sandbox `HOME`.
  Later runs check `applications/`, `~/.local/bin` and `.config/hotswap` separately, which the daemon does not write.
- Dead-code candidates found with ruff, vulture, gortex and `git grep` (lint tools in a throwaway venv).

## To do

2. Remove dead code (candidates below), suite after each batch.
3. Organisation: `hotswap/service.py` (1927 lines) and `hotswap/hooks.py` (1126) are the files to split.
4. Commenting audit.
5. Org-audit fixes for hotswap in `~/Documents/project-org-audit-fixes.md`: all 5 already marked done in PR #2; re-check.
6. `docs/ARCHITECTURE.md`, README and docs index.
7. Final suite and lint, counts against the baseline; draft PR "Cleanup: dead code, layout, comments (Dec 2026)";
   tracker entry, report file, `.done` marker.

## Dead-code candidates (nothing removed yet)

Unused by `git grep` over `hotswap`, `scripts`, `packaging`, `tests` (also check `steam-onboard` before removing):

- `api.socket_mode`, `history.History.history_usage`, `oplog.OpLog.set_txn`, `util.stat_sig`, `faults.reset`
- `util.SpaceFn`, `hooks.REASONS`, `journal.LOCAL_PRESENT`, `oplog.KINDS`, `verify.LOCAL_STATES`
- `errors.Cancelled` (imported twice, never raised)
- unused parameter `mode_check` of `scan.scan_container`
- unused imports: `catalog` (`nesting_errors`), `context` (`gb`), `history` (`os`), `offload` (`Cancelled`, `RemoteError`),
  `rebuild` (`stat`), `restore` (`is_locked`, `lock_dir`), `service` (`resolve_paths`, `Cancelled`, `DiskFull`,
  `KEEP_MARKER`, `preflight`, `atomic_write`); unused locals `rebuild.py:101`, `restore.py:355`
- tests: about 25 unused imports and 29 unused locals (the F811 hits are pytest fixtures: keep)

Keep: the `sync` result fields (returned through `to_dict`), `service.cmd_*` (dispatched by name), config validators.
Check before touching: `scan.Entry.nlink` (written, never read by name; positional constructor calls).

## NEEDS_DECISION

- `steam-onboard` commits `docs/experiments/real-area-baseline.txt.now`, a leftover of the area check.

## Revert

No code changes yet. Each later commit is listed here with its `git revert` line.

## Machine

- hostname harsh (HP Laptop 15-fd1xxx)
- CPU Intel(R) Core(TM) Ultra 7 155H, 22 threads; RAM 22Gi
- Ubuntu 24.04.5 LTS, GNOME Shell 46.0, kernel 7.0.0-56-generic
- Python 3.12.3; load while writing: 7.88 7.01 7.19
