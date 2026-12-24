# Experiment fix-b96-docs: B96, the open decisions, the runbook rehearsed again, the docs brought up to date

- **Date:** 2026-12-24, start 17:44 IST, end 22:35 IST (a usage-limit pause from about 19:20 to 21:30)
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

- Done: worktree and branch; B96 tests first (20 of 24 fail on `main`); B96 fix (D85); related files 326 / 326 pass; mutations
  10 / 10; campaign step `restore-held` (fix off: 21 of 40 seeds fail, all B96); Stage 4 probe (four new cases); earlier probes unchanged.
  Runbook rehearsed (fresh area and the owner's state), runbook corrected.
  Decisions D85 to D88; docs reorganised (reports in `docs/reports/`, experiments index, Machine block in records); BUGS, README,
  STATUS, the run's report. Final suites twice, campaign 2000 x 60, daemon kills 40 / 40 (Stage 7). Draft PR #2. Tracker,
  audit-fixes file marked, work-queue report.
- To do: nothing left in this item. Next run: see NEEDS_HARSH and the report's backlog.
- Bugs: B96 fixed on this branch. Open: B81, B95, B97 (B97 kept as built, D86). No new bug found.

## NEEDS_HARSH (none blocks this branch)

1. Merge `fix-b96-docs` (PR #2) into `main` when ready, with `hotswapd` stopped: your editable install runs `main`.
2. Before go-live (runbook 4.2): pin `MetroLastLightRedux` and `Watch Dogs 2` (recommended, `hotswap keep`) or unregister them.
   Whether they are registered was not checked (the real database and daemon were not touched).

Audit item 5 (should `real-home-baseline.txt*` stay public) needed no decision: those files were never committed (`.gitignore`).

## Stage 1: tests first

`tests/test_fix_b96.py`, 24 tests at first (25 after Stage 4 added the locked-container case), on the unchanged code: 20 failed, 4 passed (the four check what must stay right: a program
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

## Stage 3: mutations and the campaign with the fix off

`tests/harness/mutations_b96.json`, 10 cases, `python3 -m tests.harness.mutate <dir> tests/harness/mutations_b96.json`. First round
9 of 10: switching off the `in_use` branch of `_replace_local` sent a wrong "an entry appeared at that name" notice and no test
looked. An assertion was added (no `restore_conflict` notice); second round 10 of 10 (`2026-12-24-fix-b96-docs-mutations.txt`).

New campaign step `restore-held` (`tests/test_integrity_random.py`): a program opens the file when the command is typed, before or
during the download, or at the replace step, keeps it open, and saves through it after the answer. With `_holders` finding nothing
(all three looks off), 40 seeds from 810000: 21 fail, all with `B96 restore-held ...: the program's save went into a file that is no
longer at the name` (`2026-12-24-fix-b96-docs-campaign-fix-off.txt`). The 21 kept sandboxes were removed with the marker-checked helper.

## Stage 4: probes

`python3 -m tests.harness.audit_probe_fixes`: 14 cases, the last four new (`2026-12-24-fix-b96-docs-stage4-probe.txt`).

| case | what happened |
|---|---|
| a program keeps the file open (the B96 case) | refused, `in_use`, names the program; the program's later save is the file in the folder |
| a program opens it during the download | the file is kept (`in_use`, "was kept"); after the program closed it, the ticks put its save on Drive |
| a real child process and the real `/proc` scan | refused, names `python3 (pid N, fd)`; its save is on the disk and, after the ticks, on Drive |
| a shell in the folder and another file held | the restore goes ahead (`placed`) |
| PARTIAL container (locked), the file held from before the lock | refused; after the program closed, `placed` |
| a save between the last look and the rename | B97, as before (kept as built, D86) |

`audit_probe` and `audit_probe_small` again: the same as on 20 December except ids, paths and times (`-audit-probe-after.txt`,
`-audit-probe-small-after.txt`). The small probe's notices case runs now; the file kept on 20 December shows it breaking in the
version before its adjustment.

## Stage 5: the runbook rehearsed again

New: `tests/harness/runbook_rehearsal.py` (the driver of 10 December was not kept). It runs every `bash` block of
`docs/PHASE7-RUNBOOK.md` in order with the real CLI and daemon, on an area folder in `/tmp/hotswap-sandbox.*` with an
`_unmanaged` folder and `lost+found`, a local folder as Drive through the real `rclone`, HOME and XDG in the sandbox. The mount
check is faked only inside the two commands (a flag file that `sudo umount` / `sudo mount` remove and create). Not run: `pipx`,
`lsattr`, `chattr`, `sudo touch`, `findmnt`, `fuser` on the partition, and the GNOME steps 4.1, 4.5, 4.6. Two variants:
a fresh area, and `--owner-state` (small `MetroLastLightRedux` and `Watch Dogs 2` registered before 3.1, as on the real
partition since 20 December). Transcripts: `2026-12-24-fix-b96-docs-runbook-rehearsal.txt` and `-owner-state.txt`.

Every "Expect" matched the real output, except where the runbook had drifted:

| runbook said | now |
|---|---|
| last rehearsed 10 December, `main` "once you have merged `hardening-bundle`" | 24 December; `main` |
| nothing about where the owner is | a note: step 0, the config and `setup-area` done on 20 December, three folders in `Games` |
| "`hotswap list` must show `hotswap-trial` and nothing else"; "do not register Metro, or move it into `/mnt/hotswap`" | both other games are in `Games` already. New step before go-live: pin them (`hotswap keep`), tested in the owner-state variant (`[pinned]`, go-live check all `ok`, nothing of theirs offloaded) |
| 3.2 / 3.3: one container | with the owner's two: three lines, `"containers": 3` |
| 4.7: a program that keeps the file open loses its save (B96) | refused with `[in_use]`, names the program (D85). The extra step of the rehearsal shows it with a real `python3` holding `file1.txt`, then the restore works after it closed |
| 4.8 status: nothing about notices | an `[info]` line about the trial's offload may still be listed |

Seen, not a runbook step: a daemon that keeps running while the partition is unmounted and mounted again says
`AREA_UNMOUNTED` in `status` until its next tick, while commands already work. The runbook restarts the daemon (2.6), so it
says `READY` at once. Not changed: the tick is the one place that clears the notice and sets `READY` again.

## Stage 6: decisions and docs

- D85 (B96, built), D86 (B97 kept), D87 (Ctrl-C on the commands that queue a job kept), D88 (the four open questions of
  `REPORT-review.md` and the two left in `REPORT-q2-q4-q5.md`, each closed with what later work did; two backlog items, not built).
- `DECISIONS.md`: the D24 note stood in the middle of the table, so D67 to D84 rendered as one paragraph on GitHub; moved below.
- The hotswap part of `~/Documents/project-org-audit-fixes.md`: 1. the 17 reports into `docs/reports/`, every link fixed (the
  docs index, STATUS, DECISIONS, BUGS, DESIGN, eight run records, seven docstrings in tests); 2. `docs/experiments/README.md`
  (naming, every run with machine, record, evidence and report) and a Machine block written by `scripts/record_experiment.py`;
  3. STATUS header; 4. README `git clone` first; 5. the home listings were never public (gitignored since they were made).
- DESIGN describes D85; the old reports' decision sections point to D85 to D88.

## Incidents

- **A rehearsal daemon was left running for 11 minutes** (18:11 to 18:22). The first rehearsal attempt started the daemon of
  step 2.6 again without stopping the first one (the driver missed the prose "Ctrl+C in terminal A"); the second start gave up,
  the first one ran on in its sandbox, which the driver then removed. Found with `ps` while checking on the suite; stopped with
  SIGINT to its process group. It had HOME, XDG and its area inside the removed sandbox, so it could reach nothing else. Fixed in
  the driver twice: Ctrl+C before `sudo mount` in 2.6, and `start_daemon` stops a running one first. The later rehearsals ended
  with their daemon stopped (`[Ctrl+C in terminal A: the daemon ended with 0]`).
- The shell guard stopped six commands of mine (a redirect to a path in a variable, two heredocs it could not parse, a `git mv` in a
  loop, the QUIET flag written with `>` twice): each was done another way it allows (literal paths, the file tools, the guard's own
  "copy from a temp file" route for the flag). None was reworded to slip past it.

## Stage 7: final suites, campaign, daemon kills (measured last, QUIET flag set)

Run one at a time from a second, clean worktree `../hotswap-wq-b96-measure` (removed at the end), with fresh baselines of the
real area and home taken on 24 December (`HOTSWAP_BASELINE_FILE`, `HOTSWAP_HOME_BASELINE_FILE`).

| what | commit | result | time | load (1 / 5 / 15 min) |
|---|---|---|---|---|
| full suite 1 | `2bd8cb4` | 2259 run, 2241 passed, 0 failed, 0 errors, 18 skipped; real area and home unchanged | 1181 s | 4.88 before; 1.35 / 1.90 / 3.29 after; 19 `claude` |
| full suite 2 | `53adf00` | 2259 run, 2241 passed, 0 failed, 0 errors, 18 skipped; real area and home unchanged | 1131 s | 1.01 / 1.77 / 3.21 before; 1.05 / 1.53 / 2.18 after |
| campaign 2000 x 60, 20 jobs | `d5ea932` | 0 failed, 131 779 steps, 4320 `restore-held` | 1540 s | 1.63 before; 22.02 at the end (its own workers); 18 `claude` |
| daemon kills, seeds 100 to 119 x 2 | `d5ea932` | 40 / 40 recovered (junit, second run) | 719 s | 6.74 / 6.09 / 11.53 before; 2.71 after |

Between the code of suite 1 and the head only docs, the rehearsal driver (not in the suite) and `record_experiment.py` changed;
suite 2 ran the head's tests. Suite timings are under light load; the campaign time is higher than on 20 December (1226 s): it
ran at 22 load with the QUIET flag set, and other runs' Gradle builds were active. Not a measured regression: the campaign is a
correctness run, not a benchmark.

The kills ran twice: the first run's summary line was cut by my `tail` (every seeded kill printed PASSED), so it ran again with a
junit file. In that second run the session-wide real-home check at teardown failed once: `~/.local/bin/evdi_helper` (uscreen,
another project, same size) was replaced at 22:09:25 while other runs were active; hotswap never names that file. Evidence:
`2026-12-24-fix-b96-docs-daemon-kills.txt`, `-campaign-final.txt`, the two suite records.

## Choices and their undo

| choice | why | undo |
|---|---|---|
| No Stage 0 suite on `main`: the baseline is the last run's final suites (2234 / 2216 / 0 / 0 / 18 on `6dd795f`) | since `6dd795f` only README, docs, LICENSE and `pyproject.toml` (licence field) changed; the machine was loaded by another run | run `scripts/run_suite.sh stage0-main` on `aafbefd` |
| Only the file itself counts for B96, not a working folder or another file of the container | the lost save comes from a program that holds that file; refusing for any use of the folder would block restores while a launcher or a shell sits in the folder | widen `Service._holders` to every handle of `ctx.handles_fn(c["path"])` |
| Pin the owner's other two containers before go-live (runbook), rather than unregister them | reversible with `unkeep`, keeps his setup, and the rehearsal shows nothing pinned is touched while live; unregister stays offered as the alternative | edit the section "Other containers before go-live" |
| The rehearsal driver is kept in `tests/harness/` and is not part of the suite | the next rehearsal is one command; it needs no partition and changes nothing outside its sandbox | delete `tests/harness/runbook_rehearsal.py` |
| The third look (inside `place`) keeps the file instead of refusing before Drive moved | at that point Drive already holds the older version; the B91 path (keep, mark DIRTY, upload later) loses nothing and is tested | none needed; revert the branch's code commit to drop B96 as a whole |
