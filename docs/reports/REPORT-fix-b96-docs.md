# Report: B96 fixed, the open decisions closed, the runbook rehearsed again, the docs reorganised

2026-12-24, branch `fix-b96-docs` off `main` (`aafbefd`), worktree `../hotswap-wq-b96`. Pushed; draft PR #2 to `main` (https://github.com/harshp2008/hotswap/pull/2), **not merged**
(`main` is your `pipx --editable` install). **Revert point for the whole run: `aafbefd`** (nothing of it is on `main`).
Run record: `../experiments/2026-12-24-1745-fix-b96-docs-summary.md`.

## Read this first

**What is different for you**

- **B96 is fixed (your option B, D85).** `hotswap history-restore --replace-local` now refuses while a program has the file open,
  and names it: `save.dat in Watch Dogs 2 is open in WatchDogs2.exe (pid 4242, fd): nothing was restored ... Close the program,
  then ask again`. It looks when you type it, when its turn comes, and right before the file is replaced. If the program opens the
  file only while the old version is being fetched, your file is kept, as a save is (B91), and the next sync uploads it.
  A program that only has its working folder in the container, or another file of it open, does not stop it.
- **B97 stays as built (option A, D86)**, and so does **Ctrl-C on `offload`, `restore`, `make-room`, `verify` (option A, D87)**.
- **The four old open questions of the review run are closed (D88)**, with what later work did about each; two of them are
  backlog items now, not built. The two left in `REPORT-q2-q4-q5.md` are closed there too.
- **The runbook was rehearsed again** on a throwaway area and corrected. It now knows where you are (step 0, the config and
  `setup-area` done on 20 December, `MetroLastLightRedux` and `Watch Dogs 2` in `Games`) and has **a new step before go-live:
  pin those two** (`hotswap keep`), because go-live makes offloads real for every registered container.
- **Docs:** the 17 reports are in `docs/reports/`, `docs/experiments/README.md` indexes every run with its machine, and every
  new suite record carries the laptop's specs.

**NEEDS_HARSH** (none blocks anything in this branch)

1. **Merge `fix-b96-docs` into `main` when you are ready.** Your installed `hotswap` runs `main`, so B96 reaches it only then.
   Do it while `hotswapd` is not running (runbook rule 7).
2. **Before go-live (runbook 4.2): pin or take out `MetroLastLightRedux` and `Watch Dogs 2`.** Recommended: pin (`hotswap keep`;
   undo `hotswap unkeep`). The alternative is `hotswap unregister`. I could not see whether they are registered: I did not open your
   database or talk to your daemon.

## Counts

| | before (`main`) | after (this branch) |
|---|---|---|
| full suite: run / passed / failed / errors / skipped | 2234 / 2216 / 0 / 0 / 18 (run fix-b91-b94, same code but docs and the licence field) | 2259 / 2241 / 0 / 0 / 18, twice (`2bd8cb4`, 1181 s; `53adf00`, 1131 s) |
| random campaign, 2000 seeds x 60 steps | 0 failed, 1226 s (run fix-b91-b94) | 0 failed, 1540 s (`d5ea932`; 131 779 steps, 4320 of them `restore-held`) |
| daemon kills, seeds 100 to 119 x 2 | 40 / 40 (run fix-b91-b94) | 40 / 40 (`d5ea932`, junit; the run's one error is the real-home check catching another project's `~/.local/bin/evdi_helper` being replaced, see the evidence) |
| the new tests (`tests/test_fix_b96.py`) | 20 of 24 fail | 25 of 25 pass |
| mutation checks (`tests/harness/mutations_b96.json`) | | 10 of 10 caught (first round 9 of 10) |
| campaign with the fix off, 40 seeds | | 21 fail, all naming B96 |

## The fix

| where | what |
|---|---|
| `Service._holders` | the programs that hold that file itself: open, mapped or run from it, by path or by inode (D47) |
| `Service._refuse_if_held` | refuses with `in_use`, names up to five programs, changes nothing |
| `cmd_history_restore` | looks when typed, before the wait (also in dry-run) |
| `_history_restore` | looks when the turn comes, before anything on Drive moves |
| `safepath.place(busy=)` | looks right before the last look of D81 and the rename; `in_use` keeps the file like a save (`_kept_the_save`) |

