# Experiment records

One folder for every record of a test run, campaign, probe or measurement. Records are never edited after their run, except
to fix a link. Where a run stands and what it decided is in its report (`../reports/`); this page says where its records are.

## Naming

| file | written by | what |
| --- | --- | --- |
| `YYYY-MM-DD-HHMM-<run>-<stage>.md` | `scripts/run_suite.sh` (through `scripts/record_experiment.py`) | one full suite: counts per test file, failures, commit, the real-area and real-home checks; since 24 December also the machine |
| `YYYY-MM-DD-<run>-summary.md`, from 24 December `YYYY-MM-DD-HHMM-<run>-summary.md` | the run, by hand | the run record: date and times (IST), machine, branch and commits, counts before and after, stages, every choice with its undo, bugs, Done / To do |
| `YYYY-MM-DD-<run>-<what>.txt` | the run | raw evidence: tests failing before a fix, mutation results, a campaign with a fix switched off, probe output, a runbook rehearsal transcript |
| `real-area-baseline.txt` | `scripts/check_real_area_untouched.sh baseline` | names and modes at the top of `/mnt/hotswap` (read-only check, D73) |
| `real-home-baseline.txt*` | `scripts/check_real_home_untouched.sh baseline` | a listing of the real launchers, `~/.local/bin` and the hotswap folders: **local only**, never committed (`.gitignore`) |

Each record says which machine it ran on. All runs so far ran on the main laptop, `harsh`: HP Laptop 15-fd1xxx, Intel Core Ultra
7 155H (16 cores, 22 threads), 22 GiB RAM, Ubuntu 24.04.5 LTS, GNOME Shell 46.0; kernel 7.0.0-44 until 20 December, 7.0.0-56 on
24 December. Records before 24 December name only the host, kernel and Python; from 24 December `record_experiment.py`
collects the full block itself.

## Runs

