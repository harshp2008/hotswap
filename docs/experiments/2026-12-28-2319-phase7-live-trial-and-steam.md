# Experiment: Phase 7 live trial on the real partition, and Steam/Heroic onboarding

- **Date:** 2026-12-28   **Time:** 23:18 to about 00:30 IST
- **Laptop:** `harsh`, HP Laptop 15-fd1xxx, Intel Core Ultra 7 155H, 22 GiB RAM, Ubuntu 24.04.5, kernel 7.0.0-56-generic,
  Python 3.12.3, rclone 1.60.1
- **Branch:** `steam-onboard` (from `main` at `aafbefd`). **Revert commit:** `aafbefd` (last `main` before this run).
- **Real area:** `/mnt/hotswap` (`/dev/nvme0n1p3`, UUID `4b1a7068-...d538`, label `Hotswap Storage`), 91.11 GiB, 35.08 GiB free.
- **Real Drive:** `gdrive:HotSwap/hotswap1`. Drive: 5 TiB, 4.702 TiB free.

## State found before anything was run

- Config `~/.config/hotswap/config.toml` in `dry-run`. Daemon not running (last heartbeat 2026-12-23 00:55).
- Runbook steps 0 to 3.4 had been done on 2026-12-20: `hotswap-trial` registered and dry-run offloaded (oplog #2), and
  `MetroLastLightRedux` registered (oplog #3, 57 files, 20 480 782 247 bytes) and uploaded (20.48 GB on 2026-12-20).
- `Games/` holds `hotswap-trial`, `MetroLastLightRedux` and `Watch Dogs 2` (not registered; not touched by this run).
- No collection registered.
- Steam (client running) and Heroic 3.0 beta (running from `_unmanaged/Apps/Heroic`) both open; not stopped.
- Steam library: only `~/.local/share/Steam` (home partition, 47 GiB free). Installed: Pacify (967050, 5.56 GiB), Proton
  Experimental, Steam Linux Runtime 4.0, Steamworks redistributables. None of the five new purchases is installed yet.

## Phase 7 live trial (exact outputs, abridged)

| Step | Command | Result |
| --- | --- | --- |
| daemon | `hotswapd` | `daemon READY mode dry-run`; clock hold notice: clock went from 2026-12-23 00:55:43 to 2026-12-28 23:19:15 across a reboot |
| date check | `date -u` vs HTTP `Date` of google.com and cloudflare.com | all `Mon, 28 Dec 2026 17:49:27 GMT`; `timedatectl`: synchronized, NTP active |
| clear hold | `hotswap resolve --action clock-ok` | `"confirmed": true` |
| verify Metro | `hotswap verify MetroLastLightRedux` | `ok MetroLastLightRedux: OK 57`, `all verified: OK 57`, exit 0 |
| pre-flight | `hotswap go-live --check` | 10 x `ok`, `ready`, exit 0 |
| go live | `hotswap go-live` | `hotswap is now LIVE.` |
| adopt | `hotswap hook adopt .../hotswap-trial-dummy.desktop` | `"on_offload": "park"` |
| offload | `hotswap offload hotswap-trial --force --trial` | `"state": "done"`, `"cancelled": []`, `4 of 4 file(s) removed locally, 100 bytes freed`; `list`: `OFFLOADED`; folder mode `0`; launcher parked |
| restore | `hotswap restore hotswap-trial` | `"state": "done"`, `"files": 4`, `"lost": []`, `"conflicts": []`; three file lines back; launcher back |
| verify | `hotswap verify hotswap-trial` | `OK 5`, exit 0 |
| unregister | `hotswap unregister hotswap-trial` | `"unmarked": "hotswap-trial"`, `"delete_from_drive": false`; `grep -c X-Hotswap` = 0 |

After: `hotswap list` shows only `MetroLastLightRedux` (LOCAL); mode stays **live**. Drive holds the six trial files, the
`_state/state.db` backup and one `.history` copy of it. Not run: runbook 4.7 (history-restore, undo) and 4.9 (removing the
trial folder and launcher), and `go-live --revoke`: hotswap is left live so the owner can start using it.

Metro is protected from an automatic offload for now by the policy itself: it was idle 8.0 days (needs 30) and the cleaner
starts below 6 GiB free (35 GiB free).

## Steam and Heroic findings (read only, nothing of theirs changed)

- Heroic 3.0's Steam support is a bundled Steam client, `aurelia` 0.5.8 (`~/.config/heroic/aurelia`). It installs into the
  Steam library (`steam_library_path` = `~/.steam/steam` = `~/.local/share/Steam`): Pacify is at
  `steamapps/common/Pacify`, listed in `~/.config/heroic/steam_store/installed.json`.
- Its launch of Pacify (log `aurelia/logs/1798038739888-da50134c`): Steam Linux Runtime 4 entry point, GE-Proton,
  `STEAM_COMPAT_DATA_PATH=.../steamapps/compatdata/967050`, CWD the game folder. The stages run in this order:
  ResolveGame, ..., ResolveDllProviders (reads the .exe), ..., **Preflight (Game Executable Existence, Working Directory)**,
  ApplyLinuxRuntime, **UserLaunchOptions**, ApplyLaunchScript, SpawnProcess. So a `hotswap run ... %command%` launch option
  cannot restore an offloaded game: the existence check comes first. Restore by hand before playing.
- Pacify's saves are in `compatdata/967050/pfx/drive_c/users/steamuser/AppData/Local/Pacify/Saved/SaveGames/` (home
  partition) and in Steam Cloud (Heroic's cloud sync state `ok`). Heroic's per-game `winePrefix`
  (`_unmanaged/Prefixes/shared`) was not used for this Steam game.
- Steam Runtime 4 container: a command run through `_v2-entry-point` listed `/mnt/hotswap/Games/MetroLastLightRedux` through
  a symlink from `/tmp/w11c-sandbox.jbWWnQ/game`, and listed `/mnt/hotswap/Games`. So a game folder that is a symlink into
  the area is readable inside the runtime.
- Epic/GOG games: `defaultInstallPath` = `/mnt/hotswap/Games`; prefixes in `/mnt/hotswap/_unmanaged/Prefixes`.
- Ubisoft Connect in this Heroic build: a launcher preset that installs the official Ubisoft Connect into its own prefix
  (already installed here: `preset-ubisoft-connect`, prefix `_unmanaged/Prefixes/Ubisoft Connect`), a "scan games" dialog
  that adds games found in such a launcher prefix ("Launches via Ubisoft Connect"), and an `isUbisoftManaged` flag for
  Epic games that need Ubisoft Connect. There is no Ubisoft store runner (no login, library or download inside Heroic).

## New code

`hotswap steam add|remove|list` (`hotswap/steam.py`): see `docs/HOW-TO-PLAY-NEW-GAME.md`. Tests: `tests/test_steam.py`
(17, sandbox only: fake Steam library, fake area, fake Drive), including saves in a fake `compatdata` unchanged through
add, offload and restore. Full-suite records: `docs/experiments/*steam-onboard-final-*.md`.

## Not verified (needs a real game and the owner)

- Steam client and aurelia behaviour with a symlinked game folder during an update, a "verify files" and an uninstall.
- What Heroic shows for an offloaded (locked) Steam game, and whether the Steam client marks it "update required".
- The real save test with Pacify (steps in the report).

## Bugs

None found in hotswap during the live trial. The full-suite guard `real_home_untouched` fails any test when the real
daemon is running (it writes `~/.local/share/hotswap/state.db-wal`): the daemon was stopped for the suite runs. Not a
hotswap bug; noted for whoever runs the suite on this laptop.
