# Experiment q2q4q5-campaign: random campaign on the code of run q2-q4-q5

- **Date:** 2026-12-07 to 2026-12-08 (IST)   **Host:** harsh, Linux 7.0.0-44-generic, Python 3.12.3, 20 jobs
- **Branch:** `q2-q4-q5` (uncommitted working tree at the time of the run)
- **Revert commit hash (state before this run):** `054265a`
- **Mode:** throwaway sandboxes `/tmp/hotswap-sandbox.*` only, fake Drive, fake clock, real filesystem, real kill -9
- **Command:** `python3 -m tests.harness.campaign --seeds 2000 --base 0 --steps 60 --jobs 20`

New operations in the set (invariants I1 to I7 as before, plus what each of these asserts):

| op | asserts |
| --- | --- |
| second daemon (start attempt; takeover before an offload or make-room; takeover in the middle of an offload) | the second one is refused while the heartbeat is fresh; **no local file is deleted and no row evicted after the foreign heartbeat appeared** |
| forward clock jump (2, 8 or 40 days, low space, sometimes set back) | the pause starts; **no cleaner action, no make-room, no eviction during it**; it ends at a sane tick |
| manifest deleted by hand (rewritten at once, or left flagged until the end) | restore refuses and writes nothing; `rewrite_manifest` succeeds; no container is left without a manifest |

Adding operations changes the sequence every seed produces, so seeds are not comparable with the integrity campaign's.

## Before (integrity campaign, code `054265a`)

2000 seeds x 60 ops, 0 failed, 1028 s. 12,026 kill -9 children, 6,312 bit rot, 7,430 in-use.

## Run 1

2000 seeds, **1 failed** (seed 683), 1179 s. `rewrite_manifest` refused with `listing_mismatch`: a sync killed after an
upload, then a rename, had left an object with no row (B69). The refusal is intended; the message now says where the
object is and what to do, and the harness does that after checking the object is no current file of the user's. Seed 683
then passed on replay.

## Run 2 (final code)

**2000 seeds x 60 ops, 0 failed**, 1166 s wall (23,072 s of seed time), no sandbox left behind.

| op | count | op | count |
| --- | --- | --- | --- |
| offload | 14,593 | restore | 13,386 |
| sync | 10,859 | kill -9 of a child mid-operation | 10,754 |
| edit | 10,026 | tick | 7,220 |
| add | 6,752 | program holding a file + offload/make-room | 6,670 |
| bit rot | 5,728 | injected Drive fault | 5,433 |
| verify | 3,734 | **forward clock jump** | 3,682 |
| make-room | 3,669 | clock jump back | 3,649 |
| restart | 3,626 | **second daemon** | 3,488 |
| unregister/register | 3,375 | delete | 3,272 |
| rename | 3,249 | unkeep / keep | 1,817 / 1,785 |
| **manifest deleted by hand** | 1,687 | stale listing during a restore | 1,302 |
| no-op variants (nothing to act on) | 6,431, of which manifest 1,874 | | |

Replay one seed: `HOTSWAP_IRANDOM_SEED=<seed> HOTSWAP_IRANDOM_STEPS=60 python3 -m pytest tests/test_integrity_random.py -k one`
