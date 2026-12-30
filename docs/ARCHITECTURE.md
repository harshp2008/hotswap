# Architecture: where the code is

What the system must do, and why, is in [DESIGN.md](DESIGN.md). This page says which file does what. Keep it current when a
module is added, moved or split.

## The shape

```
hotswap (cli.py, launch.py)
      |  JSON lines over a Unix socket (api.py)
hotswapd (daemon.py)
      |
Service (service*.py)            the only writer of state and of Drive
      |-- engines:  offload.py, restore.py, sync.py, recovery.py, rebuild.py, verify.py, catalog.py, hooks.py
      |-- rules:    policy.py (pure), journal.py (state machine), clockguard.py, golive.py
      |-- outside:  history.py -> rclone.py (Drive);  scan.py, safepath.py, lock.py, area.py (disk);  db.py (SQLite)
```

`context.py` hands the shared objects to every engine. The command line never opens the database, touches Drive or changes a
lock; it only asks the daemon (except `scan-stats` and `setup-area`, which need no daemon).

## The package, `hotswap/`

### Processes and the socket

| file | what |
| --- | --- |
| `cli.py` | the `hotswap` command |
| `launch.py` | `hotswap run`: restore if needed, then start the program |
| `api.py` | the control socket: server and client |
| `daemon.py` | the `hotswapd` process: locks, recovery, threads |

### The service

`Service` is one object written in several files. Each file holds one group of methods as a mixin class.

| file | what |
| --- | --- |
| `service.py` | start, dispatch, the policy's view, and `_turn`, the lock every writing command takes |
| `service_containers.py` | commands about containers (status, list, register, pin, offload, restore, sync, ...) |
| `service_jobs.py` | the job queue, its worker and the job bodies |
| `service_tick.py` | the tick and the daily upkeep |
| `service_history.py` | `log`, `undo`, `history-list`, `history-restore` |
| `service_admin.py` | rebuild, resolve, notices, reload, go-live, doctor |
| `service_common.py` | the `Job` record, shared constants and small helpers |

`SYNC_WAIT_S` and `CLIENT_LOOK_S` stay in `service.py`, next to `_turn`, which reads them (tests patch them there).

### Moving data

| file | what |
| --- | --- |
| `offload.py` | upload what is missing, prove Drive has it, then delete locally |
| `restore.py` | fetch to a stage folder, verify, move into place |
| `sync.py` | upload changes and the manifest; pass on the user's own deletions |
| `recovery.py` | run first at every start: finish or cancel what a stop left open |
| `rebuild.py` | recreate the database from the area and the Drive manifests |
| `verify.py` | read-only integrity check |
| `history.py` | every Drive read and write; old versions go to history first |
| `rclone.py` | the `Remote` interface and the rclone implementation |

### Rules and state

| file | what |
| --- | --- |
| `policy.py` | eviction policy, a pure function |
| `journal.py` | file state machine and write-ahead journal |
| `db.py` | SQLite schema and access |
| `oplog.py` | the readable operation log with undo recipes |
| `catalog.py` | collections and containers: register, unregister, pin, moves |
| `clockguard.py` | clock jumps |
| `golive.py` | the go-live check and record |
| `config.py` | the config file |
| `context.py` | the shared objects |
| `events.py` | events to clients, stop and cancel tokens |

### The disk

| file | what |
| --- | --- |
| `scan.py` | walking a container, the registration checks, disk against database |
| `safepath.py` | walking without following symlinks |
| `lock.py` | locking a folder, finding open handles, the one-daemon lock |
| `area.py` | is the area mounted and ours |
| `heartbeat.py` | a second daemon with another database must not use the area |
| `scanstats.py` | `scan-stats` |

### Hooks and launchers

| file | what |
| --- | --- |
| `hooks.py` | `HookManager`: state, approval, running, events, reconciler, Drive backup, the `hook` command |
| `hook_form.py` | `form.json`: checks and generated scripts |
| `hook_desktop.py` | `.desktop` text |
| `hook_artifacts.py` | desktop entries, bin links and adopted launchers (a mixin of `HookManager`) |

### Small ones

`errors.py` (exceptions with stable codes), `faults.py` (crash points for tests), `util.py` (hashing, atomic writes, clock).

## Outside the package

| path | what |
| --- | --- |
| `tests/` | the suite; most files are named after the run or bug they cover |
| `tests/harness/` | fake Drive and area, sandbox, fault injection, campaign, probes, mutation cases (`mutations_*.json`), runbook rehearsal |
| `scripts/` | suite runner and recorder, read-only checks of the real area and home, transfer measurement, Drive test cleanup |
| `packaging/` | the systemd unit and `hotswap-before-launch` |

`mutations_*.json` quote source lines word for word and name the file they are in: after moving code, update their `file`
values.

## Build and test

```bash
pipx install --editable .       # hotswap and hotswapd run this folder's code
scripts/run_suite.sh suite      # the whole suite, in a sandbox, with a record in docs/experiments/
```

There is no build step and no run-time dependency.
