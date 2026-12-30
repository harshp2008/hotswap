# Report: phases 5, 6 and 5b

Date: 2026-12-07. Branch `phase5-6-5b` (not pushed). Starting point: `main` = `review-fixes` at `0d6e74a`
(revert target: `git reset --hard 0d6e74a` on this branch, or `git checkout main`).

**Nothing failed and nothing stopped early.** Three things did go wrong on the way, all mistakes in my own tests or test
tooling and none in crash-safety or delete-verification code (details under "Honest account"). The rule "stop after two
failed attempts on crash-safety code" was never triggered.

## Test counts (exact)

| Run | Record | Run | Passed | Failed | Skipped |
|---|---|---|---|---|---|
| Stage 0, `main` after the merge | `../experiments/2026-12-07-0034-stage0-main-merge.md` | 398 | 397 | 0 | 1 |
| Stage 1, phase 5 | `../experiments/2026-12-07-0045-stage1-phase5.md` | 430 | 429 | 0 | 1 |
| Final, all stages | `../experiments/2026-12-07-0141-phase5-6-5b-final.md` | 485 | 472 | 0 | 13 |

The 13 skips are: the single-seed replay test (needs `HOTSWAP_RANDOM_SEED`) and the 12 tests of `tests/test_real_drive.py`,
which only run when `HOTSWAP_REAL_DRIVE_BASE` names a `HotSwap-TEST-<timestamp>` folder. Those 12 passed against the real
Drive in three runs (see Stage 2). Real area `/mnt/hotswap` and the real home (launchers, `~/.local/bin`, hotswap
folders): unchanged before and after every stage and around the final run.

## What was built

### Stage 0: merge and scope
`review-fixes` merged into `main` locally (no push), suite green. Scope of the three phases written to
`../experiments/2026-12-07-scope-phase5-6-5b.md`.

### Stage 1 / phase 5: launch wrapper and locking edge cases (commit `13f5d56`)
- `hotswap run <container|path> -- <command>` (`hotswap/launch.py`): resolves a path inside a container, refuses when
  the area is not mounted, asks the daemon to restore if needed (retrying up to three times), shows progress through a
  desktop notifier, then `exec`s the command. Exit codes are distinct for each failure.
- Pretend-game tests with a real child process holding a file or its cwd: offload refused while it runs, a direct launch of
  a locked container fails cleanly, `run` restores then starts, two launches queue.
- Pin tests through the CLI, CLI coverage of every subcommand (`tests/test_pins_cli.py`), packaging tests.
- `packaging/systemd/hotswapd.service` (generated, **not installed**) and `packaging/bin/hotswap-before-launch`.
- B23 fixed (a config pin left a marker that outlived it).

### Stage 2 / phase 6: real Drive (commit `4c91be9`)
Details and every number are in `../experiments/2026-12-07-0139-stage2-real-drive.md`. One throwaway folder
(`HotSwap-TEST-20261207-004613`), 25 MB uploaded, removed with a verified listing. The model agreed with real Drive on
copy/verify/download, the server-side history move, restore, the refusal to delete a file whose Drive copy changed,
interrupted upload (nothing under the final name), duplicate-name refusal, odd and case-variant names, and Google-native
documents. It disagreed twice: **B24** (control characters in names are rewritten by Drive) and **B25** (`lsjson --stat`
silently returns one of several objects with the same name). Both are fixed with regression tests.

### Stage 3 / phase 5b: hooks, desktop entries, bin links (commit `b7be4ff`)
`hotswap/hooks.py` and its wiring, following the December 7 design:
- Scripts live outside containers (`~/.local/share/hotswap/hooks/<cid>/{onboard.sh,offboard.sh,form.json}`), with a copy
  on Drive under `.meta/<cid>/`. A container never contains a script.
- The form generates plain bash (`set -euo pipefail`, no markers); "Reset to generated" restores form mode.
- Approval by SHA-256: form-saved scripts are approved automatically, a hand-edited script is skipped with a notice until
  `hotswap hook approve`, and a change after approval blocks it again. The bytes that run are a private copy of the bytes
  that were hashed.
- Scripts run as the user with a minimal environment (`HOTSWAP_EVENT`, `_REASON`, `_CONTAINER_ID`/`_NAME`/`_PATH`,
  `_DRY_RUN`, a socket path so `hotswap hook ...` inside a script reaches the daemon), a time limit with process-group kill, and logged
  output. A nonzero exit or a timeout is a notice only; it never blocks an offload or a restore.
- onboard runs after register and after a verified, unlocked restore; offboard runs before lock and offload and on
  unregister.
