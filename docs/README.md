# hotswap docs: where to find what

Read in this order: [STATUS.md](STATUS.md) (where things stand and what's next), [DESIGN.md](DESIGN.md) (what the system must do and why), then the newest report.

## Living documents

| File | What it is |
| --- | --- |
| [STATUS.md](STATUS.md) | Done by phase with evidence, not built on purpose, next steps, known limits of the tests, open bugs |
| [DESIGN.md](DESIGN.md) | The full design: containers, file states and journal, eviction, locking, sync and crash safety, boot, storage layout, GUI, history, hooks, config, build plan, risks |
| [ARCHITECTURE.md](ARCHITECTURE.md) | Which file does what |
| [DECISIONS.md](DECISIONS.md) | Every ambiguous point and the choice made (D1, D2, ...); reports and records cite these ids |
| [BUGS.md](BUGS.md) | Every bug found (B1, B2, ...), its fix and its test |
| [PHASE7-RUNBOOK.md](PHASE7-RUNBOOK.md) | The first real run on the real partition, step by step, with expected outputs |
| [HOW-TO-PLAY-NEW-GAME.md](HOW-TO-PLAY-NEW-GAME.md) | Install a new game and move it into hotswap (`hotswap steam add`) |
| [BACKLOG.md](BACKLOG.md) | Ideas noted by the owner, not yet decided or built |

## Reports, one per work run (oldest first, in `reports/`)

| Report | Run |
| --- | --- |
| [reports/REPORT-phase0-4.md](reports/REPORT-phase0-4.md) | Phases 0 to 4: measurements, core package, policy, harness, offload/restore |
| [reports/REPORT-review.md](reports/REPORT-review.md) | First independent review of every delete, overwrite and lock path |
| [reports/REPORT-phase5-6-5b.md](reports/REPORT-phase5-6-5b.md) | Launch wrapper, real Drive in a throwaway folder, hooks |
| [reports/REPORT-phase6b.md](reports/REPORT-phase6b.md) | Batching, offline detection, go-live |
| [reports/REPORT-review2.md](reports/REPORT-review2.md) | Second adversarial review |
| [reports/REPORT-decisions-tuning.md](reports/REPORT-decisions-tuning.md) | Owner decisions and transfer tuning |
| [reports/REPORT-phase7-prep.md](reports/REPORT-phase7-prep.md) | Merges and the phase 7 runbook |
| [reports/REPORT-integrity-campaign.md](reports/REPORT-integrity-campaign.md) | Integrity campaign (kill after every write step, random campaign) |
| [reports/REPORT-q2-q4-q5.md](reports/REPORT-q2-q4-q5.md) | Two daemons, forward clock jumps, a manifest deleted by hand |
| [reports/REPORT-clock-offset.md](reports/REPORT-clock-offset.md) | Forward clock jumps taken off idle time |
| [reports/REPORT-clock-purge-grace.md](reports/REPORT-clock-purge-grace.md) | History purge and delete grace on the corrected clock |
| [reports/REPORT-b78-b75.md](reports/REPORT-b78-b75.md) | Recovery of open Drive operations, cleaner timer, history-restore order |
| [reports/REPORT-hardening-bundle.md](reports/REPORT-hardening-bundle.md) | Uploads written down first, dry-run repair, runbook rehearsal |
| [reports/REPORT-sync-overlap.md](reports/REPORT-sync-overlap.md) | A typed sync beside the daemon's own |
| [reports/REPORT-b83-b84.md](reports/REPORT-b83-b84.md) | Future-dated saves; which commands still ran beside the daemon |
| [reports/REPORT-lock-all-writers.md](reports/REPORT-lock-all-writers.md) | Every writing command takes turns with the daemon |
| [reports/REPORT-fix-b91-b94.md](reports/REPORT-fix-b91-b94.md) | B91 to B94 fixed |
| [reports/REPORT-fix-b96-docs.md](reports/REPORT-fix-b96-docs.md) | B96 fixed, the open decisions closed, runbook rehearsed again, docs reorganised (newest) |

## Experiment records

[experiments/README.md](experiments/README.md) is the index: the naming rules, and for every work run its machine, its run
record, its suite records and evidence, and its report. The `real-home-baseline.txt*` listings that prove a run never touched
the real home folders stay on the laptop (gitignored).
