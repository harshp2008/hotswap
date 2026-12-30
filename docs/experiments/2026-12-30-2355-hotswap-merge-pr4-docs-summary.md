# Merge of PR #4 into main (work-queue item hotswap-merge-pr4-docs): run record

- Date: 2026-12-30. Start 23:55 IST. Record written 23:55 IST, just before the merge (the tracker line has the merge commit).
- Repo `harshp2008/hotswap`. Own worktree `../hotswap-wq-merge-pr4-docs`, branch `hotswap-merge-pr4-docs`, pushed onto
  PR #4's branch `hotswap-merge-2-3` (fast-forward).
- Base `main`: `195a5ba`. PR #4 head before this record: `570cc80`.
- Authority: the owner's yes on 30 December to merging in this round (17:39 IST "Sure"; 20:55 asking for progress).

## Machine

- hostname `harsh` (main laptop, HP Laptop 15-fd1xxx), Intel Core Ultra 7 155H, 16 cores, 22 threads, 22 GiB RAM
- Ubuntu 24.04.5 LTS, GNOME Shell 46.0, kernel 7.0.0-56-generic
- Python 3.12.3, git 2.43.0, gh 2.45.0. Load at the start: 0.82. Nothing was timed.

## Checks before the merge

| check | result |
| --- | --- |
| files changed by PR #4 before this record | 3, all under `docs/` (129 lines added, 0 removed) |
| diff outside `docs/` against `main` | empty, so the code and tests are those of `195a5ba` |
| `git diff --check` | clean |
| relative links in the 3 files | 39, 0 broken |
| GitHub checks | none: the repository has no CI |
| test suite | not run: no code or test changed and no test reads `docs/`. Last run on this code: 2241 passed, 0 failed, 18 skipped, 1 error (B99), in the [PR #2 and #3 record](2026-12-30-1854-hotswap-merge-2-3-summary.md) |

## Choices, and how to undo each

| # | choice | why | undo |
| --- | --- | --- | --- |
| C1 | this record goes into PR #4 itself | a second record-only PR would be one more for the owner to merge | revert, below |
| C2 | merge commit, not squash or rebase | same as PR #2 and #3; keeps `570cc80` | revert, below |
| C3 | the branch starts from PR #4's head, not from `main` | the item is that PR | nothing |

## Revert

On a new branch from `main`: `git revert -m 1 <the merge commit of PR #4>` (documents only).

## Done

1. PR #4 checked. 2. This record added. Then: PR marked ready and merged.

The live install, its checkout (`steam-onboard`) and the branch `hotswap-trust-check` were not touched.

## To do (owner)

Unchanged: bring the live checkout up to date (steps in the PR #2 and #3 record).

## Bugs

No new bug. Open: B81, B95, B97, B98, B99.
