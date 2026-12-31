# hotswap

A background service that keeps a fixed-size storage area on a Linux laptop (games, projects, other big folders) backed by Google Drive. When the area runs low on space it offloads whole idle folders to Drive, and it brings them back when you launch one or ask for it. Every automatic change is written down before it happens, and a local file is deleted only after Drive is proven to hold an identical copy, so a crash, a killed process or a network drop never loses a file.

**State (31 Dec 2026): live on the owner's laptop since 28 Dec** (`/mnt/hotswap`, real Drive, mode `live`, `hotswapd` as a
systemd user unit), running from the branch `steam-onboard`. `main` has the B96 fix and the cleanup but not `hotswap steam`;
this branch has both, plus the B100 and B101 fixes. **Read the trust report first:**
[docs/experiments/2026-12-30-2030-trust-check.md](docs/experiments/2026-12-30-2030-trust-check.md) (31 Dec: safe for,
not safe yet for, before restoring the Windows archive, measured speeds). New games: [docs/HOW-TO-PLAY-NEW-GAME.md](docs/HOW-TO-PLAY-NEW-GAME.md). There is no GUI yet.
See [docs/STATUS.md](docs/STATUS.md).

## What works today

- `hotswapd`, the daemon: owns all state (SQLite, WAL, `synchronous=FULL`), a write-ahead journal with a state machine, crash recovery, and every Drive write (through `rclone`).
- `hotswap`, the command line, talking to the daemon over a Unix socket: register containers, offload, restore, pin (`keep`), `run` (the launch wrapper: restores a container if needed, then starts the program), `verify`, `history-restore`, `rebuild`, `resolve`, `notices`, `go-live`, `scan-stats` and more.
- Three modes: `observe`, `dry-run` and `live`. `live` can only be switched on with `hotswap go-live`.
- Drive history: every overwrite or removal on Drive first moves the old copy aside, with limits by age and size, and the newest version is never purged. `history-restore --replace-local` brings an older version back over the local file, and refuses while a program has that file open.
- Clock safety: forward and backward clock jumps are detected and taken off idle time; an unclear jump holds automatic offloads.
- Desktop entries and onboarding/offboarding hooks for games and apps that live in the area.
- `hotswap steam add|remove|list`: moves a game that Steam or Heroic's Steam support installed into the area (checked copy, symlink back), registers, syncs and verifies it; and the reverse.

**Test evidence (31 Dec, this branch):** a data-loss campaign of 21 cases on the real Drive (killed uploads and downloads, `kill -9` of the daemon, power cut, sleep, rate limit and quota errors, disk full, two daemons, writes and moves during an offload, clock jumps, a changed Drive copy, a corrupt download, a 3 GiB file, 1000 small files, the transfer cap): none lost data; it found B101. Full suite on the final code: 2289 results, 2270 passed, 0 failed, 18 skipped, 1 B99 error. Before that, on the code of `main` after PR #2 and PR #3 (30 Dec 2026) the full suite ran 2259 tests: 2241 passed, 0 failed, 18 skipped, plus 1 teardown error when the live daemon writes during the run (B99). A random campaign of 2000 runs x 60 steps had 0 failures and 40 of 40 real daemon kills recovered on 24 Dec, before the cleanup; neither was rerun since. The tests use a fake Drive and a fake area with fault injection; one gated test uses a throwaway folder on the real Drive. 100 bugs found so far, 95 fixed, 5 open ([docs/BUGS.md](docs/BUGS.md)). The 5 MB/s transfer cap now holds only while a program runs in the area (B100, on the branch `hotswap-trust-check`).

## Not built yet

- Phases 9 to 12: the GUI, the Nautilus extension, the mount view, restic snapshots and the git catalog. (Phase 7, the first real run, passed on 28 Dec; phase 8, the systemd user unit with linger, is installed since 29 Dec.)
- The quarantine for containers that hold irreplaceable data (designed, decision D57).
- Packed mode for trees of many small files (only measured).

## Requirements

- Linux with Python 3.12 or newer. No Python dependencies at run time; `pytest` for the tests.
- `rclone` with a Google Drive remote (tested on rclone 1.60.1; another version may skip other file names, see B35).
- An ext4 area (an image file or a partition) that hotswap alone manages.

## Install (development)

```bash
git clone https://github.com/harshp2008/hotswap.git
cd hotswap
pipx install --editable .
hotswap --help
```

`--editable` makes `hotswap` and `hotswapd` run the code of this folder, so do not switch branches while the daemon runs.

The packaged systemd unit (`packaging/systemd/hotswapd.service`) and `hotswap setup-area` are steps you run yourself; the runbook walks through them in order.

## Run the tests

```bash
scripts/run_suite.sh suite
```

Everything the tests create lives under `/tmp/hotswap-sandbox.*` and is removed afterwards; the real area is only read, by `scripts/check_real_area_untouched.sh`. `scripts/record_experiment.py` writes the run's record, with the machine it ran on, into `docs/experiments/`. `python3 -m tests.harness.runbook_rehearsal` runs every command of the runbook against a throwaway area.

## Layout

| Path | What it holds |
| --- | --- |
| `hotswap/` | The package: daemon, API, journal, policy, offload/restore, recovery, history, hooks, CLI (file by file: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)) |
| `tests/` | The suite, plus `tests/harness/` (fake Drive, fake area, fault injection, campaign, probes) |
| `scripts/` | Suite runner, experiment recorder, transfer measurement, safety checks for the real area and home |
| `packaging/` | systemd unit and the `hotswap-before-launch` helper |
| `docs/` | Design, status, decisions, bugs, runbook; one report per work run in `docs/reports/`; experiment records in `docs/experiments/` (index: [docs/experiments/README.md](docs/experiments/README.md)). Start at [docs/README.md](docs/README.md) |

## License

MIT, see [LICENSE](LICENSE).
