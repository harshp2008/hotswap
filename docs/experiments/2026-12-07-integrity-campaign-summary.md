# Integrity campaign, Stage 5: random campaign results

2026-12-07, branch `integrity`. Runner: `python3 -m tests.harness.campaign` (one sandbox per seed under
`/tmp/hotswap-sandbox.*`, removed on success, kept on failure for replay). Fake Drive, fake clock, real filesystem, real
kill -9 of child processes. Invariants I1 to I7 checked after every operation (see `docs/reports/REPORT-integrity-campaign.md`).

## Run 1 (code before B64; B63's first fix landed while it ran)

`--seeds 2000 --base 0 --steps 60 --jobs 20`: 2000 seeds, **15 failed**, 845 s wall.

| seeds | cause | outcome |
| --- | --- | --- |
| 116, 467, 519, 577, 634, 834 | stale `lost_files` after a restore killed after its done mark | B63 |
| 70 | no live manifest after an offload killed between the history move and the rename | B64 |
| 1499, 1577, 1628, 1691, 1712, 1854, 1869 | the first B63 fix cleared the flag to nothing and hid an UNVERIFIED file (I6) | B63 fix corrected before commit |
| 556 | harness: five clock jumps back left changes more than 2 days in the future; the final offload was rightly `active` | harness fixed |

All 15 pass after the fixes, replayed one by one with
`HOTSWAP_IRANDOM_SEED=<seed> HOTSWAP_IRANDOM_STEPS=60 python3 -m pytest tests/test_integrity_random.py -k one`.

## Run 2 (final code)

`--seeds 2000 --base 0 --steps 60 --jobs 20`: **2000 seeds, 0 failed**, 1028 s wall (20,350 s of seed time).

120,000 operations, of which (counted by the runner; a name with `:` is the op finding nothing to do):

| op | count | op | count |
| --- | --- | --- | --- |
| offload | 16,129 | restore | 14,612 |
| kill -9 of a child mid-operation | 12,026 | sync | 12,016 |
| edit | 11,266 | tick | 7,810 |
| add | 7,696 | program holding a file + offload/make-room | 7,430 |
| bit rot (same size/time/inode) | 6,312 | injected Drive fault | 5,952 |
| restart | 4,117 | verify | 4,021 |
| make-room | 3,976 | clock jump back | 3,929 |
| unregister/register | 3,688 | rename | 3,669 |
| delete | 3,592 | keep / unkeep | 1,943 / 2,021 |
| stale listing during a restore | 1,567 | no-op variants | 4,206 |

Raw per-seed JSONL was in the session scratchpad (not kept in the repository); rerun the command above to get it again.
