# Report: phase 6b (batching, offline detection, go-live)

Date: 2026-12-07. Branch `phase6b`, not pushed. Starting point `105e580` (`main`; to revert, `git checkout main`).

**No test fails and no stage stopped early.** `go-live` was not run on your real area. Nothing weakens verify-before-delete
or the journal ordering.

## Test counts (exact)

| run | record | run | passed | failed | skipped |
|---|---|---|---|---|---|
| Stage 0, `main` | `../experiments/2026-12-07-0210-phase6b-stage0-main.md` | 485 | 472 | 0 | 13 |
| Final suite, `6ba69bf` | `../experiments/2026-12-07-0259-phase6b-final.md` | 592 | 576 | 0 | 16 |
| Real Drive, full module | `../experiments/2026-12-07-0335-phase6b-real-drive.md` | 15 | 15 | 0 | 0 |

The 16 skips are the single-seed replay test and the 15 real-Drive tests. Real area and home were unchanged.

## What changed

**Batching (`e02d40f`).** One `rclone copy --files-from-raw` per batch (4 transfers, 8 checkers) and one recursive listing
to verify, with a result per file in the journal and database. Uploads use `--immutable`. An offload now verifies every
planned file against Drive before it deletes the first one, and still re-checks each file just before its unlink.

**Offline detection (`be3e9f0`).** A reachability probe bounded to 10 s, time limits on every rclone call, and a watchdog
for hung calls. Offline jobs wait; they are not failed.

**go-live (`7cad136`, `6ba69bf`).** `hotswap go-live`, `--check`, `--revoke`. Live needs both `mode = "live"` and a record
bound to this area and Drive folder (D33). Hooks run by themselves only in live mode (tested in all three modes). Revoke,
or a reload to dry-run, stops a running offload before its next file.

## Timings, 200 small files

| step | before (per file, extrapolated from 10) | after |
|---|---|---|
| upload and verify | about 2150 s | 175 s |
| download and verify | about 1340 s | 123 s |

Offload of the 200 files took 67 s. Dead proxy: the probe answers in 0.04 s to 8 s (before: 15 s, and 82 s for `stat`).

## Bugs and decisions

- B28: file names inside rclone's error text could change the error class.
- B29: the probe's own retry flags were overridden.
- B30: no network with an expired token looked like a broken login.
- B31: reloading to dry-run did not stop a running offload.
- D29 to D33 are in `DECISIONS.md`.

My own mistake: the real-Drive tests ran batches with 1 transfer instead of 4, so the first timings looked three times too
slow. Fixed in `6a7be0f`.

## Still only modelled or untested

- Real rate limits, daily quota, eventual consistency, and a real network outage (a dead proxy and a killed rclone stood in).
- Batches of large files, and resuming a large upload.
- `go-live` on the real partition; the systemd service; hooks under systemd; Heroic; `chattr +i`; power loss.

## Limits to know about

- Offload hashes each file twice.
- Cancel and revoke do not interrupt an rclone batch that is already transferring.
- Waiting jobs live in memory: a daemon restart forgets them.
- The 5 MB/s bandwidth limit always applies (`bwlimit_idle` is unused; older than this phase).
- If revoke interrupts an offload, a launcher the offboard hook removed stays removed while in dry-run.

## Going live (your steps, none done)

1. In `~/.config/hotswap/config.toml`, under `[area]`: `area_id` of your choice, `uuid = "4b1a7068-40b8-4f7a-b77e-2f0efaeed538"`,
   and optionally `label = "Hotswap Storage"` (both read from the mounted partition today).
2. `pipx install .`, `hotswap setup-area`, then install the unit as its header comment describes.
3. Register a collection, then `hotswap offload <container>` in dry-run and read the plan.
4. `hotswap go-live --check`, then `hotswap go-live`. To go back: `hotswap go-live --revoke`.
