# Cleanup run (work-queue item cleanup-hotswap): run record

- Date: 2026-12-30. Start 13:27 IST. End: 15:00 IST (final suite finished 14:59).
- Repo `harshp2008/hotswap`, branch `cleanup/2026-12`, worktree `../hotswap-wq-cleanup`.
- Base `005d9e0` (`origin/fix-b96-docs`). Head of the code: `3eeea1c`; docs and records follow it.
- Rule: no behaviour changes. Anything that would change behaviour is under NEEDS_DECISION.

## Machine

- hostname `harsh` (HP Laptop 15-fd1xxx), Intel Core Ultra 7 155H, 16 cores, 22 threads, 22 GiB RAM
- Ubuntu 24.04.5 LTS, GNOME Shell 46.0, kernel 7.0.0-56-generic
- Python 3.12.3, pytest 7.4.4, rclone v1.60.1-DEV; ruff, vulture, mypy in a throwaway venv
- Load during the run: 1-minute average 5 to 9 (a game and other queue runs were busy). No timings are measured here.

## Base and open branches

- PR #2 (`fix-b96-docs`, draft) changes files this cleanup touches, so this branch is based on it, not on `main`.
  **Merge PR #2 first.**
- PR #1 (`docs/ux-audit-2026-12-24`, draft): test-merge with this branch is clean.
- `steam-onboard` (no PR; the main checkout is on it, so the live install runs it; 2 of its commits are local only):
  test-merge conflicts only in `README.md` and `docs/STATUS.md`, the same two that already conflict between it and PR #2.
  `hotswap/cli.py` and `tests/test_pins_cli.py` merge by themselves. It uses nothing this run removed.

## Done

1. Dead code: proved unused with gortex (`analyze dead_code`, usages) where it answered, and with `git grep` over the
   package, tests, scripts, packaging and `steam-onboard`, plus ruff and vulture. Removed `api.socket_mode`,
   `DriveStore.history_usage`, `OpLog.set_txn`, `util.stat_sig`, `util.SpaceFn`, `faults.reset`, `errors.Cancelled`
   (never raised), `hooks.REASONS`, `journal.LOCAL_PRESENT`, `verify.LOCAL_STATES`, `oplog.KINDS` (now a comment), the
   unused parameter `mode_check` of `scan_container`, unused imports and locals (package and tests), and four unused test
   helpers. No file, script, asset or run-time dependency was unused (there are no run-time dependencies).
2. Organisation: `service.py` (1927 lines) into `service.py` + five mixin modules + `service_common.py`; `hooks.py` (1126)
   into `hooks.py`, `hook_form.py`, `hook_desktop.py`, `hook_artifacts.py`. Every moved definition compared equal by
   syntax tree (116 and 80 definitions). Largest package file now 662 lines.
3. Comments: 304 purpose comments in the package and 91 in the test harness, scripts and one test module; apart from
   docstrings the syntax trees are unchanged. Stale text fixed in `api.py`, `service.py`, `hooks.py`, `pyproject.toml`.
   No commented-out code (ruff ERA) and no TODO/FIXME was found.
4. Org-audit list for hotswap (`project-org-audit-fixes.md`): all 5 lines were already marked done by PR #2; re-checked on
   this base (reports folder, experiments index and machine block, STATUS header, clone step, baseline files ignored).
   Nothing to add there.
5. Docs: new `docs/ARCHITECTURE.md`; README, docs index, experiments index, STATUS and BUGS updated.

## Tests

| run | commit | results | passed | failed | errors | skipped | record |
| --- | --- | --- | --- | --- | --- | --- | --- |
| baseline | `8358e10` (same code as base) | 2260 | 2241 | 0 | 1 | 18 | `2026-12-30-1353-cleanup-baseline.md` |
| after dead code | `6c899c0` | 2260 | 2241 | 0 | 1 | 18 | `2026-12-30-1427-cleanup-deadcode.md` |
| final (splits and comments) | `835bd81` | 2260 | 2241 | 0 | 1 | 18 | `2026-12-30-1459-cleanup-final.md` |

The 1 error is B99: the `real_home_untouched` session check saw the live `hotswapd` write its own `state.db` and `plans/`
(a restore the owner had asked for; the plan file says `"who": "user"`). Tests run with a sandbox `HOME`. During the second
run `agy` updated itself in `~/.local/bin` and another project wrote a desktop entry; the same check reported those too.

Mutation cases after the split: a sample of one per new `service_*` module, 5 of 5 caught by real test failures.

