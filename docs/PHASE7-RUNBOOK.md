# Phase 7 runbook: first run on the real partition

You run every command here. Do the steps in order. Stop at the first thing that differs from "Expect" and follow
[Stop and paste](#stop-and-paste).

The expected outputs come from a rehearsal of this trial with the real CLI and daemon on a throwaway folder, with a local
folder standing in for Drive and the mount check faked. Ids, times and sizes will differ. Nothing here was run on your
partition, your Drive `HotSwap/` folder or your GNOME desktop.

Use two terminals: **A** runs the daemon, **B** is for everything else. Keep both out of `/mnt/hotswap` (a terminal whose
current folder is inside a container makes it "active", and the partition cannot be unmounted).

Last rehearsed on 2026-12-24 (branch `fix-b96-docs`, `python3 -m tests.harness.runbook_rehearsal`): every command of
sections 0 to 4 that does not need the real partition, `sudo`, `pipx` or GNOME, with the outputs below. Transcript:
`docs/experiments/2026-12-24-fix-b96-docs-runbook-rehearsal.txt`.

**Where you are (24 December):** on 20 December you did step 0 (`pipx install --editable .`), wrote the config (dry-run) and
ran `setup-area`; `/mnt/hotswap/Games` holds `hotswap-trial`, `MetroLastLightRedux` and `Watch Dogs 2`. Go on with 2.6 or
wherever you stopped. Before 4.2 read [Other containers before go-live](#other-containers-before-go-live).

**The partition already holds `/mnt/hotswap/_unmanaged`** (your Wine game setup; not managed by hotswap).

- Leave it alone; do not register it, and do not move it into `Games`.
- `setup-area`, the daemon and the checks tolerate it: they neither open nor list it (tested).
- It shares the disk. hotswap looks at the free space of the whole partition, so if `_unmanaged` fills it, the cleaner
  offloads *your containers* to make room, never anything in `_unmanaged`.
- Steps 2.2 and 2.6 unmount the partition. Quit Heroic and every game that runs from `_unmanaged` first, or `umount` says
  `target is busy`.

## 0. Install the two commands

**Does:** installs `hotswap` and `hotswapd` so that they run the code in your repo folder.
**Touches:** `~/.local/bin/hotswap`, `~/.local/bin/hotswapd`, `~/.local/share/pipx/`, build metadata in the repo.

```bash
cd ~/"Documents/GITHUB PROJECTS/hotswap" && git branch --show-current
```

```bash
pipx install --editable .
```

```bash
hotswap --help
```

**Expect:** the first prints `main` (the branch your install runs). pipx reports
that `hotswap` and `hotswapd` are available. The help lists commands including `scan-stats`, `setup-area` and `go-live`.
**Paste back:** all three outputs. **Undo:** `pipx uninstall hotswap`.

It must be `--editable`: `go-live` looks for the systemd unit file next to the code, and you are not installing the unit
yet. Do not switch branches in the repo while the daemon runs.

## 1. Look at your folders with scan-stats

**Does:** counts and sizes the files. Needs no daemon. **Touches:** nothing. **Undo:** nothing to undo.

Replace the placeholders with your paths. Keep the quotes, and write your home as `$HOME` inside them.

```bash
hotswap scan-stats "$HOME/Games/METRO_LAST_LIGHT_REDUX_FOLDER"
```

```bash
hotswap scan-stats "$HOME/Games/ANOTHER_CANDIDATE_FOLDER"
```

**Expect:** the path, `files`, `total size`, `median file size`, `empty files`, `symlinks`, `longest path`, a size
histogram, and as the last line one of:

- `plain mirror is fine`: the folder suits hotswap as it is built.
- `many small files: consider packed mode`: more than 2000 files **and** a median under 1 MB. Packed mode does not
  exist. At the measured 1.1 to 1.4 new files a second, the first upload takes about 25 to 30 minutes per 2000 files
  (extrapolated).

A line saying folders `could not be read` means the figures are incomplete.

A size matters too: a container over 70 GB is refused (`max_container_gb`).

**Paste back:** the whole output for each folder.

## 2. Set up the partition

Your partition: label `Hotswap Storage`, UUID `4b1a7068-40b8-4f7a-b77e-2f0efaeed538`, mounted at `/mnt/hotswap`.

### 2.1 Check what is there

**Touches:** nothing.

```bash
findmnt -o TARGET,SOURCE,UUID,LABEL,OPTIONS /mnt/hotswap
```

```bash
ls -ld /mnt/hotswap && ls -A /mnt/hotswap
```

**Expect:** the UUID and label above; owner `harsh harsh`; `lost+found` and `_unmanaged`, nothing else.
**Paste back:** both outputs.

If you are repeating this after the daemon has run here, hotswap's own entries are also listed: `.hotswap-area-id`, `Games`,
`Projects`, `Files` (step 2.5), `.hotswap-daemon` (the daemon's heartbeat file) and, after a first live restore,
`.hotswap-stage` (an empty folder it downloads into).

### 2.2 Check the mount guard (the `chattr +i` on the empty mount point)

**Does:** unmounts the partition, makes sure the empty folder under it cannot be written, mounts it again.
**Touches:** the mounted state; possibly the immutable flag of the empty folder. Needs sudo.

First quit Heroic and any game running from `/mnt/hotswap/_unmanaged`, and close file windows showing the partition. If
`umount` still says `target is busy`, this names the programs (it only reads); close them and try again. Do not use
`umount -l` or `-f`.

```bash
fuser -vm /mnt/hotswap
```

```bash
sudo umount /mnt/hotswap
```

```bash
lsattr -d /mnt/hotswap
```

**Expect:** an `i` among the flags, for example `----i---------e-------`. If there is **no** `i`, run this, then the
`lsattr` again:

```bash
sudo chattr +i /mnt/hotswap
```

Now prove it:

```bash
sudo touch /mnt/hotswap/must-fail
```

**Expect:** `Operation not permitted`. If it succeeds instead, run `sudo rm /mnt/hotswap/must-fail`, stop and paste.

```bash
sudo mount /mnt/hotswap
```

```bash
findmnt /mnt/hotswap
```

**Expect:** one line with `/mnt/hotswap` again. **Paste back:** the `lsattr`, `touch` and `findmnt` outputs.
**Undo of the guard:** with the partition unmounted, `sudo chattr -i /mnt/hotswap`.

### 2.3 Write the config

**Does:** creates the config in dry-run mode. It refuses to overwrite an existing one.
**Touches:** `~/.config/hotswap/config.toml`.

```bash
mkdir -p ~/.config/hotswap && ( set -C; cat > ~/.config/hotswap/config.toml <<'EOF'
[area]
mount = "/mnt/hotswap"
area_id = "hotswap1"
uuid = "4b1a7068-40b8-4f7a-b77e-2f0efaeed538"
label = "Hotswap Storage"
drive_remote = "gdrive:HotSwap"

[mode]
mode = "dry-run"
EOF
)
```

**Expect:** no output. `cannot overwrite existing file` means a config exists: stop and paste it.
**Undo:** `rm ~/.config/hotswap/config.toml`.

### 2.4 Look at the Drive folder before anything writes to it

**Touches:** nothing.

```bash
rclone lsf gdrive:HotSwap
```

**Expect:** `directory not found`, or nothing. If it lists anything, stop and paste.

### 2.5 setup-area

**Does:** writes the area's identity file and three empty folders, after showing the list and asking.
**Touches:** `/mnt/hotswap/.hotswap-area-id`, `/mnt/hotswap/Games`, `Projects`, `Files`.

It refuses, writing nothing, if: `area_id` is not set or has odd characters; `/mnt/hotswap` is a symlink, missing or not
a mount point; the UUID differs from the config; an identity file with another id exists; or `Games`, `Projects` or
`Files` exists and is not a plain folder.

```bash
hotswap setup-area
```

**Expect:**

```
hotswap setup-area would create in /mnt/hotswap:
  file   /mnt/hotswap/.hotswap-area-id   (area identity 'hotswap1')
  folder /mnt/hotswap/Games   (collection (each subfolder is one container))
  folder /mnt/hotswap/Projects   (collection (each subfolder is one container))
  folder /mnt/hotswap/Files   (collection in file mode (each file is one container); register it with --mode file)
Nothing else is written. Registering the collections is a separate step (hotswap register --collection).
Create these? [y/N]
```

Type `y`. Then four `created ...` lines. **Do not** do the "register collections" step it mentions.
**Paste back:** the whole output.
**Undo:** `rm /mnt/hotswap/.hotswap-area-id && rmdir /mnt/hotswap/Games /mnt/hotswap/Projects /mnt/hotswap/Files`
(`rmdir` only removes empty folders). If the daemon has run since, stop it and `rm /mnt/hotswap/.hotswap-daemon` too;
after a live restore also `rmdir /mnt/hotswap/.hotswap-stage`. Leave `_unmanaged` and `lost+found`.

### 2.6 Check that the daemon notices an unmounted partition

**Touches:** hotswap's own database and logs under `~/.local/share/hotswap` and `~/.local/state/hotswap`.
Heroic and the games must still be closed (see 2.2).

```bash
sudo umount /mnt/hotswap
```

In terminal **A**:

```bash
hotswapd 2>&1 | tee -ai ~/hotswapd-trial.log
```

In terminal **B**:

```bash
hotswap status
```

**Expect:** `daemon AREA_UNMOUNTED  mode dry-run (dry-run)` and
`[urgent] AREA_UNMOUNTED: /mnt/hotswap is not a mount point ... Nothing is scanned, synced or deleted.`
**Paste back:** the status output.

Press `Ctrl+C` in terminal A, then:

```bash
sudo mount /mnt/hotswap
```

Start the daemon again in terminal A (same command as above) and run `hotswap status` in B.
**Expect:** `daemon READY  mode dry-run (dry-run)`. Leave the daemon running.

**You will now see** a new file, `/mnt/hotswap/.hotswap-daemon` (`ls -A /mnt/hotswap`). It is the daemon's heartbeat: which
database is working on this area, rewritten every few seconds, also in dry-run. It is not held open, it is never uploaded,
and it stays after `Ctrl+C`. Leave it alone. It stops a second daemon with a **different** config database: that one
exits with `another hotswap daemon is using the area ...`, naming the first one's database and pid. If you see that,
stop the other daemon and wait 3 minutes. Restarting the same daemon needs no wait.

**Undo:** `Ctrl+C` stops the daemon.

## 3. First trial in dry-run: one tiny throwaway container

### 3.1 Make the folder and the dummy launcher

**Does:** a folder with four small files, and a launcher like an installer would write.
**Touches:** `/mnt/hotswap/Games/hotswap-trial/`, `~/.local/share/applications/hotswap-trial-dummy.desktop`.

```bash
mkdir /mnt/hotswap/Games/hotswap-trial && printf '#!/bin/sh\necho hotswap trial\nsleep 5\n' > /mnt/hotswap/Games/hotswap-trial/start.sh && chmod +x /mnt/hotswap/Games/hotswap-trial/start.sh && for n in 1 2 3; do echo "hotswap trial file $n" > /mnt/hotswap/Games/hotswap-trial/file$n.txt; done
```

```bash
mkdir -p ~/.local/share/applications && printf '[Desktop Entry]\nType=Application\nName=Hotswap Trial Dummy\nExec=/mnt/hotswap/Games/hotswap-trial/start.sh\nPath=/mnt/hotswap/Games/hotswap-trial\nTerminal=true\n' > ~/.local/share/applications/hotswap-trial-dummy.desktop
```

**Expect:** no output. **Undo:** `rm -r /mnt/hotswap/Games/hotswap-trial ~/.local/share/applications/hotswap-trial-dummy.desktop`.

### 3.2 Register it (this folder only)

**Does:** starts managing this one folder. **Touches:** adds `.hotswap-id` inside it; the database.

```bash
hotswap preflight /mnt/hotswap/Games/hotswap-trial
```

**Expect:** `"ok": true`, `"errors": []`, `"file_count": 4`.

```bash
hotswap register /mnt/hotswap/Games/hotswap-trial
```

**Expect:** JSON with `"name": "hotswap-trial"`, `"state": "LOCAL"`, `"files": {"NEW": 5}` (the fifth is `.hotswap-id`).
**Paste back:** both. **Undo:** `hotswap unregister hotswap-trial`.

```bash
hotswap list
```

**Expect:** one line, `LOCAL ... None/hotswap-trial` (`None` means it is in no collection). Nothing else, unless you registered
`MetroLastLightRedux` and `Watch Dogs 2` on 20 December: then those two lines too (`LOCAL ... None/MetroLastLightRedux`,
`LOCAL ... None/Watch Dogs 2`), and in 3.3 `scan` says `"containers": 3`.

### 3.3 Scan and sync

**Does:** uploads the files. **Touches:** Drive, new files only under `HotSwap/hotswap1/`. Nothing local is deleted.

```bash
hotswap scan
```

**Expect:** `"containers": 1`, `"new_containers": []`, `"blocked": []`.

You can type it at any time: if the daemon is at work, the command waits for it and then runs (B85, D79). The `hotswap sync`
below scans by itself, so you never need `scan` again.

```bash
hotswap sync hotswap-trial
```

**Expect:** `"uploaded": 5`, `"errors": []`, `"manifest_written": true`. If the daemon already synced it on its own
(after 10 quiet minutes), `uploaded` is 0 and `manifest_written` is `false`, which is fine.

The command can take a little longer than the upload itself: if the daemon is syncing at that moment, it waits for the
daemon to finish and then runs (B82, D74). That is normal; leave it. You can look with `hotswap status` in a second
terminal meanwhile. Only if it ends with `[busy]` after an hour, stop and paste. The same goes for `scan`, `register`,
`unregister`, `keep`, `unkeep`, `undo`, `resolve`, `rebuild` and `hook upload` (D79). If you press Ctrl-C
or close the terminal while such a command still waits, it is taken back and nothing is done. If it had already started, it runs
to its end, and `hotswap log` shows it (D84).

```bash
rclone lsf -R --files-only gdrive:HotSwap/hotswap1
```

**Expect** exactly six files under `_containers/hotswap-trial--<8 characters>/`: `.hotswap-id`,
`.hotswap-manifest.json`, `file1.txt`, `file2.txt`, `file3.txt`, `start.sh`. There should be no `.history` and no
`_state` folder yet.

```bash
ls -A /mnt/hotswap/Games/hotswap-trial && hotswap status
```

**Expect:** all five files still there, mode still `dry-run`. A notice offering to adopt the dummy launcher is normal.
**Paste back:** all outputs of 3.3.
**Undo:** `hotswap unregister hotswap-trial`; remove the Drive folder in the Drive web page if you want it gone.

### 3.4 The dry-run offload (required before go-live)

A folder changed in the last **6 hours** (`activity.recent_change_minutes`, integrity campaign D44) is refused as
`[active]`. For this trial you do not wait: `--trial` skips that quiet window, and only that. It works in dry-run, and
in live mode only for the container named `hotswap-trial`. It never skips the in-use check.

**Does:** writes down what an offload would delete. **Touches:** the log only.

```bash
hotswap offload hotswap-trial --force --trial
```

`--force` only skips the "unused for 30 days" rule. Without `--trial` this answers `hotswap-trial changed N minutes ago:
nothing is offloaded within 360 minutes of a change (activity.recent_change_minutes)  [active]`.

If any program has a file of the folder open, or runs from it or in it, the answer is `hotswap-trial is in use by
<program> (pid N, fd): close it first ...  [in_use]`. Close it and run the command again. Nothing overrides that check.

**Expect:** `"state": "done"`, `"dry_run": true`, `"files": 4`.

```bash
ls -A /mnt/hotswap/Games/hotswap-trial
```

**Expect:** all files still there. **Paste back:** both. **Undo:** nothing to undo.

## 4. Go-live trial, still only this one container

Check `hotswap list` first: it must show `hotswap-trial` and nothing else, or only other containers that are pinned (below).

### Other containers before go-live

`go-live` makes offloads real for **every** registered container, not only for `hotswap-trial`: from then on the cleaner may
offload any of them when the partition runs low. If `hotswap list` shows `MetroLastLightRedux` or `Watch Dogs 2` (or any
other), pin each one first, so that nothing offloads it during the trial:

```bash
hotswap keep MetroLastLightRedux && hotswap keep "Watch Dogs 2" && hotswap list
```

**Expect:** `"pinned": true` twice, and both lines of the list end with `[pinned]`. A pinned container is still scanned and synced, but
never offloaded (not by the cleaner, quotas, `make-room` or a typed `offload`). **Undo:** `hotswap unkeep <name>`.
If you would rather take them out of hotswap for the trial, `hotswap unregister <name>` does that and leaves every local file
(and the Drive copy) where it is.

Do not edit the config between 3.4 and 4.2; `go-live` then asks for a new dry-run.

### 4.1 See that GNOME finds the launcher now

Press the **Super** key and type `hotswap trial`. **Expect:** "Hotswap Trial Dummy". Press `Esc`; do not leave it
running.

### 4.2 Pre-flight, then go live

**Does:** `--check` only reports. `go-live` makes offloads and restores real.
**Touches:** `--check` nothing; `go-live` changes the `mode` line in the config and stores a record.

```bash
hotswap go-live --check
```

**Expect:** ten lines, each starting `ok` (config, mode, area, mountpoint guard, remote, database, journal, attention,
dry-run, unit file), then ``ready: `hotswap go-live` would switch to live``. Any `FAIL`: stop and paste.

```bash
hotswap go-live
```

**Expect:** `hotswap is now LIVE.`, a list of what changes, and `To go back at once: hotswap go-live --revoke`.
**Paste back:** both. **Undo:** `hotswap go-live --revoke`.

### 4.3 Adopt the dummy launcher

**Does:** lets hotswap move the launcher away while the container is offloaded. An adopted launcher is only ever moved
("parked"), never deleted. **Touches:** adds two `X-Hotswap-` lines to the launcher.

```bash
hotswap hook adopt ~/.local/share/applications/hotswap-trial-dummy.desktop
```

**Expect:** `"container": "hotswap-trial"`, `"on_offload": "park"`. If it says `dry_run`, go-live did not happen: stop.
**Paste back:** it. **Undo:** `hotswap unregister hotswap-trial` while still live gives the launcher back unchanged.

### 4.4 Offload

**Does:** checks every file on Drive by MD5, then deletes the local copies and locks the folder; parks the launcher.
**Touches:** deletes `file1.txt`, `file2.txt`, `file3.txt`, `start.sh` locally; moves the launcher to
`~/.local/share/hotswap/parked/`.

```bash
hotswap offload hotswap-trial --force --trial
```

`--trial` is accepted live for `hotswap-trial` only (any other container: `[trial_only]`).

**Expect:** `"state": "done"`, `"cancelled": []`, `"summary": "4 of 4 file(s) removed locally, ... bytes freed"`.

```bash
hotswap list; stat -c '%a' /mnt/hotswap/Games/hotswap-trial; ls ~/.local/share/applications/hotswap-trial-dummy.desktop; ls ~/.local/share/hotswap/parked/*/
```

**Expect:** `OFFLOADED`; `0` (locked); `No such file or directory` for the launcher; the launcher listed in `parked`.

```bash
hotswap log --limit 5
```

**Paste back:** all outputs. **Undo:** the restore in 4.6.

### 4.5 GNOME search while offloaded

Press **Super**, type `hotswap trial`. **Expect:** no "Hotswap Trial Dummy" (give it a few seconds). Tell Claude what you
saw. Not verified in advance: how quickly GNOME drops it.

### 4.6 Restore

**Does:** downloads the files, checks them, puts them back, unlocks, returns the launcher.
**Touches:** the container folder and the launcher.

```bash
hotswap restore hotswap-trial
```

**Expect:** `"state": "done"`, `"files": 4`, `"lost": []`, `"conflicts": []`.

```bash
cat /mnt/hotswap/Games/hotswap-trial/file*.txt; ls ~/.local/share/applications/hotswap-trial-dummy.desktop
```

**Expect:** the three lines `hotswap trial file 1`, `2`, `3`; the launcher path (it is back).
**Paste back:** both.

Press **Super**, type `hotswap trial`. **Expect:** the entry is back. Open it: a terminal shows `hotswap trial` for five
seconds. Let it close.

### 4.6b Optional: verify (read-only)

**Does:** re-hashes every local file of the container and compares it with the recorded hash, the live Drive MD5 and
the manifest. **Writes nothing** (no state, no Drive change).
**Touches:** nothing (reads the container folder and lists the Drive folder).

```bash
hotswap verify hotswap-trial; echo "exit $?"
```

**Expect:** `ok   hotswap-trial: OK 5` (the four files and the `.hotswap-id` marker), then `all verified: OK 5`, then
`exit 0`. Any `MISMATCH`, `MISSING`, `EXTRA` or `UNREADABLE` line, or `exit 4`, means stop and paste it. A
`PENDING_REPAIR` line is no problem: hotswap finishes an interrupted write of its own by itself (D76).
`hotswap verify --all` does the same for every container (it reads every byte of the area: it can take long).
**Paste back:** the output.

### 4.7 Try the rollback tools

**History** (old versions of files that were overwritten). Change a file, upload, bring the old one back:

```bash
echo changed > /mnt/hotswap/Games/hotswap-trial/file1.txt && hotswap sync hotswap-trial
```

```bash
hotswap history-list hotswap-trial
```

**Expect:** `"uploaded": 1`, then a version of `file1.txt` (and one of the manifest).

```bash
hotswap history-restore hotswap-trial --path file1.txt --replace-local
```

**Expect:** `"restored": "file1.txt"`, `"replaced_local": true`. `cat` of the file shows `hotswap trial file 1` again.
Without `--replace-local` it refuses to overwrite. If the daemon is syncing at that moment, the command waits for it and then
runs (B84, D78). If the file was saved during that wait, it stops with `[file_changed]` and has changed nothing: look at the
file, and type the command again if you still want the old version (B90, D80). If the file is saved
while the command is already at work, it stops with `[file_changed]` too: your save stays, and the next sync uploads it (B91, D81).
If a program has the file open (a game that keeps its save open), it refuses with `[in_use]`, names the program and changes
nothing: close the program and type it again (B96, D85). If the program opens the file while the command is already at work,
your file is kept the same way as a save (`[in_use]`, "Your file was kept"). Only if it ends with `[busy]` after an hour,
stop and paste. **Leaves behind:** the old versions stay in Drive `.history/` (30 days).
If the date was wrong while some versions were written, `history-restore` without `--version` refuses with
`version_order` and lists the versions in the order they were written; run it again with `--version <name>` (D69).

**Undo** (reverses one log entry). Try it on something harmless:

```bash
hotswap keep hotswap-trial && hotswap log --limit 3
```

Take the number at the start of the `pin` line and use it in place of `NUMBER`:

```bash
hotswap undo NUMBER
```

**Expect:** `"summary": "undo of #NUMBER: unpinned"`. The undo of an offload entry is a restore. **Leaves behind:** both
entries in the log.

**Paste back:** all outputs of 4.7.

### 4.8 Unregister, then go back to dry-run

Do these in this order. Unregister must happen **while live**, or the launcher keeps its `X-Hotswap-` lines.
The container must show `LOCAL` in `hotswap list`.

```bash
hotswap unregister hotswap-trial
```

**Expect:** `"unmarked": "hotswap-trial"`, `"delete_from_drive": false`.
**Leaves behind:** all local files (without `.hotswap-id`), the launcher without the `X-Hotswap-` lines, and the whole
Drive copy with its history.

```bash
grep -c X-Hotswap ~/.local/share/applications/hotswap-trial-dummy.desktop
```

**Expect:** `0`.

```bash
hotswap go-live --revoke
```

**Expect:** `mode is now dry-run` and `config: [mode] mode = "dry-run"`.

```bash
hotswap status && rclone lsf -R --files-only gdrive:HotSwap/hotswap1
```

**Expect:** `mode dry-run`; the six container files, plus `.history/...` entries and `_state/state.db`. An `[info]` line about
the trial's offload may still be listed; it is only information.
**Paste back:** all outputs.

### 4.9 Clean up the trial (when Claude has seen the outputs)

```bash
rm -r /mnt/hotswap/Games/hotswap-trial ~/.local/share/applications/hotswap-trial-dummy.desktop
```

On Drive, leave `HotSwap/` as it is, or move `HotSwap/hotswap1` to the trash in the Drive web page **only if** it holds
nothing but this trial. Then press `Ctrl+C` in terminal A.

## Stop and paste

Stop, run nothing further, and paste these if: any output differs from "Expect"; a line says `[urgent]`, `FAIL`,
`ATTENTION`, `LOST`, `conflict` or a Python traceback; a file is missing that should be there; `hotswap list` shows a
container you did not register.

If hotswap is live at that moment, run this first. It is always safe and stops further deleting:

```bash
hotswap go-live --revoke
```

If the daemon is not running, open `~/.config/hotswap/config.toml` and set `mode = "dry-run"`.

**If the daemon was killed in the middle of an offload and now runs in dry-run**, there is nothing to repair by hand (B70,
D71): the daemon finishes the interrupted manifest write by itself at its next start, or within seconds of Drive answering.
Until then `restore` may say `manifest_missing` and `go-live` may say `unfinished Drive operation(s)`. If either is still
there a minute after `hotswap status` says `READY` and Drive is reachable, stop and paste.

**"... cannot be offloaded (missing on Drive ...)"** (`drive_missing`): an offload of a partly offloaded container found
that Drive no longer has one of its files. The local copy is still there, inside the locked folder. Restore the container;
the file is uploaded again at the next sync (D72).

There are two clock notices. Check the laptop's date for either.

**"the system clock jumped forward ... without that time having passed"**: the extra days are not counted as idle time,
as the age of Drive history or towards the delete grace, so nothing needs doing. If the date is wrong, correct it.

**"the daemon cannot tell whether the date is right"** (after a reboot): automatic offloads stay paused, and so do the
Drive history purge and the delete grace (a second, quieter notice says so). If the date is wrong, correct it first.
Then, and only when the date is right, run:

```bash
hotswap resolve --action clock-ok
```

Without it the pause also ends by itself after 24 hours of running, whether or not the date is right.

Then paste:

```bash
hotswap status; hotswap list; hotswap log --limit 30
```

```bash
tail -n 60 ~/hotswapd-trial.log
```

Also paste the command you ran and everything it printed. Do not delete or move any file to "fix" it, and do not unlock a
folder with `chmod`.

## What you must NOT do yet

1. Do not register any other folder until the trial is over. `MetroLastLightRedux` and `Watch Dogs 2` are already in
   `/mnt/hotswap/Games`: keep them pinned while hotswap is live (see [Other containers before go-live](#other-containers-before-go-live)).
2. Do not register `/mnt/hotswap/_unmanaged` or anything in it, and do not run `hotswap register --collection` on `Games`,
   `Projects` or `Files`: every folder you put there later would be managed without asking.
3. Do not install the systemd unit and do not run `loginctl enable-linger` (phase 8).
4. Do not change settings in the config while live.
5. Do not run `make-room`.
6. Do not unmount the partition while a command is running.
7. Do not switch branches in the repo while the daemon is running.
8. Do not point Heroic or any real launcher at hotswap. (Games running from `_unmanaged` as they do today are fine.)
