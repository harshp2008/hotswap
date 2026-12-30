# Report: a typed sync beside the daemon's own, and B81

2026-12-11, branch `sync-overlap` off `main` (`f3ca830`). Not pushed, not merged.
**Revert point for the whole run: `f3ca830`.**

## Read this first

**The overlap was real (B82), and is now impossible.** `hotswap sync` typed by hand could run at the same time as the
daemon's own sync of the same folder. If the file was also saved again at that moment, hotswap could lose a version that was
already safe on Drive. Now the two take turns: a typed sync waits for the daemon to finish, then runs. Nothing changes in
what you type.

**Merge this branch before step 3.3 of the runbook.** The fix is only on `sync-overlap`.

**Also built:** the notice after the clock was set back now says why, which folder, and until when (your D1);
`hotswap verify` can say `PENDING_REPAIR` (your D2); a daemon-kill test that fails keeps its evidence.

**Needs your decision** (nothing was changed for these three)

1. **D2 as you worded it almost never applies to the real B81.** Example: the daemon is killed while it writes a manifest,
   you start it, and run `verify`. Your third condition asks for an *open* journal entry, but the daemon closes that entry
   when it starts, before you can type anything. So `verify` still says `EXTRA`, exit 4, until the manifest is rewritten.
   *Options:* (A) leave it. (B) **Recommended:** let the third condition also be true when hotswap's record says this
   manifest is due to be rewritten. The other two conditions stay. (C) Make the daemon rewrite such a manifest right after
   it starts.
   This is not urgent: with B82 fixed, B81 showed in 0 of 80 kills under load (5 of 80 before).
2. **B83: a file edited while the date was wrong (ahead) is not uploaded by itself once the date is right.** Example: the
   laptop shows 20 December for an hour, you save a game, the date goes back to 10 December. hotswap does not upload that
   save until 20 December. Typing `hotswap sync` uploads it, and any new change in the folder does too.
   *Options:* (A) leave it. (B) **Recommended:** measure this wait with the clock ledger and treat a change dated in the
   future as old enough to upload. Uploading early is safe: nothing local is deleted by it.
3. **B84: `history-restore` can run beside the daemon's sync**, the same kind of overlap as B82. Example: you put back an
   old version of a save while the daemon uploads the new one. In 14 tries nothing that Drive held was lost, but 3 times
   something on Drive was overwritten without first going to the history.
   *Options:* (A) leave it. (B) **Recommended:** let it take turns like the typed sync, with the same lock. Until then, do
   not run `history-restore` while `hotswap jobs` shows a running sync.

**Nothing weakened** verify-before-delete, the journal order, the lock logic, the go-live gate or the mount guard.

## Counts

| | before (`main`, `f3ca830`) | after (this branch) |
|---|---|---|
| full suite: run / passed / failed / errors / skipped | 1791 / 1773 / 0 / 0 / 18 | 1965 / 1947 / 0 / 0 / 18, twice (174 tests added) |
| random campaign, 2000 seeds x 60 steps | 0 failed, 1342 s (1) | 0 failed, 1454 s (the new step ran 4,896 times) |
| daemon kills, seeds 100 to 119 x 2 | 40 / 40 (1) | 40 / 40 |
| daemon kills under load, 80: `verify` not clean at once (B81) | 5 | 0 |
| overlap cases on the same tests | 104 of 108 failed | 115 of 115 pass (7 added) |

(1) Recorded in the last run at `9a900f9`; `git diff 9a900f9 f3ca830 -- hotswap tests` is empty, so it is the same code.
The campaign has a new step (`overlap`), so the same seed number no longer makes the same steps as before.

## Stage 1: the overlap

**From the code:** `hotswap sync` runs on the thread of its connection, the daemon's sync on the worker thread. The only
check between them looked at `ctx.busy`, which nothing ever sets for a sync. So there was no exclusion.

**Shown on the unchanged code** (real threads, one sync held at each of its steps, the file saved again in between):
`../experiments/2026-12-10-sync-overlap-b82-before.txt`. In 8 cases a version that Drive held was lost for good. The other
failures: overwritten without a history move, two Drive objects of one name, no manifest, or a failed sync. The fake
Drive was taught one thing for this, that Google Drive allows two objects of one name.

**The fix** (`hotswap/service.py`, D74): one lock that the worker's jobs, its ticks and a typed sync take in turn. After an
hour of waiting a typed sync gives up with `busy`. `status` and `list` answer at once meanwhile.

**Mutation checks** (each piece switched off once): typed sync without the lock 111 tests fail; the worker's jobs 109; a
tick 1; no second look at the area after the wait 1; no `busy` 1. In the random campaign, without the lock, 34 of 40
seeds fail.

Two small consequences, both in D74: during a long typed sync the daemon's regular checks wait; and a hook script that itself runs
`hotswap sync` waits until its own time limit (60 s).

## Stage 2: the notice (D1, D75)

`tests/test_set_back_notice.py`, 31 tests; 24 of the first 30 failed before the change. The notice reads, for example:

> no container can be offloaded: the clock was set back, so these still count as recently changed: g1 (until 2027-01-20
> 01:38:05). After that the usual rules apply again (30 idle days). To offload one by hand sooner, change any file in it once

D63 itself is unchanged. 11 mutations, all caught; one survived at first and its test was made stricter. If another folder
is merely not idle long enough, you get the old notice about that one: then the clock is not the *only* reason.

## Stage 3: PENDING_REPAIR (D2, D76)

`tests/test_pending_repair.py`, 27 tests; 8 failed before the change. Each condition switched off alone gives `EXTRA`.
9 mutations, all caught. Exit code 0, its own line, its own count; clean after the repair. A manifest that is missing at
that moment is still reported as `MISSING`.

## Stage 4: daemon-kill tests

A failing case now moves its sandbox to `/tmp/hotswap-sandbox.XXXXXX/world`, writes `evidence.txt` beside it (verify output,
jobs, journal rows, Drive listing, daemon log) and names both in the message. Shown with a forced failure:
`../experiments/2026-12-11-sync-overlap-forced-kill-failure.txt`. The wait loop that called `status <name>` is fixed.

**One thing to know:** that broken loop always wasted 25 seconds, which hid B81 most of the time. With it fixed, the
test asks `verify` again for up to 90 s, but only while the scratch manifest is its *one* complaint. How long it waited is recorded.

## Where things are

| | |
|---|---|
| run record | `../experiments/2026-12-11-sync-overlap-summary.md` |
| load test for B81 | `../experiments/2026-12-11-sync-overlap-b81-load.txt` |
| probe for B84 | `../experiments/2026-12-11-sync-overlap-b84-probe.txt` |
| raw failures before each change | `../experiments/2026-12-10-sync-overlap-{b82,d1,d2}-before.txt` |
| runbook | step 3.3 says the sync may wait; step 4.6b says what `PENDING_REPAIR` means |