Test changes made by this run, all required by the moves: one patch of `service.scan_container` now patches the three
modules that call it (`test_sync_overlap.py`); four test imports point at the new hook modules; 37 `file` values in
`mutations_*.json` point at the module that now holds their line. No assertion was changed.

## Final checks

Final suite against the baseline: the same 2241 passed, 18 skipped, 0 failed, and the same 1 error (B99). The only other
change the run's before/after listing saw was the modification time of the `~/.local/bin` folder; no entry in it differed.
Lint and typecheck were measured on the code head `3eeea1c`; later commits are documents only.

| check | base | head |
| --- | --- | --- |
| ruff `--select F` | 95 | 25 (23 are pytest fixtures imported by name, 2 f-strings in `record_experiment.py`) |
| ruff default rules | 624 | 560 (line style; the project configures no linter or formatter) |
| lines over 120 columns (ruff E501) | 879 | 875 |
| mypy `hotswap/` (not configured by the project) | 94 | 423: 352 are a mixin using another part of `Service` / `HookManager`, which mypy cannot see; the other errors went from 94 to 71 |

## Choices, and how to undo each

| # | choice | why | undo |
| --- | --- | --- | --- |
| C1 | base on `fix-b96-docs` | PR #2 is open and changes the same files | `git rebase --onto origin/main 005d9e0 cleanup/2026-12` (expect conflicts in docs) |
| C2 | flat modules with mixin classes, not sub-packages | no packaging change, `hotswap.service` and `hotswap.hooks` keep their names for the live editable install | revert `abdacf1`, then `d5e974a` / `a069355` |
| C3 | `scan.py`, `offload.py`, `restore.py`, `recovery.py` and the large test files stay whole | each is about one job; splitting `scan.py` would weaken a test that patches it | nothing to undo |
| C4 | test functions get no docstrings; test modules and harness do | their names say what they check | nothing to undo |
| C5 | the lists in `KINDS` and `REASONS` kept as comments / docstring text | they document the allowed values | revert `20a3f34`, `996c08e` |
| C6 | `SYNC_WAIT_S`, `CLIENT_LOOK_S` stay in `service.py` | `_turn` reads them there and tests patch them there | move to `service_common.py` |

## Revert

Whole run: do not merge the PR, or `git revert --no-edit 005d9e0..cleanup/2026-12`. Single changes, newest first (a split
can only be reverted after the comment commits that touch its files):

| commit | what | revert |
| --- | --- | --- |
| `3047b97` | docs for the new layout | `git revert 3047b97` |
| `3eeea1c` | comments in harness and scripts | `git revert 3eeea1c` |
| `abdacf1` | comments in the package, stale headers | `git revert abdacf1` |
| `d5e974a` | split `hooks.py` | `git revert d5e974a` |
| `a069355` | split `service.py` | `git revert a069355` |
| `6c899c0` | unused code in tests | `git revert 6c899c0` |
| `63e75ab` | unused locals, imports, `mode_check` | `git revert 63e75ab` |
| `bdb86af` | `Cancelled` and unused imports | `git revert bdb86af` |
| `996c08e` | three unused constants | `git revert 996c08e` |
| `566dbb1` | `faults.reset` | `git revert 566dbb1` |
| `224e3f0` | `stat_sig`, `SpaceFn` | `git revert 224e3f0` |
| `20a3f34` | `set_txn`, `KINDS` | `git revert 20a3f34` |
| `ace1734` | `history_usage` | `git revert ace1734` |
| `5a2906b` | `socket_mode` | `git revert 5a2906b` |

## Bugs found (not fixed: fixing them changes behaviour or test meaning)

- B98: 7 of 62 mutation cases no longer match the code (already so on `aafbefd`).
- B99: the suite's real-home check reports the running daemon's writes as 1 error.

## NEEDS_DECISION

1. B98: rewrite the 7 mutation cases.
2. B99: should the real-home check leave out the daemon's own data and state folders while `hotswapd` is active?
3. Config sections `gui`, `catalog_git`, `snapshots` are only parsed. Removing them would make a config file that has them
   fail validation, so they stay.
4. `scan.Entry.nlink` is written and never read by name; removing it changes the record the walk returns, so it stays.
5. `steam-onboard` has `docs/experiments/real-area-baseline.txt.now` committed (a leftover of the area check), and the
   committed `real-area-baseline.txt` is older than the live area, so `verify` against it reports a difference.
6. `ruff`/`mypy` are not part of the project; adding them (and typing the mixins) is a separate task.