- `hotswap hook desktop-entry|bin-link ensure|remove` are idempotent, never overwrite or remove what hotswap did not
  create, and are recorded in the database, so removal never needs a file inside a locked container. After an offboard
  the daemon removes anything still recorded as present, whatever the script did.
- `on_offload`: `remove` (default), `park` (moved aside, same bytes back later), `restore_on_launch` (the entry stays and
  goes through `hotswap run`). Entries marked `X-Hotswap-Edited=true` are parked, never deleted.
- Reconciler (after crash recovery and on ticks): launcher exists iff the container is local and hooks are enabled;
  failures retry with a growing delay. The adoption watcher only queues an offer; `hook adopt` marks an installer-made
  launcher so it follows the container.
- `hotswap rebuild` restores scripts from `.meta` (never over local files; custom scripts need approval again).
- Tests use a throwaway `HOME`, `XDG_*` and runtime dir (`tests/conftest.py`) and fingerprint the real home before and after.
- Bugs found by the new tests: **B26** (a stale parked copy stayed behind) and **B27** (an adopted launcher never came
  back after restore). Decision **D28**: automatic hook runs happen only in live mode.

## Bugs (all in `docs/BUGS.md`)
B23 pin marker, B24 control-character names, B25 duplicate names in `stat`, B26 stale parked copy, B27 adopted launcher not
restored. Total logged: 27.

## Honest account of what went wrong on the way
1. A real-Drive test looked for a file inside a container the daemon had (correctly) locked; the code was right and the test
   was wrong.
2. My own test isolation (throwaway `HOME`/`XDG_*`) hid rclone's config from the real-Drive tests; fixed by pointing
   `RCLONE_CONFIG` at the real file by path (rclone reads it; it is never copied or printed).
3. Re-running in the same Drive folder contaminated two tests with leftovers of the first run (one even produced a
   misleading "killed upload" observation, which I caught and re-measured cleanly). Every sub-folder now has a per-run id.
Also: the real-Drive module was not re-run as a single pass after those test fixes (to spare the owner's quota); it passed
as 10 + 2 + 1 tests over three runs and the code under test did not change in between.

## Things skipped, and why
- **Rate limits** on the real Drive were not provoked: that means hammering the owner's quota. Only the real error texts
  are classified by a unit test.
- **Power loss** cannot be tested from userspace; `SIGKILL` keeps the page cache.
- **Heroic**: not installed on purpose, so its four open behaviours stay unverified.
- **`hotswap go-live`** (phase 11) is the owner's decision and was not built. The loader still refuses `live` without the
  record.
- **The unit file and any desktop entry were never installed**; nothing touched the real `~/.local/share/applications`,
  `~/.local/bin` or systemd.
- Large-scale performance (tens of thousands of files) was not tried.

## What needs you (sudo or your decision)
1. Install the service (steps are in the comments of `packaging/systemd/hotswapd.service`): copy the unit to
   `~/.config/systemd/user/`, `systemctl --user daemon-reload`, `systemctl --user enable --now hotswapd`, and, only so it
   runs without a login session, `sudo loginctl enable-linger $USER` (the one sudo line).
2. `hotswap` and `hotswapd` must be on the PATH of the service (`~/.local/bin`); hook scripts call `hotswap`.
3. Empty the Drive trash by hand if you want the purged `HotSwap-TEST-20261207-004613` folder gone for good (the daemon
   never empties the trash).
4. Decide on `go-live` (phase 11). **Until then the mode is never `live`, so no hook runs automatically** (D28); you can
   try them with `hotswap hook run <container> onboard`, which previews with `HOTSWAP_DRY_RUN=1` and writes nothing.
5. Performance decision, see below.

## Still only modelled (not proven)
- Power loss and fsync behaviour.
- The real Drive under rate limiting, partial outages and eventual-consistency delays (only error-text classification and
  the fake's behaviour).
- Heroic's pre-launch hook behaviour and a real desktop launcher menu: the `.desktop` files are generated and parsed by
  tests, but no desktop environment ever displayed them.
- `go-live` and anything that happens in live mode against the real area.
- Hook behaviour under a real systemd user service (the hook runner is tested with real processes and a real `hotswap` CLI
  shim, but not under systemd).

## Recommendations
- **Performance:** one rclone process per file costs about 8 s to upload and 6 s to download a small file (a four-file
  container took 101 s to sync). Batch with `--files-from` and one recursive listing per container before real games.
- Add `--contimeout`/`--timeout` to the default rclone arguments: a dead proxy took 82 s to report `Offline` from `stat`.