| date | run | machine | run record | suite records and evidence | report |
| --- | --- | --- | --- | --- | --- |
| 2026-12-06 | phases 0 to 4 | harsh | [phase0-measure](2026-12-06-2041-phase0-measure.md) | `2026-12-06-2124-*`, `-2127-*`, `-2130-phase0-4-final.md` | [REPORT-phase0-4](../reports/REPORT-phase0-4.md) |
| 2026-12-06 | review | harsh | [review-full-150seeds](2026-12-07-0002-review-full-150seeds.md) | `2026-12-06-2330-review-random-batches.md` | [REPORT-review](../reports/REPORT-review.md) |
| 2026-12-07 | phase5-6-5b | harsh | [scope-phase5-6-5b](2026-12-07-scope-phase5-6-5b.md) | `2026-12-07-0034-*`, `-0045-stage1-phase5.md`, `-0139-stage2-real-drive.md`, `-0141-phase5-6-5b-final.md` | [REPORT-phase5-6-5b](../reports/REPORT-phase5-6-5b.md) |
| 2026-12-07 | phase6b | harsh | [phase6b-final](2026-12-07-0259-phase6b-final.md) | `2026-12-07-0210-*`, `-0335-phase6b-real-drive.md` | [REPORT-phase6b](../reports/REPORT-phase6b.md) |
| 2026-12-07 | review2 | harsh | [review2-summary](2026-12-07-review2-summary.md) | `2026-12-07-1024-*`, `-1100-*`, `-1105-*`, `-1110-*` | [REPORT-review2](../reports/REPORT-review2.md) |
| 2026-12-07 | decisions-tuning | harsh | [decisions-tuning-summary](2026-12-07-decisions-tuning-summary.md) | `2026-12-07-1133-*`, `-1154-transfer-sweep.json`, `-1209-*`, `-1213-*` | [REPORT-decisions-tuning](../reports/REPORT-decisions-tuning.md) |
| 2026-12-07 | phase7-prep | harsh | [phase7-prep-summary](2026-12-07-phase7-prep-summary.md) | `2026-12-07-1223-*`, `-1242-*` | [REPORT-phase7-prep](../reports/REPORT-phase7-prep.md) |
| 2026-12-07 | integrity campaign | harsh | [integrity-campaign-summary](2026-12-07-integrity-campaign-summary.md) | `2026-12-07-1321-*`, `-1540-*`, `-1556-*`, `-2231-integrity-final.md` | [REPORT-integrity-campaign](../reports/REPORT-integrity-campaign.md) |
| 2026-12-07 | q2-q4-q5 | harsh | [q2q4q5-campaign-summary](2026-12-08-q2q4q5-campaign-summary.md) | `2026-12-07-2304-*`, `2026-12-08-0018-*` | [REPORT-q2-q4-q5](../reports/REPORT-q2-q4-q5.md) |
| 2026-12-08 | clock-offset | harsh | [clockoffset-summary](2026-12-08-clockoffset-summary.md) | `2026-12-08-0113-*`, `-0732-*`, `-0838-*` | [REPORT-clock-offset](../reports/REPORT-clock-offset.md) |
| 2026-12-08 | clock-purge-grace | harsh | [purgegrace-summary](2026-12-08-purgegrace-summary.md) | `2026-12-08-0921-*`, `-1101-*` | [REPORT-clock-purge-grace](../reports/REPORT-clock-purge-grace.md) |
| 2026-12-08 | b78-b75 | harsh | [b78b75-summary](2026-12-08-b78b75-summary.md) | `2026-12-08-1148-*`, `-1227-*`, `-1303-*` | [REPORT-b78-b75](../reports/REPORT-b78-b75.md) |
| 2026-12-10 | hardening-bundle | harsh | [hardening-summary](2026-12-10-hardening-summary.md) | `2026-12-10-1519-*` to `-2106-*`, `-hardening-b81-*`, `-1651-hardening-runbook-rehearsal.txt` | [REPORT-hardening-bundle](../reports/REPORT-hardening-bundle.md) |
| 2026-12-10 | sync-overlap | harsh | [sync-overlap-summary](2026-12-11-sync-overlap-summary.md) | `2026-12-10-2351-*`, `2026-12-11-0028-*`, `-0052-*`, `*-sync-overlap-*.txt` | [REPORT-sync-overlap](../reports/REPORT-sync-overlap.md) |
| 2026-12-20 | b83-b84 | harsh | [b83b84-summary](2026-12-20-b83b84-summary.md) | `2026-12-20-0209-*`, `-0258-*`, `2026-12-20-b83*.txt`, `-b84*.txt` | [REPORT-b83-b84](../reports/REPORT-b83-b84.md) |
| 2026-12-20 | lock-writers | harsh | [lockwriters-summary](2026-12-20-lockwriters-summary.md) | `2026-12-20-0639-*`, `-0713-*`, `*-lockwriters-*.txt` | [REPORT-lock-all-writers](../reports/REPORT-lock-all-writers.md) |
| 2026-12-20 | fix-b91-b94 | harsh | [fix-b91-b94-summary](2026-12-20-fix-b91-b94-summary.md) | `2026-12-20-0821-*`, `-0904-*`, `-0956-*`, `*-fix-b91-b94-*.txt` | [REPORT-fix-b91-b94](../reports/REPORT-fix-b91-b94.md) |
| 2026-12-24 | fix-b96-docs | harsh | [fix-b96-docs-summary](2026-12-24-1745-fix-b96-docs-summary.md) | `2026-12-24-*-fix-b96-docs-final-*.md`, `*-fix-b96-docs-*.txt` | [REPORT-fix-b96-docs](../reports/REPORT-fix-b96-docs.md) |
| 2026-12-30 | cleanup | harsh | [cleanup-summary](2026-12-30-1327-cleanup-summary.md) | `2026-12-30-*-cleanup-*.md` | none: the run record is the report |
| 2026-12-28 | steam-onboard (phase 7 live trial, phase 8) | harsh | [phase7-live-trial-and-steam](2026-12-28-2319-phase7-live-trial-and-steam.md) | `2026-12-28-2344-steam-onboard-final-1.md`, `2026-12-29-0004-steam-onboard-final-2.md` | none: the run record is the report |
| 2026-12-30 | Pacify restore test, Watch Dogs 2 archive | harsh | [unity-onto-hotswap](2026-12-30-1345-unity-onto-hotswap.md) | none | none |
| 2026-12-30 | merge of PR #2 and PR #3 | harsh | [hotswap-merge-2-3-summary](2026-12-30-1854-hotswap-merge-2-3-summary.md) | counts inside the run record | none: the run record is the report |
| 2026-12-30 | merge of PR #4 | harsh | [hotswap-merge-pr4-docs-summary](2026-12-30-2355-hotswap-merge-pr4-docs-summary.md) | none: documents only | none: the run record is the report |
| 2026-12-30 | hotswap-trust-check (real-Drive data-loss campaign, live health check, trust report) | harsh | [trust-check](2026-12-30-2030-trust-check.md) | `2026-12-30-*-trust-check-*` | none: the run record is the report |