Nothing weakened verify-before-delete, the journal order, the lock logic, the go-live gate or the mount guard.

## Tests, mutations, campaign, probes

25 tests: refused at once (fd, map, exe; folder and file containers), through another mount namespace, in dry-run, a locked
(PARTIAL) container, opened while it waits for its turn, opened before, during and after the download, the ticks alone upload the
kept file, the order of the last looks, a real child process with the real `/proc` scan; and four that must stay as they are (a
working folder, another file open or mapped, no local file). Mutations: 10, one survived the first round (a wrong
"entry appeared" notice), an assertion was added. New campaign step `restore-held`. Stage 4 probe: four new cases, all as intended;
`save_between_look_and_rename` is still B97. The probes of the last two audits: unchanged.

## The runbook

Driver `tests/harness/runbook_rehearsal.py` (kept now; the one of 10 December was not), two variants (a fresh area; your state).
Every "Expect" matched the real output except where the runbook had drifted; all fixed:

| runbook said | now |
|---|---|
| rehearsed 10 December; "`main` once you have merged `hardening-bundle`" | 24 December; `main` |
| nothing about where you are | step 0, the config, `setup-area` done; three folders in `Games` |
| "`hotswap list` must show `hotswap-trial` and nothing else"; "do not register Metro or move it into `/mnt/hotswap`" | new section: pin the other two before go-live (rehearsed: `[pinned]`, all go-live checks `ok`, nothing of theirs offloaded) |
| 3.2 / 3.3: one container | with your two: three lines, `"containers": 3` |
| 4.7: a program that keeps the file open loses its save | refused with `[in_use]` (rehearsed with a real `python3` holding `file1.txt`) |
| 4.8: nothing about notices | an `[info]` line about the trial's offload may still be listed |

Seen and left: a daemon that keeps running across an unmount and mount says `AREA_UNMOUNTED` in `status` until its next tick,
while commands already work. The runbook restarts the daemon, so you will not see it.

## Docs

| audit item (`project-org-audit-fixes.md`, hotswap) | done |
|---|---|
| 1. the 17 reports flat in `docs/` | moved to `docs/reports/`; every link fixed (docs index, STATUS, DECISIONS, BUGS, DESIGN, records, test docstrings) |
| 2. no experiments index; records lack laptop specs | `docs/experiments/README.md` (naming, every run with machine, record, evidence, report); `scripts/record_experiment.py` writes a Machine block |
| 3. STATUS header with stacked dates | one date, one `main` commit |
| 4. README: `git clone` before `pipx install` | done |
| 5. should `real-home-baseline.txt.*` stay public | they never were: gitignored since they were made; the index says so |

Also: `DECISIONS.md` had the D24 note in the middle of its table, so D67 to D84 did not show as a table on GitHub; the note is
below the table now. DESIGN describes D85.

## Backlog (not built, from D86 to D88)

- finish an interrupted `history-restore` automatically (today recovery rolls it back, D67, and you type it again);
- retry a typed `offload` that was cancelled because files appeared (the cleaner already plans again by itself);
- remove a queued job whose terminal went away before it started (D87 option B);
- swap the files in one step in `history-restore` (D86 option B).

## Where things are

| | |
|---|---|
| run record | `../experiments/2026-12-24-1745-fix-b96-docs-summary.md` |
| suites | `../experiments/2026-12-24-1835-fix-b96-docs-final-1.md`, `-1855-fix-b96-docs-final-2.md` |
| campaign, daemon kills | `../experiments/2026-12-24-fix-b96-docs-campaign-final.txt`, `-daemon-kills.txt` |
| before the fix, mutations, campaign with the fix off | `../experiments/2026-12-24-fix-b96-docs-before.txt`, `-mutations.txt`, `-campaign-fix-off.txt` |
| probes | `../experiments/2026-12-24-fix-b96-docs-stage4-probe.txt`, `-audit-probe-after.txt`, `-audit-probe-small-after.txt` |
| runbook rehearsal | `../experiments/2026-12-24-fix-b96-docs-runbook-rehearsal.txt`, `-owner-state.txt` |
