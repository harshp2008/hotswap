# Report: B83, B84, and which commands still run beside the daemon

2026-12-20, branch `b83-b84` off `main` (`59c65ea`). Not pushed, not merged.
**Revert point for the whole run: `59c65ea`.**

## Read this first

**B83 is fixed.** A file you saved while the date was ahead is now uploaded as soon as the date is right again. Before, it
waited until the date caught up. For offloading nothing changed: such a folder still counts as recently used.

**B84 is fixed.** `history-restore` now waits for the daemon's sync to finish, then runs, like a typed `sync`.

**The audit found more than two further problems, so I listed them and fixed none**, as you asked. Nine commands can still
change things while the daemon works; five problems were shown (B85 to B89). They need bad timing, which the tests forced.

**Before your first real run:** merge this branch. Then, until B85 is fixed, use `hotswap sync` instead of `hotswap scan`
(step 3.3 of the runbook says when `scan` is fine).

**Needs your decision**

1. **Should the other commands take turns too (B85 to B89)?** Example: you type `hotswap scan` at the moment the daemon
   uploads a new file. The file is on Drive, but not in Drive's list of files, and `hotswap verify` says `MISSING`.
   *Options:* (A) leave it, and take care when typing. (B) **Recommended:** let all nine take turns with the same lock, in
   the next run. It is a small change per command. You would notice that `keep` or `scan` sometimes answers only after the
   daemon's current upload. (C) Only `scan`, `rebuild` and `hook`, the three that can leave something wrong on Drive.
2. **B90: a save made while `history-restore` waits is lost.** This is a side effect of the B84 fix. Example: you type
   `history-restore --replace-local`; the daemon is uploading for another minute; the game saves in that minute. Then the
   old version replaces that save, and no copy of it is on Drive. You did confirm replacing the local file, but not that save.
   *Options:* (A) leave it, and do not save until the command has answered. (B) **Recommended:** if the file changed after
   you typed the command, stop with "the file changed meanwhile, ask again" and change nothing. (C) Upload the new save
   first, so that it is in the history, then restore.

**B81** stays as built (your D2): open, "watch after the first real run".

**Nothing weakened** verify-before-delete, the journal order, the lock logic, the go-live gate or the mount guard.

## Counts

| | before (`main`, `59c65ea`) | after (this branch, code `46e6db1`) |
|---|---|---|
| full suite: run / passed / failed / errors / skipped | 1965 / 1947 / 0 / 0 / 18, 920 s | 2053 / 2035 / 0 / 0 / 18, twice (88 tests added), 1169 s and 1168 s (2) |
| random campaign, 2000 seeds x 60 steps | 0 failed, 1454 s (1) | 0 failed, 1342 s |
| daemon kills, seeds 100 to 119 x 2 | 40 / 40 (1) | 40 / 40 |
| B83 tests on the same tests | 17 of 25 failed | 25 of 25 pass |
| B84 tests | 57 of 62 failed | 63 of 63 pass (one added) |

(1) Recorded in the last run at `461f003`; `git diff 461f003 59c65ea -- hotswap tests` is empty, so it is the same code.
The campaign has two new steps, so the same seed number no longer makes the same steps as before.
(2) The two final suites ran at the same time, so their duration cannot be compared with the first one.

## B83: a change dated in the future

Three stamps could hold the upload back, not only the one in the bug report: the time of the last change, the back-off after
a failed sync, and the wake-up time of a sync that waits for the network. All three are handled (D77, `hotswap/sync.py:156`,
`hotswap/service.py:623`). A stamp up to 2 minutes ahead still follows the normal rules.

`tests/test_b83_future_dated.py`, 25 tests: 17 failed on the unchanged code, all pass now. They cover: uploaded at the next
sync; the cleaner still sees a recent change; edited again; after the correction; the clock jumping back and forth;
`history` and `verify` clean. Mutations: 6 of 6 caught.

## B84: `history-restore` beside the daemon's sync

