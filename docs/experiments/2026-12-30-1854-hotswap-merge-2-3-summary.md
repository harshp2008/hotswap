# Merge of PR #2 and PR #3 into main (work-queue item hotswap-merge-2-3): run record

- Date: 2026-12-30. Start 18:54 IST. End 20:30 IST.
- Repo `harshp2008/hotswap`. Own worktree `../hotswap-wq-merge-2-3`, branch `hotswap-merge-2-3`.
- `main` before: `aafbefd`. `main` after: `195a5ba`.
- Authority: the owner's yes on 30 December, 17:39 IST ("PR 2 first, then PR 3"). It covers these two merges, no tag, no release.

## Machine

- hostname `harsh` (main laptop, HP Laptop 15-fd1xxx), Intel Core Ultra 7 155H, 16 cores, 22 threads, 22 GiB RAM
- Ubuntu 24.04.5 LTS, GNOME Shell 46.0, kernel 7.0.0-56-generic
- Python 3.12.3, pytest 7.4.4, rclone v1.60.1-DEV, git 2.43.0, gh 2.45.0
- Load: 1-minute average 0.7 at the start of the first suite, about 4 at the end of the second (other runs were busy).
  Durations below are not benchmarks.

## Merged

| step | commit | what |
| --- | --- | --- |
| PR #2 | `454a1a6` (19:18 IST) | merge commit of `005d9e0` (`fix-b96-docs`, 19 commits) onto `aafbefd`. No rebase needed: `main` had not moved |
| docs | `3490a65` | on PR #3's branch: README and STATUS say what `main` holds after both merges. Documents only |
| PR #3 | `195a5ba` (20:02 IST) | retargeted to `main`, merge commit of `3490a65` (`cleanup/2026-12`, 21 commits with the docs one) |

`195a5ba` has the same tree as `3490a65`, the tree the second suite ran on.

## Tests

`python3 -m pytest tests -p no:cacheprovider --junitxml=...`, on throwaway areas and a sandbox `HOME`.

| run | commit | results | passed | failed | errors | skipped | duration |
| --- | --- | --- | --- | --- | --- | --- | --- |
| PR #2 head | `005d9e0` | 2260 | 2241 | 0 | 1 | 18 | 1291 s |
| PR #3 head, the future `main` | `3490a65` | 2260 | 2241 | 0 | 1 | 18 | 1742 s |
| trial: `main` merged into `steam-onboard` | unreferenced | 2276 | 2257 | 0 | 1 | 18 | 1451 s |

2260 results are 2259 tests plus one teardown error. The first two runs have the same test ids. The counts match the records
of PR #2 and PR #3.

**The 1 error (B99)** is the session check that the real home did not change, reported at the last test's teardown. The whole
before/after difference was:

- every run: `~/.local/share/hotswap/state.db-wal` and `state.db-shm`, written by the live `hotswapd`;
- first run also: `~/.local/bin/mcpgw-keyring-gate` and `mcpgw-wait-keyring`, rewritten at 19:14:10 by something outside this
  run (another project's files; no hotswap code or test names them).

**No behaviour change in PR #3**, checked a second way: of 654 functions and methods in `hotswap/` before, 646 have the same
syntax tree after (docstrings ignored), 5 unused ones are gone (`history_usage`, `reset`, `set_txn`, `socket_mode`,
`stat_sig`), and 3 differ only by a dropped unused local, exception name or the unused `mode_check` parameter.

Not run again: the random campaign, the daemon kills and the runbook rehearsal (last run on 24 December, before the cleanup).
The real-area check (`scripts/check_real_area_untouched.sh`) was not run.

## `main` and `steam-onboard` (what the live install runs)

`steam-onboard` is at `8e2e803`; 3 of its commits (`5b8f075`, `5d12896`, `8e2e803`) exist only on this laptop. It was not
changed or merged.

**On `main`, missing from the live install** (42 commits):

- B96 fix (D85): the live `history-restore --replace-local` still replaces a file that a program holds open. This is the only
  intended behaviour difference on the `main` side.
- The cleanup: `service.py` and `hooks.py` split into modules, unused code removed, comments.
- `tests/test_fix_b96.py`, the runbook rehearsal driver, `docs/reports/`, `docs/ARCHITECTURE.md`, the records of 24 and 30
  December.

**On the live install, missing from `main`** (10 commits):

- `hotswap steam add|remove|list`: `hotswap/steam.py`, the commands in `hotswap/cli.py`, `tests/test_steam.py`, one line of
  `tests/test_pins_cli.py`.
- `docs/HOW-TO-PLAY-NEW-GAME.md`, `docs/BACKLOG.md` (one-step setup; make room before a download).
- Four records: phase 7 live trial (28 Dec), two final suites, Pacify restore and Watch Dogs 2 archive (30 Dec).
- README and STATUS lines on go-live, the systemd unit and linger.
- `docs/experiments/real-area-baseline.txt.now`, a leftover committed by mistake.

**Bringing the live checkout up to date** (the owner's step):

```bash
systemctl --user stop hotswapd        # when no transfer is running
cd ~/"Documents/GITHUB PROJECTS/hotswap"
git fetch origin && git merge origin/main
# resolve README.md and docs/STATUS.md (the only conflicts), then: git add ... && git commit
systemctl --user start hotswapd
```

No reinstall is needed: the editable install maps the whole `hotswap/` folder.

## Choices, and how to undo each

| # | choice | why | undo |
| --- | --- | --- | --- |
| C1 | merge commits, not squash or rebase | keeps the hashes the records cite; one revert per PR | see Revert |
| C2 | PR #3 not rebased | its base `005d9e0` has the same tree as `454a1a6`; a rebase would change no file and need a force-push | nothing |
| C3 | one docs commit on PR #3 before merging it | README and STATUS would have been false on `main` the moment it merged | `git revert 3490a65` |
| C4 | pytest run directly, not `scripts/run_suite.sh` | the script also reads `/mnt/hotswap`, which is live. So there is no per-suite record file; the counts are here | nothing |
| C5 | the B99 teardown error did not stop the merges | every test passed; the difference is the daemon's and another project's files | see Revert |
| C6 | trial merge into `steam-onboard` tested as an unreferenced commit | shows whether the live update works; nothing pushed, no branch moved | nothing (`git gc` drops it) |
| C7 | this record is in its own draft PR, not merged | the yes covers PR #2 and PR #3 only | close the PR |

## Revert

On a new branch from `main`, newest first (PR #3 builds on PR #2):

```bash
git revert -m 1 195a5ba      # PR #3 and the docs commit
git revert -m 1 454a1a6      # PR #2; the tree is then that of aafbefd
```

To merge the same branches again later, revert those reverts.

## Done

1. PR #2 tested, marked ready, merged.
2. PR #3 retargeted, checked for behaviour change, tested, merged.
3. `main` compared with `steam-onboard`, and the merge between them tried and tested.

## To do (owner)

1. Bring the live checkout up to date (above). Until then B96 is open in the live install.
2. Push the 3 local commits of `steam-onboard`, and decide when `steam-onboard` goes into `main`.

## Bugs

No new bug from this run. Open: B81, B95, B97, B98, B99.

Seen on 30 December during real use and written only in `2026-12-30-1345-unity-onto-hotswap.md` on `steam-onboard`, not yet in
`BUGS.md`: every transfer is capped at `bwlimit_while_active` (5 MB/s), also with no game running (`hotswap/daemon.py`,
`build_remote`; the same on `main`). DESIGN.md says the cap is for while a game or editor runs.
