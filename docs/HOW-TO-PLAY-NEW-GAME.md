# How to install and play a new game

Written 2026-12-28. hotswap is **live** since then: an offload really deletes the local copy once Drive holds a checked one.

## The idea in one paragraph

Games you are not playing can live on Google Drive instead of your disk. hotswap keeps a checked copy of each registered game
on Drive, and when the disk runs low it removes the local copy of a game you have not played for 30 days. Bringing it back
(`hotswap restore`) downloads it and checks every file. Your **saves are never touched**: they are not inside the game
folder (see "Where your saves are" below), and hotswap only ever offloads the game folder.

hotswap's daemon runs as a systemd user service (since 2026-12-29): it starts at boot, before you log in (linger is on),
and restarts itself if it crashes. You do not need a terminal for it.

```bash
systemctl --user status hotswapd       # is it running?
hotswap status                          # what is it doing?
journalctl --user -u hotswapd -n 50     # its log
systemctl --user restart hotswapd       # only when no offload or restore is running (hotswap jobs)
systemctl --user disable --now hotswapd # stop it and keep it from starting at boot
```

At boot it waits up to 2 minutes for `/mnt/hotswap` to be mounted (a local drop-in:
`~/.config/systemd/user/hotswapd.service.d/wait-for-area.conf`). After every reboot it pauses *automatic* offloads until you
check the date and run `hotswap resolve --action clock-ok` (or for 24 hours); offloading and restoring by hand still work.

The daemon runs the code in the repo folder (`pipx install --editable`): do not switch branches there while it runs.

## A Steam game (bought on Steam, played through Heroic or Steam)

Heroic 3.0 installs Steam games into Steam's own folder, `~/.local/share/Steam/steamapps/common/<Game>`, on your home
partition. hotswap's area is the other partition, `/mnt/hotswap`. One command moves the game over and leaves a link
behind, so Heroic and Steam still find it where they expect it:

1. Install the game in Heroic as usual. Wait until it is fully installed.
2. Start it once and quit (so the first-run setup is done).
3. Find its Steam app id:

   ```bash
   hotswap steam list
   ```

   Each line shows the app id, where the game is (`steam` = not yet moved, `hotswap` = moved) and the name.
4. Move it:

   ```bash
   hotswap steam add <appid>
   ```

   It copies the game into `/mnt/hotswap/Games/<Game>`, checks every file against the original, puts a link in Steam's
   folder, registers the game with hotswap, uploads it to Drive and checks the upload. It stops without changing anything
   if the game is running, still downloading or updating, or does not fit.
5. Start the game in Heroic again to see that it still works.
6. Then delete the original copy (it was kept to be safe):

   ```bash
   hotswap steam add <appid> --delete-original
   ```

The game is now managed. Play it in Heroic as before.

## An Epic or GOG game in Heroic

Heroic already installs these straight into `/mnt/hotswap/Games/<Game>`. Just register it once it is installed and has
been started once:

```bash
hotswap preflight "/mnt/hotswap/Games/<Game>"
hotswap register "/mnt/hotswap/Games/<Game>"
hotswap sync "<Game>"
hotswap verify "<Game>"
```

Do **not** do this for Watch Dogs 2.

## Playing a game that was offloaded

MetroLastLightRedux is offloaded since 2026-12-29 (20.48 GB freed). To play it again: `hotswap restore MetroLastLightRedux`.

Heroic cannot bring a game back by itself (it checks that the game's files exist before it runs anything). So:

```bash
hotswap restore "<Game>"
```

Wait until it says `"state": "done"`, then play in Heroic. `hotswap list` shows every game and whether it is `LOCAL` or
`OFFLOADED`.

## Making room by hand

```bash
hotswap offload "<Game>" --force
```

`--force` skips the "not played for 30 days" rule. It still refuses a game that is running, or that changed in the last
6 hours (for example one you just installed or played). It first checks every file on Drive.

## Updates, verifying and uninstalling

- **Update** a game only while it is `LOCAL`. An update of an offloaded game fails (the folder is locked); restore it first.
  To avoid surprises, set Steam games to update only when you launch them, and Heroic's auto-update off (it is off now).
- **Verify files** in Heroic or Steam works while the game is `LOCAL`.
- **Uninstall** a Steam game moved by hotswap: first move it back, then uninstall it in Heroic:

  ```bash
  hotswap steam remove <appid>
  ```

  For an Epic/GOG game: `hotswap unregister "<Game>"`, then uninstall in Heroic. The Drive copy stays until you remove it.

## Where your saves are

| Game came from | Saves and settings | Touched by hotswap? |
| --- | --- | --- |
| Steam, played through Heroic or Steam | `~/.local/share/Steam/steamapps/compatdata/<appid>/pfx/...` (home partition), plus Steam Cloud if the game uses it | never |
| Epic / GOG in Heroic | the game's prefix in `/mnt/hotswap/_unmanaged/Prefixes/...`, plus Epic/GOG cloud saves | never (but `_unmanaged` is not backed up to Drive either) |
| A game that saves inside its own folder (rare) | inside `/mnt/hotswap/Games/<Game>` | uploaded with the game and brought back on restore |

## If something looks wrong

Stop, run nothing else, and keep the terminal output. `hotswap go-live --revoke` is always safe: it stops all further
deleting. Then `hotswap status; hotswap list; hotswap log --limit 30`.