`tests/test_history_restore_overlap.py`, 63 tests, all pass. On the unchanged code 57 of the 62 that existed then failed
(one was added later). They hold one of the two at each of its steps and start the other, in both orders. At the end every version that
Drive ever held is live or in the history. `kill -9` at 70 steps (21, 21, 19 and 9): nothing lost, clean after the
restart. Mutations: 5 of 5 caught.

What can be refused is refused at once; only a restore that will run waits (D78).

## The random campaign

Two new steps: `future-save` and `overlap-restore`. With the fix switched off, 27 of 40 seeds fail (B83) and 20 of 40 (B84).

In the first try of the new step 5 of 200 seeds failed. That was my check, not hotswap: when Drive fails exactly between the
two halves of a `history-restore`, Drive has no live copy until the daemon's next tick puts it back (known, D67). The step now
lets one tick pass and then insists on the repair.

## The audit: every command

32 commands of the daemon (`hotswap/api.py:21`). Lines are in `hotswap/service.py` unless another file is named.

| group | how many | commands |
|---|---|---|
| on the worker (safe) | 4 | `offload` 422, `restore` 480, `make-room` 945, `verify` 958: the command only queues a job |
| on the connection, taking turns (safe) | 3 | `sync` 1183, `history-restore` 1308, `tick` 987 |
| on the connection, **not** taking turns (findings) | 9 | see the next table |
| on the connection, one small write of its own | 6 | `touch` `catalog.py:317`, `launch` 398, `notices --ack` 1563, `reload` 1570, `go-live` 1589, `cancel` 531 |
| only reads | 10 | `status` 264, `list` 313, `detail` 328, `tree` 331, `preflight` 364, `jobs` 551, `job` 554, `log` 1207, `history-list` 1292, `doctor` 1682 |

The nine, each forced to run beside the daemon (`python3 -m tests.harness.audit_probe`, raw output in
`../experiments/2026-12-20-b83b84-audit-probe-after.txt`):

| command | writes | what happened | |
|---|---|---|---|
| `scan` 1199 | database | beside a scan: that tick fails, the next one is fine. Beside a sync: a new file is missing from the Drive manifest | B85 |
| `rebuild` 1413 | database, marker | stops half way; the folder gets a second Drive folder and the first belongs to nothing | B86 |
| `hook` 386 (`upload`, `form`, `reset`, `approve`) | Drive, database | overwrite without a history move; two Drive objects of one name | B87 |
| `keep` 389 | database, marker | says "pinned" during an offload; the folder is offloaded all the same | B88 |
| `unkeep` 392 | database, marker | beside a restore: the folder stays closed until the next ticks | B88 |
| `undo` 1220 (of a rename) | area, database | the daemon's sync fails once, then recovers; `verify` clean | B89 |
| `unregister` 378 | database | nothing wrong seen | |
| `resolve` 1416 (`rewrite_manifest`) | Drive, database | nothing wrong seen | |
| `register` 369 | database, marker | refused as "already a container", which is right | |

**Read in the code, not tried out:** the other actions of `resolve`, `undo` and `hook`, and the six small writes. One of those could lose
something: `notices --ack` also marks a notice as read that arrived a moment after the list was made.
`undo` of an offload or a restore queues a job, so it is safe.

Outside the daemon: `hotswap setup-area` creates the folders of the area and is typed before the daemon first starts.
`hotswap scan-stats` only reads. `hotswap run` uses the commands above.

Every command, the reading ones too, may also write down a clock jump or fall back to dry-run. That was so before.

## Where things are

| | |
|---|---|
| run record | `../experiments/2026-12-20-b83b84-summary.md` |
| raw failures before each fix | `../experiments/2026-12-20-b83-before.txt`, `2026-12-20-b84-before.txt` |
| mutation checks | `../experiments/2026-12-20-b83-mutations.txt`, `2026-12-20-b84-mutations.txt`, `2026-12-20-b83b84-campaign-fix-off.txt` |
| save lost while waiting (B90) | `../experiments/2026-12-20-b84-save-while-waiting.txt` |
| runbook | step 3.3 (when not to type `scan`), step 4.7 (`history-restore` may wait; do not save meanwhile) |
