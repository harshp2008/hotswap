# hotswap

A background service that keeps a fixed-size storage area on a Linux laptop (games, projects, other big folders) backed by Google Drive. When the area runs low on space it offloads whole idle folders to Drive, and it brings them back when you launch one or ask for it. Every automatic change is written down before it happens, and a local file is deleted only after Drive is proven to hold an identical copy, so a crash, a killed process or a network drop never loses a file.

**State (28 Dec 2026): live on the real partition.** The Phase 7 trial (offload, restore, verify, unregister of a throwaway container) passed on `/mnt/hotswap` with the real Drive. New games: [docs/HOW-TO-PLAY-NEW-GAME.md](docs/HOW-TO-PLAY-NEW-GAME.md). There is no GUI yet. See [docs/STATUS.md](docs/STATUS.md).

## What works today

- `hotswapd`, the daemon: owns all state (SQLite, WAL, `synchronous=FULL`), a write-ahead journal with a state machine, crash recovery, and every Drive write (through `rclone`).
- `hotswap`, the command line, talking to the daemon over a Unix socket: register containers, offload, restore, pin (`keep`), `run` (the launch wrapper: restores a container if needed, then starts the program), `verify`, `history-restore`, `rebuild`, `resolve`, `notices`, `go-live`, `scan-stats` and more.
- Three modes: `observe`, `dry-run` and `live`. `live` can only be switched on with `hotswap go-live`.
- Drive history: every overwrite or removal on Drive first moves the old copy aside, with limits by age and size, and the newest version is never purged.
- Clock safety: forward and backward clock jumps are detected and taken off idle time; an unclear jump holds automatic offloads.
- Desktop entries and onboarding/offboarding hooks for games and apps that live in the area.
- `hotswap steam add|remove|list`: moves a game that Steam or Heroic's Steam support installed into the area (checked copy, symlink back), registers, syncs and verifies it; and the reverse.

**Test evidence:** the last full suite ran 2234 tests twice with 0 failures (18 skipped), and a random campaign of 2000 runs x 60 steps on the final code had 0 failures, with 40 of 40 real daemon kills recovered (20 Dec 2026). The tests use a fake Drive and a fake area with fault injection; one gated test uses a throwaway folder on the real Drive. 97 bugs found so far, 93 fixed, 4 open ([docs/BUGS.md](docs/BUGS.md)).

## Not built yet

- Phases 9 to 12 (phase 8, the systemd user unit with linger, is installed on this laptop since 2026-12-29): the GUI, the Nautilus extension, the mount view, restic snapshots and the git catalog.
- The quarantine for containers that hold irreplaceable data (designed, decision D57).
- Packed mode for trees of many small files (only measured).

## Requirements

- Linux with Python 3.12 or newer. No Python dependencies at run time; `pytest` for the tests.
- `rclone` with a Google Drive remote (tested on rclone 1.60.1; another version may skip other file names, see B35).
- An ext4 area (an image file or a partition) that hotswap alone manages.

## Install (development)

```bash
pipx install --editable .
hotswap --help
```

The packaged systemd unit (`packaging/systemd/hotswapd.service`) and `hotswap setup-area` are steps you run yourself; the runbook walks through them in order.

## Run the tests

```bash
scripts/run_suite.sh suite
```

Everything the tests create lives under `/tmp/hotswap-sandbox.*` and is removed afterwards; the real area is only read, by `scripts/check_real_area_untouched.sh`. `scripts/record_experiment.py` writes the run's record into `docs/experiments/`.

## Layout

| Path | What it holds |
| --- | --- |
| `hotswap/` | The package: daemon, API, journal, policy, offload/restore, recovery, history, hooks, CLI |
| `tests/` | The suite, plus `tests/harness/` (fake Drive, fake area, fault injection, campaign, probes) |
| `scripts/` | Suite runner, experiment recorder, transfer measurement, safety checks for the real area and home |
| `packaging/` | systemd unit and the `hotswap-before-launch` helper |
| `docs/` | Design, status, decisions, bugs, runbook, one report per work run, and experiment records. Start at [docs/README.md](docs/README.md) |

## License

MIT, see [LICENSE](LICENSE).
