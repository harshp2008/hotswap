# hotswap docs: where to find what

Read in this order: [STATUS.md](STATUS.md) (where things stand and what's next), [DESIGN.md](DESIGN.md) (what the system must do and why), then the newest report.

## Living documents

| File | What it is |
| --- | --- |
| [STATUS.md](STATUS.md) | Done by phase with evidence, not built on purpose, next steps, known limits of the tests, open bugs |
| [DESIGN.md](DESIGN.md) | The full design: containers, file states and journal, eviction, locking, sync and crash safety, boot, storage layout, GUI, history, hooks, config, build plan, risks |
| [DECISIONS.md](DECISIONS.md) | Every ambiguous point and the choice made (D1, D2, ...); reports and records cite these ids |
| [BUGS.md](BUGS.md) | Every bug found (B1, B2, ...), its fix and its test |
| [PHASE7-RUNBOOK.md](PHASE7-RUNBOOK.md) | The first real run on the real partition, step by step, with expected outputs |
| [ux-audit-2026-12-24.md](ux-audit-2026-12-24.md) | Outside review of the command line: what confuses or breaks, with fixes (none applied yet) |

## Reports, one per work run (oldest first)

| Report | Run |
| --- | --- |
| [REPORT-phase0-4.md](REPORT-phase0-4.md) | Phases 0 to 4: measurements, core package, policy, harness, offload/restore |
| [REPORT-review.md](REPORT-review.md) | First independent review of every delete, overwrite and lock path |
| [REPORT-phase5-6-5b.md](REPORT-phase5-6-5b.md) | Launch wrapper, real Drive in a throwaway folder, hooks |
| [REPORT-phase6b.md](REPORT-phase6b.md) | Batching, offline detection, go-live |
| [REPORT-review2.md](REPORT-review2.md) | Second adversarial review |
| [REPORT-decisions-tuning.md](REPORT-decisions-tuning.md) | Owner decisions and transfer tuning |
| [REPORT-phase7-prep.md](REPORT-phase7-prep.md) | Merges and the phase 7 runbook |
| [REPORT-integrity-campaign.md](REPORT-integrity-campaign.md) | Integrity campaign (kill after every write step, random campaign) |
| [REPORT-q2-q4-q5.md](REPORT-q2-q4-q5.md) | Two daemons, forward clock jumps, a manifest deleted by hand |
| [REPORT-clock-offset.md](REPORT-clock-offset.md) | Forward clock jumps taken off idle time |
| [REPORT-clock-purge-grace.md](REPORT-clock-purge-grace.md) | History purge and delete grace on the corrected clock |
| [REPORT-b78-b75.md](REPORT-b78-b75.md) | Recovery of open Drive operations, cleaner timer, history-restore order |
| [REPORT-hardening-bundle.md](REPORT-hardening-bundle.md) | Uploads written down first, dry-run repair, runbook rehearsal |
| [REPORT-sync-overlap.md](REPORT-sync-overlap.md) | A typed sync beside the daemon's own |
| [REPORT-b83-b84.md](REPORT-b83-b84.md) | Future-dated saves; which commands still ran beside the daemon |
| [REPORT-lock-all-writers.md](REPORT-lock-all-writers.md) | Every writing command takes turns with the daemon |
| [REPORT-fix-b91-b94.md](REPORT-fix-b91-b94.md) | B91 to B94 fixed (newest) |

## Experiment records

[experiments/](experiments/) holds one record per suite, campaign or measurement run, named `YYYY-MM-DD-HHMM-<run>-<step>.md`, plus `*-summary.md` per work run. The `real-home-baseline.txt.*` files are before/after listings that prove a run never touched the real home folders.
