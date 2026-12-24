# Cloud hot-swap storage: design

Dec 6, 2026 · @Harsh Patel

## Goal and scope

An 80 GB area on the laptop holds games, projects and other folders, backed by the 5 TB Google Drive. When the area runs short of space, the system offloads whole idle containers to Drive, and it brings them back when you launch or ask. Every automatic change is logged before it happens, so a crash or a network drop never loses a file.

**What it must do**

- Keep everything it touches inside one ext4 image file, so a bug cannot reach the main disk.
- Offload and restore automatically: low space triggers offload, a launch or a click triggers restore.
- Delete a local file only after Drive is proven to hold an identical copy.
- Write down each automatic action before doing it and mark it done after, so intended deletions can be told apart from deletions you made.
- Show state in the file manager (local, offloaded, restoring) and offer Restore, Offload and Keep in the right-click menu.
- Be running before you log in.

**What it deliberately does not do (version 1)**

- No open-on-demand download. A game or project is either fully local or locked. Hold-and-fetch on open needs a root service using fanotify, which is a later phase.
- No placeholder stub files. A stub on a plain folder can be read, overwritten and then synced as if it were real data, and no kernel filter exists here to stop that.
- No sync to a second computer. Drive is a store for this one laptop.
- No handling of Wine or Proton prefixes, caches or build output. Prefixes hold saves, the registry and symlinks, so they stay outside the area.
- No encryption beyond what Google Drive does. An rclone crypt layer is possible later and costs MD5 verification on Drive (hash checks would then run against local manifests).
- It does not install games. Heroic and Ubisoft Connect install into the area as they do anywhere else.

**Environment**

| Item | Value |
| --- | --- |
| Machine | Main laptop, Ubuntu 24.04, kernel 6.8, Nautilus 46, user harsh |
| Drive remote | `gdrive:` (rclone), 5 TB |
| Area size | 80 GB, adjustable only by creating a new image |
| Largest allowed container | 70 GB, so one container always fits with room to restore |
| Network | Home internet, speed not yet measured (see Build plan, step 0) |

**Decisions already made**

| Decision | Reason |
| --- | --- |
| Sync model with a write-ahead journal, not a pure cache mount | Local files stay ordinary files; every delete is traceable |
| The unit is a container (a whole game or a whole project), never a folder | A game or project is useless with one folder missing |
| Containers never nest | A damaged inner container would break the outer one anyway |
| One idle threshold, 30 days, in the config file | Simple to predict and to change |
| Nothing is offloaded if no container has been idle 30 days; you are told instead | A low disk never silently breaks something used last week |
| Lock plus launch wrapper, no stubs | Fails cleanly instead of reading or overwriting empty files |
| Service starts at boot, before login | It is already waiting when you log in |

## Architecture

One background service owns all state and all Drive writes; everything else asks it. The service keeps a database of what exists, uses rclone only to move and verify bytes, and changes local files only after writing its intent down.

&#91;embedded content: architecture · one daemon, rclone, Drive\]

Clients only ask; the daemon alone writes locally and to Drive, and records its intent before acting.

| Part | What it is | Where it lives |
| --- | --- | --- |
| Area image | 80 GB ext4 file, preallocated, mounted through fstab as a loop device with `nofail,noatime` | Image at `/var/lib/hotswap/area.img`, mount at `/mnt/hotswap`, owned by harsh |
| State database | SQLite, WAL mode, `synchronous=FULL`. Holds containers, files, states, the journal and a config snapshot | `~/.local/share/hotswap/state.db`, outside the area on purpose |
| Daemon `hotswapd` | User service that scans, syncs, cleans, restores and answers requests | systemd user unit, started at boot with linger |
| Transfer layer | rclone run as a subprocess: `copyto`, `check`, `md5sum`, `lsjson`. Never `bisync` | Uses the existing `gdrive:` remote |
| CLI `hotswap` | register, status, restore, offload, keep, forget, touch, doctor, dry-run | Talks to the daemon over a Unix socket in `$XDG_RUNTIME_DIR` |
| Launch wrapper | `hotswap run <container> -- <command>`, also called from Heroic's before-launch script | Installed in `~/.local/bin` |
| File-manager layer | Nautilus extension for emblems and the right-click menu | `~/.local/share/nautilus-python/extensions/` |
| Notifier | Desktop notifications, queued while nobody is logged in | Inside the daemon |
| Drive store | `gdrive:hotswap/<name>--<id>/` per container: a `files/` tree plus `manifest.json` | Only the daemon writes here |

**Why rclone bisync is not the engine.** Bisync copies deletions in both directions. Offloading is a local delete, so bisync would delete the Drive copy it was meant to keep. Its safety check, `--max-delete`, is a percentage of files (default 50) and `--force` removes it. The daemon therefore decides every upload, download and delete itself, and rclone only executes single-file transfers and checks.

**Why the database sits outside the area.** The database describes the area. If the image is damaged or unmounted, the record of what should be in it must survive. The daemon also copies the database to `gdrive:hotswap/_state/` every night and after any batch of offloads.

**One writer.** Only the daemon changes the database, the area's contents (apart from your own edits) and the Drive store. A file lock in `$XDG_RUNTIME_DIR` stops a second daemon from starting. The CLI, the wrapper and the Nautilus extension send requests and read status; they never touch Drive or the database directly.

**Three paths through the system**

1. Register: a container is scanned, its manifest written, its files uploaded and verified, and its state becomes SYNCED.
2. Make room: the cleaner picks containers by the rules, logs a plan, re-verifies Drive, deletes local files, then locks the container.
3. Launch or Restore: the wrapper asks the daemon to restore missing files, verifies them, unlocks the container, then starts the program.

**Failure domains**

| What fails | What still works | How it recovers |
| --- | --- | --- |
| No internet | Everything local; offloading pauses; restores wait | Daemon retries with backoff and keeps a queue |
| Drive login expires | Everything local | Loud notification; no offload while auth is broken; `rclone config reconnect gdrive:` |
| Area image damaged | Drive copies of SYNCED containers | `fsck`, or new image plus restore from Drive |
| Database lost | Area files and Drive manifests | `hotswap doctor --rebuild` reads every `manifest.json` on Drive and rescans the area |
| Laptop crash or power loss mid-delete | Journal on disk | Recovery pass at next start finishes or cancels each planned action |
| Daemon bug | Files are ordinary files; deletions are capped and journaled | Stop the service; `hotswap doctor` lists anything unfinished |

## Containers

A container is a whole unit that is useless if any part is missing: one game folder, or one project folder. The cleaner offloads, locks and restores containers, never loose folders. A folder inside a container has no meaning on its own.

**How containers are created**

- Register a collection folder such as `/mnt/hotswap/GITHUB PROJECTS` or `/mnt/hotswap/Games`. Every direct child directory becomes a container, including children created later. One line of setup per collection.
- Register a single folder as one container with `hotswap register --container <path>`.
- A collection can be set to file mode, for example `Archives/`. Then each direct child file is its own container. This is how single large files (disk images, backups) get the same treatment.
- Loose files in a directory-mode collection are ignored and listed as a warning in `hotswap status`.

**Identity.** Each container gets a UUID, stored in the database and in a `.hotswap-id` file at its root. The database also keeps the root directory's inode. A rename is detected from either, so renaming `Uscreen Pro` to `uscreen-pro` keeps its history. This matters because a locked directory can still be renamed by anyone who can write its parent folder.

**No nesting, enforced.** Registration is refused when the path sits inside a container, contains a container, or when a collection root sits inside a container or inside another collection. The same check runs on every scan. A repo cloned into a subfolder of a container is just content of that container. A git worktree or a `.git` file whose `gitdir:` points outside its container is flagged at scan time, because restoring one container would then break another.

**Markers and per-container settings**

| File in the container root | Meaning |
| --- | --- |
| `.hotswap-id` | Written by the system. Do not edit. |
| `.hotswap-keep` | Exempt from offloading. Stays local forever. Still synced to Drive as a backup. |
| `.hotswap-skip` | Not a container. Ignored completely: no sync, no offload, no lock. |
| `.hotswap.toml` | Optional. Extra disposable patterns and extra exclude patterns for this container only. The idle threshold is global and cannot be overridden here. |

**Disposable folders.** Folders that a build recreates are excluded from upload and from the manifest. The cleaner deletes them first when space is needed, without locking the container, because a rebuild brings them back. They are also deleted when their container is offloaded.

| Pattern | Counted as disposable when |
| --- | --- |
| `target/` | A `Cargo.toml` sits next to it |
| `node_modules/` | Always |
| `__pycache__/`, `.gradle/` | Always |
| `.venv/`, `venv/` | A requirements file, `pyproject.toml`, `uv.lock` or `poetry.lock` sits next to it; otherwise a warning is shown at registration and the folder is synced like normal data |

A disposable folder is never deleted while any process has its working directory or an open file inside the container, so a running `cargo build` is safe. Names like `build/` or `dist/` are not on the default list because they can hold real sources; add them in `.hotswap.toml`.

**Checks run at registration** (the preflight; any failure refuses the container)

- Size is at most `max_container_gb` (70 by default) and fits in current free space after any needed offload.
- No device files, sockets, FIFOs, or mount points inside it.
- Symlinks and hardlinks are counted and listed. Drive stores neither, so symlinks are recorded in the manifest and recreated on restore; hardlinked files are stored as separate copies and the extra space is reported.
- File names that differ only by case, names that are not valid UTF-8, and paths deeper than 100 levels are listed, because Drive limits folder depth and rclone must be able to encode every name.
- No duplicate names already exist under the container's Drive folder (a Drive quirk that breaks rclone).

**When a container counts as active.** A container is active, and is never synced mid-change or offloaded, when any of these is true: a process has its working directory, an open file or a memory-mapped file inside it; a file in it changed in the last `settle_minutes` (10 by default); a git lock file such as `.git/index.lock` exists; a restore or sync is in progress. Syncing waits until the container has been quiet for `settle_minutes`. This keeps live `.git` folders from being copied half-written.

## File states and the write-ahead journal

Every file has one state, and every automatic delete or download is written to the journal before it happens and marked done after. A deletion with no journal entry is therefore one you made, and a journal entry with no "done" mark is an interrupted action the next start can finish or cancel.

&#91;embedded content: file states · main path and exits\]

The main path runs left to right; the lower row shows restore, a user delete, and a lost file.

**File states**

| State | Meaning | Local file | Drive copy |
| --- | --- | --- | --- |
| NEW | Seen, not yet uploaded | Present | None |
| DIRTY | Changed since the last verified upload | Present | Older or none |
| SYNCED | Local and Drive proven identical (size and MD5) | Present | Present |
| EVICTING | Delete planned and logged, not yet done | Present until the delete | Present |
| EVICTED | Removed by the cleaner | Absent | Present |
| RESTORING | Download in progress | Partial temp file | Present |
| USER\_DELETED | Missing locally, no journal entry, so you deleted it | Absent | Present until the grace period ends |
| LOST | Drive copy is missing and the local copy is gone | Absent | Absent: data loss, raises an alert |

A file's record also stores size, `mtime_ns`, inode, the local MD5 from the last verification, the Drive MD5, and the time of the last verification.

**Container states** (shown in the file manager)

| State | Rule | Locked |
| --- | --- | --- |
| LOCAL | No file is EVICTED or RESTORING | No |
| PARTIAL | Some files are EVICTED. This is the "broken" container the cleaner eats from first | Yes |
| OFFLOADED | Every non-disposable file is EVICTED | Yes |
| RESTORING | A restore is running | Yes, until it finishes |
| ATTENTION | A file is LOST, a hold is active, auth is broken, or the folder name cannot be stored on Drive (never offloaded until renamed, B42) | Depends |

**The journal.** Two tables in the database. A transaction row records its kind (EVICT, RESTORE, REMOTE\_DELETE), the reason (for example "free space 3.1 GB, need 8 GB"), the rules that chose the container, the planned byte total and its status. One plan row per file records the path, the expected size and MD5, and a status of PLANNED, DONE or CANCELLED. A readable copy of each plan is also written to `~/.local/state/hotswap/plans/<transaction>.json`, so the list of what will be deleted exists on its own before anything is deleted. The database commits with `synchronous=FULL`, which makes each commit survive a power cut.

**Offload transaction, in order**

1. The cleaner chooses a container and a file list by the eviction rules.
2. It writes the transaction and every plan row in one database commit. No file has been touched yet.
3. It takes a systemd delay inhibitor so suspend or shutdown waits for the current batch.
4. It locks the container root (`chmod 000`) and checks that no process has an open file, working directory or mapping inside it. Any hit cancels the transaction and unlocks.
5. For each planned file it re-verifies: size, `mtime_ns` and inode equal the record, the local MD5 is recomputed, and Drive reports the same size and MD5. The stat is read again after hashing. Any difference marks the file DIRTY and removes it from the plan. A planned file that is missing on Drive cancels the whole offload before any delete: a container that was open is opened again and the file uploaded (B80). In a container that was already locked, a file that is missing or differs on Drive does the same, with nothing marked in the lock and an urgent notice that asks for a restore (D72).
6. It deletes files in batches. After each batch it commits DONE for those rows and sets those files to EVICTED.
7. It removes empty subfolders, keeps the locked container root, sets the container to PARTIAL or OFFLOADED, writes the summary to the log and sends a notification.

**Restore transaction, in order**

1. The wrapper or the CLI asks for a container. The daemon computes the missing files and total bytes.
2. If free space is short, it runs the offload rules first (the cleaner makes room before the download starts, never after). If the rules find nothing eligible, nothing is deleted, you are told, and the restore waits.
3. It reserves the bytes in the database so the cleaner cannot take them, then writes RESTORE plan rows.
4. Each file downloads to a temp name beside its final path, is checked against the manifest MD5, flushed to disk and renamed into place.
5. After the last file it applies modes and recreates symlinks from the manifest, then unlocks the container. The unlock is always last.
6. Files already present are re-hashed against the manifest before they are trusted.

**Crash recovery, run first at every start**

| Found on disk | Journal says | Action |
| --- | --- | --- |
| File absent, Drive copy matches | PLANNED | Mark DONE and EVICTED. The crash came between delete and mark |
| File present and still verified | PLANNED | Continue the plan if free space is still below target; otherwise mark CANCELLED |
| File present but changed | PLANNED | Mark DIRTY and CANCELLED. Your edit wins |
| Temp download file | RESTORE PLANNED | Delete the temp file and re-download |
| File absent, state SYNCED | No row | You deleted it: state USER\_DELETED |
| Container root absent | No row | You deleted or moved the whole container: hold, ask |

**An unfinished Drive replace** (`remote_ops` left open by a crash, or by an upload that failed after the old copy went
to history) is compared with what is there now, at the start and at every tick (D67):

| Found | Action |
| --- | --- |
| The old copy was never moved | Cancelled |
| The file is not SYNCED or EVICTED (being synced, deleted by you, lost) | Closed: the sync, delete or restore owns it |
| Drive's live copy has the recorded MD5 | Closed, nothing changes: a later upload finished it |
| No live copy, the history copy has the recorded MD5 | Copied back from history on Drive (adds, never overwrites) |
| Drive lacks the recorded copy, container open | The file is marked DIRTY and the next sync uploads it |
| Drive lacks the recorded copy, container locked | Nothing inside the lock is touched; notice `drive_op_waiting`; handled once the container is restored |

**An unfinished upload.** Before each upload the daemon writes the object's path, MD5 and size to the `uploads` table. If
it is killed after the bytes reach Drive and the file is then renamed or deleted, recovery finds the object by that entry
and, only if its MD5 and size match and nothing else names it, moves it to the Drive history (D70). An object without an
entry is never touched.

**Your own deletions.** A SYNCED file that vanishes with no journal row becomes USER\_DELETED. After `delete_grace_hours` (24 by default) the daemon moves its Drive copy to the Drive trash, which keeps it recoverable. If more than `max_user_delete_pct` (20 by default) of a container, or more than 500 files, vanish within one scan interval, or the whole container root disappears, nothing is propagated. The container goes to ATTENTION and you are asked whether to restore the files from Drive or confirm the deletion. This protects against an accidental `rm -r` the same way rclone's `--max-delete` does. The grace is time that really passed, not the difference of two dates, and it waits while the daemon pauses for the clock (D63, D64; see "Clock jumping forward").

**Drive-side surprises**

- A file missing on Drive while its local copy exists is re-uploaded (state DIRTY).
- A file missing on Drive after it was evicted is LOST. The daemon checks Drive's trash, reports where it found it, and never deletes anything else in that container.
- Before each offload, step 5 asks Drive for the live listing, so a Drive copy deleted from the web is caught before the local copy goes.
- A weekly `rclone check` compares every SYNCED file's size and hash with Drive and reports differences instead of fixing them.

## Eviction policy

One number, `idle_days = 30`, decides who may be offloaded; five rules decide who goes first. The cleaner touches as few containers as possible and may free more space than needed.

**The five rules**

1. **Never touch** a container that is idle for less than 30 days, active right now, marked `.hotswap-keep`, or holding files not yet uploaded and verified.
2. **Already-broken containers go first.** A PARTIAL container is eaten from, largest files first, until it is empty. If several are partial, the one idle longest goes first.
3. **Otherwise start a new container.** Among containers idle 30 days or more, take the one with the most evictable bytes; break a tie with the oldest last activity. Take the next biggest only if the first runs out of evictable bytes.
4. **If no container is idle 30 days, delete nothing.** The system sends a notification: disk low, here are the oldest candidates and their sizes. It waits for you, and `hotswap offload <container> --force` is the only way to go below the threshold.
5. **Restore** downloads only the missing files, re-checks the hash of the files already present, and unlocks the container after the last one is back.

**Step 0, before rule 1.** Disposable folders (`target/`, `node_modules/` and the rest of the list under Containers) are deleted first. No container is locked by this and nothing needs a Drive copy, so it costs nothing to restore except a rebuild.

**What "idle" means.** Idle days = days since the latest of these signals. File access time is not used, because the default `relatime` setting updates it at most once a day and backups or indexers also touch it.

**Integrity campaign update (December 7): what "in use" can and cannot see** (D44 to D47). Before anything is locked or deleted, and again before every delete batch, /proc is read for a process whose working directory, executable, open file or memory mapping is inside the container. A match refuses the offload (`in_use`, naming the process), and nothing overrides that, `--force` included. A program in another mount namespace (Flatpak, a container, a bind mount, the document portal) is matched by device and inode as well as by path. A container changed in the last 6 hours (`recent_change_minutes`) is also left alone. What no check of a running system can see: **a program that read a file into memory and closed it** holds nothing that /proc shows. Neither does a program that used the container only between two one-minute samples and kept nothing open. Also unseen: a working directory below the container root reached through another namespace's path, and processes of other users. Those cases rely on the idle threshold (at least 3 days, default 30), which counts from the last sample that saw the container in use.

| Signal | Source |
| --- | --- |
| Last launch | Launch wrapper and Heroic's before-launch script |
| Last seen active | Process scan every 60 seconds: a process with its working directory, open file or mapping inside the container |
| Last git activity | Newest of `.git/HEAD`, `.git/index`, `.git/logs/HEAD` |
| Last edit | Newest modification time of any non-disposable file |
| Last restore | Finish time of the latest restore, so a container just brought back is not offloaded again |
| Manual touch | `hotswap touch <container>` |
| Registration | Time the container was registered |

If the system clock moves backwards, the cleaner does nothing until it has run once with a sane clock.

**Clock jumping forward** (D51 to D53, D58 to D62). Idle time is measured with the wall clock, so a clock set far ahead would make everything look unused. At each tick, command and job the daemon compares how far the wall clock moved with how far `CLOCK_BOOTTIME` moved, which counts suspend and cannot be set. A long suspend moves both clocks and is real time. More than `clock_jump_hours` (24) of difference is a clock step:

- **Ahead, on the same boot** (it can be told): the difference goes into the `clock_ledger` table (when it was seen, old time, new time, amount, reason) and is taken off the idle time and the quiet window of everything last used before it. So a date 40 days ahead does not make anything 40 days idler, however long it stays wrong. The automatic offloads also pause until the next tick, with an urgent notice.
- **Set back**: entered in the ledger with a minus sign, which cancels what it undoes, so a corrected fault is not subtracted a second time. A step back smaller than `clock_jump_hours` is left out; because of that, a time that was on the clock more than once is read as the later of the two within `clock_jump_hours` as well (D66). What was used while the date was ahead looks just used until the date catches up. That holds offloads back, not uploads: a change dated in the future is uploaded as soon as the file is stable (D77).
- **Cannot be told** (after a reboot, or without `CLOCK_BOOTTIME`): nothing is subtracted and nothing is guessed. Automatic offloads (cleaner, quota offloads, `make-room`, a restore that would need room made, the continuation of a crashed offload) stay paused until `hotswap resolve --action clock-ok`, or until the daemon has run for 24 hours with the clock behaving. Time asleep or switched off hardly counts towards the 24 hours. An urgent notice and `hotswap status` say so. Manual offload keeps working.

**The history purge and the delete grace** (D63, D64) measure ages with the same ledger: a history version's age for `keep_days`, how long ago you deleted a file, how long ago you asked to delete a container's Drive copy. Both also wait in every clock pause, the one-tick pause included, and say so once per pause (`clock_removals`). A purge that met a pause runs as soon as it ends. The ledger only ever makes things younger, so a stamp written while the date was ahead, then corrected, waits until the date has caught up with it.

**What it does not catch:** a wrong date that arrives across a reboot and is then confirmed, by you or by the 24 hours; steps ahead of `clock_jump_hours` or less, which add up (with the default 24 hours of both, such a step can also end the delete grace at once); a wrong date set by the hardware clock while the laptop sleeps, which looks like time asleep.

**When the cleaner runs**

| Trigger | Behaviour |
| --- | --- |
| Free space below `low_free_gb` (6) | Frees space until free space reaches `target_free_gb` (12). The daemon checks every 60 seconds of running time (setting the date does not delay or hurry it, D68), and every 10 seconds while free space is under twice the low mark |
| A restore needs more room than is free | Runs before the download starts and frees the shortfall plus a margin of 2 GB |
| `hotswap make-room 55G` | Frees that much now. Run it before installing a new game, because the installer does not ask the system for space |
| `hotswap offload <container>` | Offloads that one container. Idle and active checks apply unless `--force` is given. The Drive proof is never skipped |

One transaction never plans more than `max_txn_gb` (25) without your confirmation. Until you switch `mode` to `live`, the cleaner runs as a dry run: it logs the plan and deletes nothing.

**Worked example.** Free space has dropped by 2 GB below the target.

| Container | Evictable size | Idle | State |
| --- | --- | --- | --- |
| Metro Last Light Redux | 20 GB | 40 days | LOCAL |
| Uscreen Pro | 3 GB | 60 days | LOCAL |
| Watch Dogs 2 | 50 GB | 20 days | LOCAL |
| spawn-at | 1 GB | 60 days | LOCAL |

Rule 1 removes Watch Dogs 2 (20 days). Rule 3 takes the biggest of the rest: Metro. Metro is locked and its largest files are removed until about 2 GB is free; the other containers stay usable. The next shortage finds Metro PARTIAL, so rule 2 continues with Metro, and so on until it is empty. Restoring Metro later downloads only what was removed, plus a hash check of the remainder.

**Edge cases**

- A container that qualifies but has files not yet verified in Drive is skipped whole, and the next candidate is considered. The skip is logged with the reason.
- A container larger than the free space after eviction cannot be restored. The restore reports how many more GB must be freed and which containers could be offloaded.
- A restore that stalls for 24 hours (for example the laptop was off) stops counting as activity, so the container's idle clock resumes from its earlier value. An abandoned restore therefore does not protect a half-restored container.
- Two cleaner runs never overlap; a request that arrives during a run joins the queue.
- If Drive is unreachable or the Drive login is broken, the cleaner does nothing, because it cannot prove any copy. It raises one notification and checks again every 5 minutes.

## Locking and the launch wrapper

A container with any file removed is locked as a whole, and the only way back in is a restore that finishes. The lock is a permission change on the container's root folder, not a stub file, so no program can read or overwrite a file that is not really there.

**The lock.** The daemon records the root folder's mode and sets it to `0000`. For a file-mode container it does the same to the file. Programs running as you then get "permission denied" on any path inside. The container stays visible in its parent folder, so the file manager can show its emblem. The lock is protection against accidents, not a vault: you own the folder and can `chmod` it yourself, and root ignores it.

**The lock is enforced by comparison, not trust.** Every scan checks that PARTIAL, OFFLOADED and RESTORING containers are still `0000` and puts the lock back if something changed it. A LOCAL container found at `0000` with no running transaction is a leftover from a crash; the daemon verifies it and unlocks it.

**What happens when something touches a locked container**

| Action | Result |
| --- | --- |
| Open it in Files, `cd` into it, `ls` it | Permission denied. The emblem and the right-click menu offer Restore |
| Launch the game or open the project directly | Fails at the first file with a permission error. Nothing is read half-loaded and nothing is overwritten |
| Search indexer, thumbnailer, antivirus, backup tool | Permission denied, so none of them triggers a download |
| Move it to another folder, copy it | Refused, because moving a folder to a new parent needs write permission on the folder itself |
| Rename it within the same parent | Allowed. The database follows it by inode and by `.hotswap-id`, so the container is not lost |
| Move it to Trash or delete it | Refused. `hotswap forget <container>` does it deliberately: the Drive copy goes to the Drive trash after you confirm |
| Heroic updates the game | Fails. Restore first. After an update the container shows DIRTY and syncs again when quiet |

**The launch wrapper.** `hotswap run <container> -- <command>` does five things:

1. Checks the network in 10 seconds. If Drive cannot be reached and files are missing, it says so and exits at once instead of hanging the launcher.
2. Asks the daemon to restore the container, which may offload another one first (rule 4 can refuse; then it tells you and exits).
3. Shows a desktop notification that updates every 5 seconds with GB done and GB left.
4. Waits, up to `restore_wait_minutes` (60). Past that it stops waiting and the restore continues in the background.
5. Records the launch time, unlocks (the daemon does this), and starts the command with the environment unchanged.

Two launches that both need space are queued; the second waits for the first restore to finish.

**Heroic integration.** Heroic has a per-game setting for a script to run before launch (game settings, Advanced). It would call `~/.local/bin/hotswap-before-launch`, which finds the container from the game's install folder and calls `hotswap run`. Four facts are not yet verified and are tested first with Metro as the pilot:

- Does Heroic run the script at all? One user report says it did not for them.
- Does Heroic wait for the script to finish before starting the game?
- Which environment variables does the script receive (a proposal added `HEROIC_APP_NAME` and related names; whether it was merged is not confirmed)?
- Does Heroic treat an unreadable install folder as a broken install and offer to repair or remove it?

**Flatpak or not.** The Flatpak build of Heroic runs the script inside its sandbox. Reaching the `hotswap` command on the host needs `flatpak-spawn --host`, which in turn needs a broad talk permission, and the game folder needs an explicit `--filesystem` grant. The plan is to use the `.deb` build of Heroic for this setup, or to test the Flatpak first and accept the permission only if it works.

**If the hook cannot wait.** Each game gets a launcher entry whose command is `hotswap run <container> -- <open the heroic:// launch link>`, and you start the game from that entry instead of from Heroic's Play button. The `heroic://launch` link form is used by existing shortcut tools; its exact shape is checked on the installed version. The lock still prevents a bad launch if you press Play anyway.

**Projects.** Projects need no wrapper. `hotswap open <name>` restores the project and opens it in Files, and `hotswap run <name> -- code .` restores and then opens an editor. The Nautilus menu has Restore for every locked container. A container of any kind that you open while locked simply fails with a clear error, never a partial read.

## Sync, offline and crash safety

Local work never waits for Drive. The daemon keeps Drive up to date in the background, and anything it cannot prove, it does not delete.

**The sync loop**

1. Scan every `scan_interval` (5 minutes): a stat walk of each container, skipping disposable folders. It compares size, `mtime_ns` and inode with the database, and marks files NEW, DIRTY or USER\_DELETED. A non-recursive watch on collection roots notices new containers at once.
2. A container with changes waits until it has been quiet for `settle_minutes` (10) and has no active process.
3. Changed files upload one at a time with rclone (`copyto`), using the settings under Config. After each file the Drive MD5 and size are compared with the local MD5. If the file's stat changed during the upload, it stays DIRTY.
4. When every file is verified, the container's `manifest.json` is written to Drive under a temporary name and renamed. It lists every file with path, size, mode, `mtime_ns`, MD5, type and symlink target, plus a generation number.
5. Files become SYNCED only after both steps. A container is evictable only when all of its files are SYNCED.

An upload that is interrupted starts that file again; the file stays DIRTY until it completes. Overwritten files replace their Drive object. A Drive object is removed only by moving it to the Drive trash.

**The area must be the real area.** If the image fails to mount, `/mnt/hotswap` is an empty folder on the main disk, and a scan of it would show every file as deleted. Three guards prevent that. The daemon refuses to scan unless `/mnt/hotswap` is a mount point backed by the expected loop file. The image root holds `.hotswap-area-id`, which must match the database. And the empty mount point is made immutable (`chattr +i`, one sudo command) so nothing can be written there while the image is unmounted. When a guard fails, the daemon enters AREA\_UNMOUNTED: it sends one notification and does nothing else.

**One daemon per area** (D49, D50). A lock file beside the database stops a second daemon on the same database. A daemon with another database is stopped by a heartbeat on the area itself, `/mnt/hotswap/.hotswap-daemon`: database path, pid, hostname and time, rewritten at every tick and every 20 seconds by a thread. Nothing is held open, so unmounting works. A daemon refuses to start while another database's heartbeat is under 3 minutes old, and every offload reads it again before its first delete and before each later batch. Observe mode writes none. Two daemons started in the same instant can both pass the start check; the per-batch read narrows that window but does not close it.

**A manifest deleted on Drive by hand** (D54). A restore that finds no manifest flags the container `manifest_missing` and refuses. `hotswap resolve <container> --action rewrite_manifest` writes it again from the database, only in live mode and only when the database accounts for what is in the Drive folder, and checks the written object against Drive's MD5. Files that really are gone are marked LOST by the next restore. It never runs by itself.

**Offline and degraded behaviour**

| Situation | What happens |
| --- | --- |
| No internet | Scans and local work continue. Uploads queue. The cleaner is disabled, since it cannot prove any copy. A restore fails within 10 seconds with a clear message |
| Connection drops mid-upload | rclone retries (3 retries, 10 low-level retries). Then the file stays DIRTY with the error recorded, and the daemon backs off 1, 2, 4 minutes up to 30 |
| Connection drops mid-restore | Finished files stay. The container stays locked. The restore resumes by itself when the network returns, and a notification says when it ends |
| Drive login broken | One loud notification. No uploads, no offload. Local work continues. Fix: `rclone config reconnect gdrive:` |
| Upload limit reached (about 750 GiB per day, not documented) | `--drive-stop-on-upload-limit` stops uploads. Files stay DIRTY and retry after the day rolls over. Offloading continues only for files already SYNCED |
| Rate limit errors | rclone's pacer slows down. The daemon halves `tpslimit` for an hour |
| Many small files | Drive handles about 2 files per second, so 100,000 files take hours. This is why disposable folders are excluded |
| Main disk nearly full | Warning below 10 GB free. The area is preallocated, so it is unaffected |
| Suspend or resume | A delay inhibitor holds suspend while a batch finishes. On resume the daemon rechecks the network and the mount before doing anything |
| Laptop on battery under 20 percent | Optional setting `pause_below_battery_pct`: uploads pause, restores for a launch still run |
| Clock jumps backwards | Cleaner pauses until a normal clock reading is seen |
| Clock jumps forward by more than `clock_jump_hours` | The jump is taken off idle times, history ages and delete graces; automatic offloads, the history purge and the grace pause until the next tick; if it cannot be told from real time, they pause until `hotswap resolve --action clock-ok` or 24 running hours (see above) |

**Invariants** (a test must break each one on purpose to show the system holds)

1. The intent is committed to disk before any automatic delete.
2. A local file is deleted only when its local MD5 and the live Drive MD5 match.
3. A DONE mark is written only after the file is gone.
4. A restored file appears under its final name only after its hash matches.
5. A container is unlocked only after the last file is verified.
6. Only one daemon runs and only it writes to Drive (a lock beside the database, and the area heartbeat for a different database).
7. Every Drive removal goes to the Drive trash, never a permanent delete.
8. Every transaction records why it ran and which rule chose each container.

**Logs.** `~/.local/state/hotswap/hotswap.log` holds one JSON line per event. `hotswap log --since 1d` prints it readable. Plans and summaries are kept 90 days.

## Startup at boot, before login

The daemon starts with the machine and is already running, with its recovery pass finished, when the login screen appears. The mechanism is a systemd user service plus "linger": `loginctl enable-linger harsh` makes systemd start your user manager at boot and keep it running after you log out. It is one sudo command and is stored as an empty file in `/var/lib/systemd/linger/`.

**Why a user service and not a system service.** The daemon needs your rclone config, your database, your D-Bus session for notifications and your file ownership. A user unit with linger has all of these. A system service would run as root or need `User=harsh` and would lose desktop notifications.

**The unit** (`~/.config/systemd/user/hotswapd.service`)

```ini
[Unit]
Description=Hot-swap storage daemon
OnFailure=hotswap-notify-failure.service

[Service]
Type=notify
ExecStart=%h/.local/bin/hotswapd
Restart=on-failure
RestartSec=5
WatchdogSec=120
TimeoutStopSec=90
Nice=10
IOSchedulingClass=idle
CPUWeight=20

[Install]
WantedBy=default.target
```

The unit has no dependency on the network. A user manager cannot see the system's `network-online.target` without a bridge unit, and the daemon is built to start offline anyway. `Type=notify` means the daemon reports ready only after its recovery pass finishes, so `systemctl --user status` tells the truth.

**Boot sequence**

1. systemd mounts `/mnt/hotswap` from `/etc/fstab` as a loop device. The option `nofail` lets boot continue if the image is missing. ext4 replays its own journal at mount.
2. Because of linger, systemd starts the user manager for harsh and then `hotswapd.service`.
3. The daemon checks the area: mount point, backing file, `.hotswap-area-id`. A failure puts it in AREA\_UNMOUNTED and it stops there.
4. Recovery pass: it reads the journal and finishes or cancels every unfinished transaction (see File states). Steps that need Drive wait for step 6.
5. It reapplies locks from the database, so every PARTIAL or OFFLOADED container is `0000`.
6. It starts the scan loop and a network probe. Sync, restore and cleaner start only when Drive answers.
7. It reports READY.
8. Notifications raised before anyone is logged in are stored in the database. A small user unit, tied to the graphical session, shows them at login.

**What works before you log in.** Scanning, uploading, verifying, finishing interrupted transactions and offloading when space is low. What does not: anything that needs a desktop (notifications wait; the Nautilus extension and the wrapper are not in use yet).

**Conditions that would break it**

- An encrypted home folder (ecryptfs or fscrypt) is not readable until login, so rclone's config and the database would be missing. Full-disk encryption is fine, since it unlocks before systemd starts. The laptop's setup is checked in Build plan, step 1.
- An rclone config protected by a password cannot be read unattended. The config stays unencrypted with mode `0600`.
- A Drive login that expires stops sync until you reconnect. See the OAuth note under Open questions and risks.

**Staying out of the way.** The unit runs at low CPU weight and idle I/O class. While a game process is active, uploads of other containers are limited to `bwlimit_while_active` (5 MB/s by default), so a download in the background does not cause stutter.

**Shutdown.** The daemon finishes the current batch (a delay inhibitor holds shutdown for up to 90 seconds) and exits. Anything left over is handled by the journal at the next start, so a forced power-off in the middle of an offload is safe.

**Health checks.** `systemctl --user status hotswapd` shows ready or not. `hotswap doctor` prints the area check, the journal, open holds, Drive reachability and the age of the last full verification. A failed or restarted service raises a notification through the `OnFailure` unit.

## Storage layout and what uses the rclone mount instead

**Decision update (December 6): the area is a real partition, not a loop image.** Wherever this document says `area.img`, loop device, `fallocate` or an 80 GB image, read it as the dedicated ext4 partition `/dev/nvme0n1p3` (label "Hotswap Storage", UUID `4b1a7068-40b8-4f7a-b77e-2f0efaeed538`, 93.13 GiB, about 92 GiB usable). It is mounted at `/mnt/hotswap` by UUID in `/etc/fstab` (`defaults,noatime,nofail,x-systemd.device-timeout=5s`), formatted with no reserved blocks (`tune2fs -m 0`), and the empty mountpoint carries `chattr +i`, so nothing can be written there while the partition is unmounted. The mount guards (mountpoint check, `.hotswap-area-id`) stay exactly as designed. The daemon reads the real size and free space of the mounted filesystem, so `size_gb` in the config is only a sanity check, not the capacity. Two additions follow from this: per-collection soft quotas (for example Games at most 50 GB) and a `hotswap rebuild` command that recreates the catalog from the `.hotswap-id` markers plus the manifests on Drive, so reinstalling Ubuntu without formatting this partition loses nothing. The code lives in `~/Documents/GITHUB PROJECTS/hotswap`.

**On the laptop**

| Path | What it is | Notes |
| --- | --- | --- |
| `/var/lib/hotswap/area.img` | The 80 GB image file | Preallocated with `fallocate`, so the space is reserved up front and the disk can never be over-promised. Owned by root, mode 0600. |
| `/mnt/hotswap` | Where the image is mounted (ext4, `-m 0`, `noatime`, `nofail`, no discard) | `chattr +i` on the empty mountpoint, so nothing can ever be written into it while the image is not mounted. Contains `.hotswap-area-id`. |
| `/mnt/hotswap/Games/` | Collection root, directory mode: each child folder is one container | Game installs go here (Heroic's install folder). |
| `/mnt/hotswap/Projects/` | Collection root, directory mode | Each project is one container. |
| `/mnt/hotswap/Files/` | Collection root, file mode: each top-level file or folder is its own container | For loose big files (ISOs, backups, videos). |
| `~/.local/share/hotswap/state.db` | SQLite state and journal | Outside the area on purpose, so wiping or corrupting the area cannot erase the record of what is on Drive. |
| `~/.cache/hotswap/` | Restore temp files, transfer lists, logs | Disposable. Temp files live on the same filesystem as the target so the final rename is atomic. |
| `~/.config/hotswap/config.toml` | The config (see next section) |  |
| `~/.config/rclone/rclone.conf` | The Drive remote | Mode 0600, unencrypted (see Startup at boot). |

**Why the image has a fixed size.** Your disk has about 249 GB free. The image takes 80 GB at once, so the rest of the system sees 169 GB. If the image were a normal partition it would need repartitioning. A loop image gets the same isolation with no partition work, and it can be grown later by `truncate` plus `resize2fs` (shrinking is harder, so pick the size once; 80 GB is the number you chose).

**On Drive**

| Path | What it is |
| --- | --- |
| `gdrive:HotSwap/<area-id>/<collection>/<container>/...` | The container's files, in their original relative layout |
| `.../<container>/.hotswap-manifest.json` | Per-container manifest: every file's path, size, MD5, mode, mtime, symlink target. Drive stores no modes or symlinks, so the manifest is what restores them. |
| `gdrive:HotSwap/<area-id>/.area.json` | Area identity, written once, checked at every start |

The `<area-id>` is in the path so a second machine or a fresh image can never silently merge into the same tree. The user-deletion path moves to the Drive trash (default behavior), never a permanent delete.

**Things that stay outside the area (on purpose)**

- **Wine/Proton prefixes** (`~/Games/Heroic/Prefixes/...`). They contain thousands of tiny files that change every launch, and they hold registry state and sometimes saves. They are small, they would defeat the idle rules (always newer), and a half-restored prefix is worse than a missing one. They stay on normal disk and are not synced.
- **Save games.** Many games save inside the prefix or in `Documents/`. These stay on normal disk, and a backup of them is a separate, optional job (see Open questions). The offload only touches the install folder, so evicting a game can never remove a save. Games that write saves into their own install folder are the exception: those saves are files in the container and are verified and uploaded like any other file. The preflight warns about them.
- **Heroic's own config and the Proton runtime.** Small and rebuildable.
- **Shader caches.** Rebuildable, and they would count as activity.

**The read-only rclone mount at `~/Cloud` (optional)**

A separate, read-only `rclone mount` of `gdrive:HotSwap/<area-id>` lets you browse and open evicted files in the file manager without restoring anything. It is for looking, not for running games or editing.

- It is mounted read-only with a bounded VFS cache (`--vfs-cache-mode minimal`, a small size cap) so it cannot fill the disk.
- It never feeds the sync engine. The daemon talks to Drive only through its own rclone subprocesses.
- It is a convenience: if it hangs or is offline, nothing else is affected, and the unit that runs it is not a dependency of `hotswapd`.
- Opening a file there does not restore the container and does not count as activity.

**File manager integration**

- Nautilus 46 with `python3-nautilus` (4.0 API) adds: an emblem on each container (local, partial, offloaded, restoring, attention), a right-click menu (Restore now, Keep local, Offload now, Show in Drive, Details), and a column for container state.
- The extension only reads the database through a small CLI call and caches results for a few seconds. It never writes files or changes locks. If it crashes the file manager is unaffected.
- Adding a bookmark for `/mnt/hotswap` in the sidebar is done by the installer, since an unverified mount option (`x-gvfs-show`) may or may not make the mount appear on its own.
- Indexing: a `.nomedia` file in each collection root keeps GNOME's localsearch from crawling the area. Without it the indexer would open evicted-and-restored files and count as activity, and would also try to read locked folders.

**What happens to normal disk usage.** The area never grows past 80 GB and normal disk use is unaffected except for the up-front reservation. The cache directory is the only other consumer and is capped at `cache_max_gb`.

## The GUI: a two-pane app plus Nautilus integration

**Scope.** This is about files and folders only. Games and Heroic are out of scope for now; a game folder is just another container.

**Why two pieces.** Nautilus 46 extensions can only add right-click items, emblems, columns and property tabs. They cannot add a custom pane, a cloud view, or drag between two panels. So:

- **The Hot-swap app** is the full thing: a two-pane window, drag and drop, queue, capacity bar. GTK4 + libadwaita, written in Python (PyGObject) so it shares code with the daemon. Both libraries ship with Ubuntu 24.04.
- **The Nautilus extension** covers everyday use: emblems on containers and a right-click menu. Anything bigger opens the app.

**The control API (built in phase 1, so every client uses it).** The daemon listens on a Unix socket at `$XDG_RUNTIME_DIR/hotswap.sock`, mode 0600, JSON lines. Commands: `status`, `list`, `tree`, `register`, `unregister`, `keep`, `unkeep`, `offload`, `restore`, `cancel`, `preflight`. It also streams events (progress, state changes, notices). The CLI, the app and the Nautilus extension are all clients of this socket; none of them writes the database, touches Drive, or changes locks. If the daemon is down, the app opens read-only from a database snapshot with a banner saying so.

**Window layout**

```
+---------------------------------------------------------------+
| 80 GB area: [#######-------]  52 GB used, 28 free   [dry-run] |
+----------------------------+----------------------------------+
| CLOUD (Google Drive)       | THIS COMPUTER (the 80 GB area)   |
|  Metro        38 GB  cloud |  Notes         0.2 GB  pinned    |
|  AC3          41 GB  cloud |  Launcher      1.1 GB  pinned    |
|  old-backup   12 GB  cloud |  my-project    3.4 GB  idle 4 d  |
|  my-project    3.4 GB copy |  Spider-game  19 GB  idle 41 d   |
+----------------------------+----------------------------------+
| Queue: restoring Metro 62%  ...  1 waiting         [Cancel]   |
+---------------------------------------------------------------+
```

Cloud on the left, this computer on the right, as you described. Every row has a state chip (Local, Partial, Offloaded, Restoring, Attention), size, and idle days. Pinned rows show a pin icon.

**Where the Cloud pane gets its data.** From the database and each container's manifest, not from a live Drive listing. It opens instantly and works offline. A "Refresh from Drive" button does a live listing and shows any difference (a file added or removed on Drive by something else) as an Attention notice, never silently.

**Opening a container.** Double-click a row to browse inside it. On the right, an unlocked container shows its real files. A locked one shows "Locked, in the cloud" and its file list from the manifest, greyed out. On the left, files come from the manifest with a cloud icon. In v1 a restore always brings back the whole container (only the missing files are downloaded). To look at a single file without restoring, use the optional read-only `~/Cloud` mount.

**What each action does**

| Action | Result |
| --- | --- |
| Drag a container from Cloud to the Area pane | Restore. Downloads only missing files, verifies MD5, renames atomically, unlocks last. If the area lacks space, the app shows the numbers first. It then lets the normal eviction rules free space; if the rules say nothing is old enough, the restore waits and tells you why. |
| Drag a container from the Area pane to Cloud | Offload now, a manual action. Idle under 30 days is allowed because you asked, but a confirmation shows idle days and any unsynced files. It runs the same transaction as automatic offload (sync, verify, lock, delete). Refused for pinned containers (unpin first) and for active ones (open files). The never-evict-under-30-days rule applies to the automatic evictor only. |
| Drag a folder from Nautilus onto the Area pane | "Move into the area" dialog. Copies it in, runs preflight, registers it as a container, verifies the copy. The original is never deleted automatically; a "Delete original" button appears after the copy is verified. |
| Drag a folder onto an existing container | Refused: no nesting. |
| Drag from outside onto the Cloud pane | Not supported in v1. Cloud-only storage means copy into the area, then offload. |
| Drop onto a name that already exists | Refused, never overwritten. |
| Select several rows and drag | Allowed. They queue one at a time. |

**Right-click menu (same in the app and in Nautilus)**

| Item | Meaning |
| --- | --- |
| Mark as container | Turn a folder inside a collection root into a container. Runs preflight (special files, symlinks, hardlinks, case, depth, duplicate names) and lists any problems; errors block it. Not offered on a folder inside another container or on a parent of one. |
| Unmark container | Stop managing it. Only offered when the container is fully local and synced, or after you restore it first. Files stay where they are. The Drive copy stays too unless you also choose "Delete from Drive", which goes through the journal, a 24 hour grace and the Drive trash. |
| Keep local (pin) | Never offloaded, however long it sits idle. Still synced to Drive, so it also acts as a backup. |
| Unpin | Back to the normal rules. |
| Offload now / Restore now | As above. |
| Details | State, idle days, last activity signal, unsynced files, Drive path, last verification time, journal history. |

**Pinning, as you described.** A folder you use all the time can be pinned, and then it stays on the computer however long it goes unused. A pin is stored in the database and as a `.hotswap-keep` file in the container, and the daemon reconciles the two. There is also a config list, `keep_paths`, so a pin survives if the folder is deleted and recreated or the marker file is lost. Pinned containers still take space, so the app warns when pinned containers exceed `pinned_warn_pct` of the area (default 60). Past that, the evictor has less and less to work with, and the area can fill with nothing evictable; the daemon then notifies instead of deleting.

**Config additions**

```toml
[keep]
keep_paths       = []   # paths that are always pinned, e.g. ["/mnt/hotswap/Projects/launcher"]
pinned_warn_pct  = 60

[gui]
confirm_manual_offload = true
show_dry_run_banner    = true
```

**Edge cases**

| Case | Behavior |
| --- | --- |
| Daemon restarts while the app is open | The app reconnects and refreshes; a running drag-initiated transaction continues, since the daemon owns it. |
| Same container dragged twice | The second request is refused with "already queued". |
| Offline | Restores queue as "waiting for network". An offload of anything unsynced is refused, since it cannot be verified. Pin and unpin still work. |
| Area full on restore | Refused with numbers (needed, free, what could be freed under the rules). |
| Container in Attention | Drag is disabled; Details explains what is wrong and what to do. |
| Cancel | Queued items cancel at once. A running restore can be cancelled and leaves a Partial (locked) container. A running offload can only stop at a batch boundary, never mid-delete. |
| Dry-run mode | Every action shows what it would do and does nothing local; a banner stays visible. |
| Strange file names (newlines, bad UTF-8) | Displayed escaped, never altered. |
| Very large folders | The list loads lazily; counts come from the database. |
| App run without the daemon | Read-only from the snapshot. No sudo is ever needed. |
| Wayland drag and drop from Nautilus | Uses the standard file-list drop. Needs a test (see Open questions). |
| Nautilus extension crashes | Nautilus is unaffected; it only reads cached state and calls the socket. |

**Build phases for the GUI.** The API and CLI commands (including `keep`, `unkeep`, `register`, `unregister`) are part of phase 1 and are tested before any GUI exists. Phase 9 splits into 9a, the Nautilus extension; 9b, the two-pane app with drag and drop; and 9c, the queue, notices and capacity bar. GUI logic stays thin so it is tested through the API; the windows themselves get a smoke test under a virtual display plus a manual checklist you run.

**New open questions**

- Does a drag from Nautilus into a GTK4 window on your Wayland session deliver the file list correctly? Tested in phase 9b.
- Per-file restore from the Cloud pane: left out of v1 because it needs partial unlocking of a locked container. The read-only `~/Cloud` mount covers looking at single files.
- GNOME has no system tray, so background status uses notifications and the app window, not a tray icon.
- Name of the app and its launcher entry.

## History, snapshots and rollback

**The problem, with an example.** Say a game has a 4 GB `.pak` file, and a patch changes 20 MB of it. You want to be able to go back to yesterday's version.

- **A zip of the whole area each time** stores 80 GB again every time. Ten daily snapshots take up to 800 GB, and game files are already compressed, so zip saves almost nothing.
- **A git repo of the files** stores the whole 4 GB file again for the patch. Git does not try to find small differences in files above 512 MiB by default, and game assets rarely delta well anyway. `git add` also has to read and hash all 80 GB, and every clone needs the full history. Git is built for text.
- **A deduplicating snapshot tool** (restic) cuts every file into chunks and stores only chunks it has not seen. The patched `.pak` costs roughly the changed chunks, not 4 GB, and ten snapshots cost about one copy plus the changes.

So the design uses three layers. Git is kept for the one thing it is good at, the small text catalog, as an option.

**The three layers**

| Layer | What it does | Cost | Default |
| --- | --- | --- | --- |
| 1. Operation log | A readable history of every action: mark, unmark, pin, move, rename, offload, restore, auto-delete, user delete. Each entry says who did it (you, the app, or the automatic evictor), what changed, and how to undo it. | Tiny (rows in the database) | Always on |
| 2. File history on Drive | Before the daemon overwrites or removes any file on Drive, it moves the old copy server-side into `HotSwap/<area-id>/.history/<date-time>/<path>`. No download, no upload; it only costs the size of what changed. | Size of changed files, capped | On, 30 days |
| 3. Snapshots | Periodic restic snapshots of the local area plus the catalog, stored in a separate encrypted repository. For "give me the whole area as it was last Tuesday". | Deduplicated; one full copy plus changes | **Off** |

The optional **catalog git repo** sits beside these: the manifests, the state export and the config are small text files, so a local git repo (`~/.local/share/hotswap/history.git`) with one commit per operation gives you `git log`, diffs and revert of the catalog for almost nothing. It is mirrored to Drive as a bundle once a day. Default off.

**Layer 1: the operation log**

- It is the write-ahead journal made readable: the same rows, kept after they are done, plus a before and after for each.
- `hotswap log` lists entries; `hotswap undo <id>` reverses one. Undo is offered for rename, move inside the area, mark and unmark, pin and unpin, and offload and restore (the opposite transfer). It is not offered for "nothing left to undo with" cases such as an auto-delete whose Drive copy has passed its history retention.
- Undo is itself a logged operation, so it can be undone.
- The log keeps 365 days by default (`log_keep_days`).

**Layer 2: file history on Drive**

- Applies to every Drive-side overwrite (a changed file re-uploaded) and every removal (an eviction never removes the Drive copy; a user delete after the 24 hour grace does).
- This replaces the Drive trash as the first safety net for deletions. The daemon controls it, shows it in the app, and can restore from it with `hotswap history restore <path> --at <time>`. The Drive trash is still used as a second net for anything the history purge finally removes.
- Retention: `keep_days` (default 30) and `max_gb` (default 200). When either is passed, the oldest versions are purged, never the newest version of a path (the newest by the time in its folder name and the newest by its counter are both kept, D65). Ages are time that passed, and nothing is purged in a clock pause. Purge is a toggle (`auto_purge`, default on for this layer, since without it history would grow forever). With it off, nothing is purged and the app warns as usage climbs.
- Restoring a version puts it back on Drive. If the container is local, the app asks before replacing the local file. If the container is offloaded, the restored version is simply what the next restore downloads.
- Replacing a local file (`hotswap history-restore --replace-local`) takes its turn with the daemon (D78) and never replaces a file that is not the one the user confirmed: a file saved or replaced while the command waited stops it (D80), one saved while it works is kept and uploaded by the next sync (D81). A program that holds the file open, mapped or runs from it would write its next save into the old file, so the command refuses and names the program, when it is typed, when its turn comes and right before the rename (D85). Left: a save in the microseconds between the last look and the rename (D86).

**Layer 3: snapshots (off by default)**

- **Tool:** restic with its rclone backend, repository on Drive at `HotSwap-Snapshots/<area-id>`. Chunk deduplication, repository format 2 with compression, and encryption are built in. Snapshots can be listed, browsed, and restored one file or all.
- **What is inside a snapshot:** every unlocked container in the area, plus the catalog (state database copy, all manifests, the config). Locked containers (offloaded or partial) are left out, because their content is on Drive and is covered by layer 2, and the daemon cannot read a `0000` folder anyway.
- **Optional `include_cloud`:** also snapshot the cloud-only containers by reading them through a read-only rclone mount. The first run has to download everything once; later runs skip unchanged files by size and modification time. Default off, with a warning in the settings that shows the estimated download from the database.
- **Encryption key:** restic encrypts the repository. The password is generated once and stored in `~/.config/hotswap/snapshot.key` (mode 0600). If you lose it, the snapshots cannot be read, so the app shows it once and asks you to save it somewhere else. The repository will look like random files in the Drive web page; that is expected.
- **When it runs** (`snapshots.mode`):
  - `interval`: hourly, daily, weekly or manual, at a chosen time;
  - `per_change`: after a batch of operations finishes, once things have been quiet for `debounce_minutes`;
  - `both`.

  Per-change is cheap because restic only uploads new chunks, but it makes many snapshots, so the retention policy matters.
- **Conditions:** by default only on AC power, only when no container is active, and with `bwlimit`. A snapshot that cannot finish (offline, a file changing under it) is retried later, and a file that changed while being read is skipped with a warning and picked up next time.
- **Auto-delete of old snapshots (toggle, default off):** when on, restic's keep policy is applied (`keep_last`, `keep_daily`, `keep_weekly`, `keep_monthly`). The prune step that actually frees space is slow and rewrites data on Drive, so it runs at most every `prune_every_days` (default 7), never during a snapshot, and always previews the plan in the log before it runs. With the toggle off, snapshots are only ever removed by you from the app.
- **Size cap:** `max_gb` (default 300). When the repository would pass it, new snapshots stop and you get a notice; nothing is deleted without the toggle.
- **Integrity:** a periodic `restic check` reads a sample of the repository (default 5 percent weekly) and reports problems.

**Which layer answers which problem**

| What went wrong | Use | Notes |
| --- | --- | --- |
| I renamed, moved, marked or offloaded the wrong thing | Layer 1: `hotswap undo` | Instant, no download for metadata-only changes |
| A file or container was overwritten or deleted on Drive (by me or by a daemon bug) | Layer 2: history restore | Inside the retention window |
| The area image is corrupt, the laptop is dead, or I want the whole area as of a date | Layer 3: snapshot restore | Restores to a separate folder first, never over the live area, then you swap |
| A change to the catalog itself needs reading or reverting | Catalog git | If enabled |
| The whole Google account is lost or locked | Nothing here helps | Snapshots live in the same account. An optional `snapshots.remote` can point to another account or a different storage service. |

**Edge cases**

| Case | Behavior |
| --- | --- |
| Snapshot while an offload is running | It waits. Offloads, restores and snapshots take turns; the snapshot job holds the same transfer lock. |
| Offline when a snapshot is due | Skipped and logged; runs at the next chance, not several times to "catch up". |
| Drive is nearly full | Snapshot and history growth are refused first, before any sync transfer, with a notice. |
| Repository password missing | Snapshots are disabled and the app says why. Existing snapshots cannot be opened without it. |
| Two snapshots overlap | A lock prevents it; the second is skipped. |
| History purge during a restore from that history | The purge skips paths under an open restore. |
| Dry-run mode | Snapshots are read-only on the area, so they are allowed. History moves are not made in dry-run, only planned in the log. |
| Clock jumps | Snapshot and history names carry a monotonic counter after the time. Names still sort by the time first, so the history purge looks at the counter too (D65). |
| A snapshot restore target is on a full disk | Refused before starting, with the numbers. |
| Per-change mode produces hundreds of snapshots | The retention thinning (when auto-delete is on) keeps all recent ones, then daily, then weekly. With auto-delete off the app warns about the count. |

**The app and the files.** A **History** tab in the app shows the operation log as a timeline (filter by container or kind of action) with an Undo button, the Drive history with Restore, and the snapshot list with Restore to a folder, Browse and Delete. A **Settings** page has the toggles above, each with its defaults and the current disk and Drive usage of every layer.

**Config additions**

```toml
[log]
log_keep_days = 365

[history]            # layer 2, on by default
enabled    = true
keep_days  = 30
max_gb     = 200
auto_purge = true

[catalog_git]        # optional text catalog repo
mode = "off"         # "off" | "daily" | "per_change"

[snapshots]          # layer 3, off by default
enabled             = false
mode                = "interval"      # "interval" | "per_change" | "both"
interval            = "daily"         # "hourly" | "daily" | "weekly" | "manual"
at                  = "03:00"
debounce_minutes    = 15
only_on_ac          = true
only_when_idle_min  = 10
include_cloud       = false
remote              = "gdrive:HotSwap-Snapshots"
compression         = "auto"
bwlimit             = "5M"
max_gb              = 300
check_every_days    = 7
check_sample_pct    = 5
prune_every_days    = 7

[snapshots.retention]
auto_delete  = false   # the toggle; off means nothing is removed automatically
keep_last    = 10
keep_daily   = 7
keep_weekly  = 4
keep_monthly = 6
```

**Build phases.** The operation log and the Drive history (layers 1 and 2) are part of phases 1 to 4, because they sit inside the offload and restore transactions and must be tested with them: every Drive overwrite or removal goes through a move-to-history step first, and a crash between the move and the new upload must recover. The catalog git repo, snapshots and the History tab are a new **phase 12**, after go-live, because they are optional and can be added later without changing the core. Phase 12 tests use a throwaway repository and a small fake area; the first real snapshot is run by hand and a restore to a side folder is checked file by file against the original.

**New open questions**

- Is the history layer on by default acceptable (30 days, 200 GB cap)? It is the main protection against a bug in the daemon itself, which is why it is on while snapshots are off.
- The restic password: stored on the laptop only, or also copied somewhere you choose?
- Whether `include_cloud` is ever worth its first-run download, once your real speeds are measured.
- Whether a second remote (another account) is wanted for snapshots.

## Desktop entries and onboarding/offboarding hooks

**Decision update (December 7): one mechanism, not two. The "two kinds of hooks" table below is replaced by this.** Every container's onboarding and offboarding behavior is a single script, and nothing else. The settings screen in the app is only a form that writes that script for you. Nothing is built into the daemon that you cannot see.

- **No hooks needed:** there is no script (or an empty one), and nothing runs. This is the default for every container.
- **Using the form:** you choose the executable, the name, the icon, and what happens on offload. The app writes a script into the container's hook folder. You can open it and read exactly what it does.
- **Going custom:** press "Edit as custom" and you get that same script in your editor. Add a second executable, a symlink, or any shell code. Nothing is deleted and nothing is hidden. There is no separate "normal mode" with magic behind it.
- **The small library:** the generated script is short because it calls ready-made commands, `hotswap hook desktop-entry ensure|remove`, `hotswap hook bin-link ensure|remove` and a few others. Custom scripts can call the same commands or ignore them and do anything else.

**The script's shape.** Two idempotent entry points, `present` and `absent`, instead of one-shot "on install" and "on remove" steps. Idempotent means running it twice gives the same result as running it once. That matters because the daemon must be able to re-run them after a crash.

```sh
#!/bin/sh
# --- BEGIN generated by Hot-swap (edit in the app, or use "Edit as custom") ---
# hotswap-ui: {"desktop_entry":[{"name":"Metro","exec":"bin/metro.sh","icon":"art/icon.png","on_offload":"remove"}]}
gen_present() {
  hotswap hook desktop-entry ensure --name "Metro" --exec "bin/metro.sh" --icon "art/icon.png"
}
gen_absent() {
  hotswap hook desktop-entry remove --name "Metro"
}
# --- END generated ---

custom_present() { :; }     # your own code, runs after gen_present
custom_absent()  { :; }     # your own code, runs before gen_absent

case "$1" in
  present) gen_present; custom_present ;;
  absent)  custom_absent; gen_absent ;;
esac
```

**When the daemon calls it.** `present` runs after a container is registered, and after a restore has been verified and unlocked. `absent` runs before an offload locks anything, and on unregister. After a crash, or at every start, the reconciler calls whichever one matches the container's state in the database (local means `present`, offloaded means `absent`), so a half-finished offload cannot leave a stale entry.

**The one-way rule (and why).** The form can write the script, but the form cannot read back a script that you changed by hand, since code written by hand cannot be turned back into form fields reliably. So the generated block carries a hash. If the block is untouched, the app can reopen it as a form. If you edited inside it, the app shows "custom" and stops regenerating it; "Reset to generated" is available but warns first. Your own code lives outside the generated block, so form changes never overwrite it.

**Where the script is stored.** The authoritative copy lives in the daemon's state folder (`~/.local/share/hotswap/hooks/<id>/hook.sh`) and is saved into the container's manifest on Drive. A mirror copy sits in the container's `.hotswap-hooks/` folder so you can see it. The state copy exists because an offloaded container is locked and its folder cannot be read, yet `absent` must still be runnable. A `hotswap rebuild` restores the script from the manifest.

**Safety.** Scripts run as your user, never with sudo, with a time limit and a minimal environment, and every run is logged. The daemon stores the hash of each approved script. A script written by the form is approved at the moment you save it. A script you edited is not run until you approve it again, so the reconciler can never run code you have not seen. Hook failures raise a notice and never block or undo an offload or restore. Hooks never run during crash recovery itself; the reconciler runs them afterwards.

**Primitives record what they create.** `hotswap hook ...` commands note each file they create (an entry, a link, a parked file) in the database, so `absent` and unregister can clean up exactly what was made, even if a custom script forgets.

(The table below describes the earlier two-kind design. Wherever it mentions a declarative config section, read it as the generated block of the script. The `on_offload` choices `remove`, `park` and `restore_on_launch` are unchanged.)

**Decision update (December 7, later): two files, stored outside the container, written in bash. This replaces the single `hook.sh`, the `present`/`absent` dispatcher, the generated-block markers and the in-container mirror described above.**

- **Containers hold data only.** Locally a container contains its data plus one tiny hidden file, `.hotswap-id` (how it recognizes itself after the database is lost); the pin marker is optional. No scripts or presets are ever stored inside a container.
- **Where the scripts live.** On the laptop in `~/.local/share/hotswap/hooks/<container-id>/` (this is the copy that runs), and on Drive in `HotSwap/<area-id>/.meta/<container-id>/` (a backup used by `hotswap rebuild`). The app has an "Open scripts folder" button. The Drive manifest stays where it is for now; moving it into `.meta` is a later cleanup.
- **Two scripts.** `onboard.sh` runs when the container becomes usable locally (after registration, and after a restore is verified and unlocked). `offboard.sh` runs before a container is locked and offloaded, and on unregister. Each must be idempotent. A container with no hooks has neither file, and nothing runs.
- **Language.** Generated scripts are bash (`#!/usr/bin/env bash`, `set -euo pipefail`). The daemon only executes the file, so changing the first line to another interpreter works too. The ready-made commands (`hotswap hook desktop-entry ensure|remove`, `hotswap hook bin-link ensure|remove`, and others) are plain command-line programs usable from any language.
- **How the daemon calls them.** It runs the file with `HOTSWAP_EVENT` (onboard or offboard), `HOTSWAP_REASON` (register, restore, offload, unregister, reconcile), `HOTSWAP_CONTAINER_ID`, `HOTSWAP_CONTAINER_NAME`, `HOTSWAP_CONTAINER_PATH` and `HOTSWAP_DRY_RUN` in the environment. Exit code 0 is success; anything else raises a notice and never blocks an offload or restore. `offboard.sh` must not depend on files inside the container, because after a crash the reconciler may run it while the container is locked; the ready-made commands record what they create in the database so removal does not need to read the container.
- **Form versus custom.** The form stores its choices in `form.json` next to the scripts and generates both scripts from it. If both scripts equal what the form would generate, the app shows form mode and can reopen the form. If either was edited by hand, the app shows "custom" and the form no longer touches it; "Reset to generated" regenerates both, after a warning. No markers are written inside the scripts. The cost: you cannot add a single extra line and keep using the form.
- **Approval and safety** are unchanged: the user's own saved form is approved on save, a hand-edited script runs only after approval, and the hash of each approved script is stored.
- **Build.** Part of phase 5b: the `hotswap hook` commands, the reconciler (local container means run `onboard.sh`, offloaded means run `offboard.sh`), the form generator, and the approval check, all first tested against a throwaway `XDG_DATA_HOME`.

**The problem, with an example.** You restore Metro into the area. Ubuntu only lists it in the app search if a `.desktop` file for it exists. When you offload Metro, that file would still be there, so searching "Metro" and pressing Enter would launch a half-broken app whose folder is locked. Some apps also touch things outside their folder: a launcher in the app grid, a symlink in `~/.local/bin`, an icon, a file-type association. The system has to manage those along with the container.

**How GNOME search works.** GNOME lists every `.desktop` file in `~/.local/share/applications` (and the system folders) and watches those folders, so adding or removing a file updates app search by itself, within a moment. There is nothing to refresh. `update-desktop-database` only matters for file-type associations, and icons are avoided by using an absolute `Icon=` path in the entry, so no icon cache needs rebuilding.

**The rule: the entry follows the container's state.** Instead of running one-off scripts and hoping they ran, the daemon keeps a small reconciler, like the one that keeps locks correct: *the desktop entry exists if and only if the container is local (or restored) and its hooks are enabled*. Because it is derived from the database state, a crash in the middle of an offload cannot leave a half state; at the next start the reconciler fixes it. Order inside a transaction:

- **Offload:** remove or park the entry first, then lock, then delete files. Nobody can launch the app while it is half gone.
- **Restore:** download, verify, unlock, and only then add the entry back.

**Two kinds of hooks**

| Kind | What it is | Safety |
| --- | --- | --- |
| Declarative (preferred) | A section in the container's `.hotswap.toml` that lists what the container exposes: desktop entries, symlinks into `~/.local/bin`, file associations. The daemon writes and removes them itself. | Nothing arbitrary runs. Entries the daemon creates carry an `X-Hotswap-Container=<id>` key, and the reconciler touches only files that carry it. |
| Custom scripts | `on_register`, `on_restore`, `on_offload`, `on_unregister` scripts in the container's `.hotswap-hooks/` folder, for things the declarative form cannot express. | Run as your user only, never with sudo. A time limit, a minimal environment, and every run logged. A script must be idempotent. You approve a script once; the daemon stores its hash, and if the script changes it will not run until you approve it again. Hooks never run during crash recovery; only the reconciler does. |

**Example container config**

```toml
# <container>/.hotswap.toml
[[desktop_entry]]
name = "Metro"
exec = "bin/metro.sh"          # relative to the container root
icon = "art/icon.png"          # absolute path is generated
categories = "Game;"
on_offload = "remove"          # "remove" | "park" | "restore_on_launch"

[[bin_link]]
name = "metro"                 # ~/.local/bin/metro -> the container's executable
target = "bin/metro.sh"
```

**What happens to the entry when the container is offloaded (`on_offload`)**

- `remove` (the default for generated entries; never for adopted ones): the entry is deleted, so a half-broken app can never be launched. When the container returns, the daemon writes it again.
- `park`: the entry is moved to `~/.local/share/hotswap/parked/<id>/` and moved back on restore. This is the right choice for an entry that an installer wrote itself, so nothing is lost and no regeneration is needed. It also keeps the app in the same slot if you pinned it to the dock, since GNOME remembers favorites by file name.
- `restore_on_launch`: the entry stays, but its `Exec` goes through `hotswap run <container> -- ...`, so clicking it restores the container first. This is the real "hot swap" behavior and is worth trying later.

**Finding entries automatically.** Three helpers, none of which changes anything without your approval:

1. **At registration** the preflight looks inside a container for `.desktop` files, executables (ELF, AppImage, `.sh`) and `.exe` files, and offers a suggested `.hotswap.toml`.
2. **A watcher** on `~/.local/share/applications` notices any new `.desktop` file whose `Exec`, `Path` or `Icon` points inside the area and offers to adopt it as a managed, parked entry. This catches launchers that an installer created on its own. An adopted entry can only be parked: `remove` and `restore_on_launch` are for entries hotswap generates, because an installer's file cannot be regenerated (D38).
3. **A dangling check** during every scan lists entries that point into the area but whose container is locked or offloaded.

**What cannot be managed (be honest about it)**

- Software installed system-wide by a `.deb` or `snap` (files in `/usr`, `/opt`, the dpkg database) is outside the area. A `.deb` file in a container is just a file. The daemon will not run `apt` or `dpkg` for you, since that needs root and changes the whole system. Only portable software (a folder, an AppImage, an extracted archive, a game directory) can be offloaded.
- Wine and Proton prefixes, their registry and their menu shortcuts live outside the area by design. Windows `.exe` games work when launched through the wrapper, but their prefix state is not offloaded. Prefix hooks are a later step.
- Flatpak and Snap apps keep their data elsewhere and are out of scope.

**Edge cases**

| Case | Behavior |
| --- | --- |
| Entry already exists with the same name from another source | Never overwritten. The daemon uses a unique ID (`hotswap-<id>.desktop`) and warns. |
| A user edits a managed entry by hand | The reconciler keeps your edit if the key `X-Hotswap-Edited=true` is set; otherwise it rewrites from the config and logs it. |
| Offload while the app is running | Refused by the existing open-handle and active-process checks. |
| Hook script fails or times out | The container's state is unaffected; the failure is logged and shown as a notice, and the reconciler retries. A failed `on_offload` script never blocks an offload that only removes entries. |
| Unregister a container | Generated entries, symlinks and their parked copies are removed. An adopted entry is put back if it is parked, loses its `X-Hotswap-*` keys and stays (D35). |
| The desktop folder is read-only or missing | Hooks are skipped and the container goes to a notice, never to a failure of the transaction. |
| Daemon was off when you ran an installer | The watcher notices the new entry at its next start. |
| Dock favorites after remove | A removed entry leaves a dead favorite; `park` and `restore_on_launch` avoid that. |
| Tests | Run with a throwaway `XDG_DATA_HOME`, never your real `~/.local/share`. |

**Build phase.** This is a new **phase 5b**, after the launch wrapper: the reconciler, the declarative section of `.hotswap.toml`, parking, the watcher, and the trusted-script hooks. All of it is tested in a throwaway `XDG_DATA_HOME` first. One real check at phase 7: restore a container, confirm GNOME search finds it, offload, confirm it no longer does.

**New open questions**

- Should the default stay `remove`, or move to `restore_on_launch` once it is proven?
- Which of your real apps (Metro, anything else) actually write their own `.desktop` files, so we can test adoption against real cases?

## Config file

One file, `~/.config/hotswap/config.toml`. The daemon reads it at start and on `hotswap reload`. A bad value stops the reload and keeps the old settings, with a notification naming the line. Every key has a default, so an empty file works. The only eviction rule value is `idle_days`, as you asked.

```toml
[area]
mount            = "/mnt/hotswap"
image            = "/var/lib/hotswap/area.img"
size_gb          = 80
drive_remote     = "gdrive:HotSwap"

[mode]
# "dry-run" plans and logs everything but never deletes a local file.
# It stays on dry-run until you switch it.
mode             = "dry-run"      # "dry-run" | "live"

[eviction]
idle_days        = 30             # THE rule value: never evict anything idle under this
low_free_gb      = 6              # start evicting when free space in the area drops below this
target_free_gb   = 12             # stop once free space reaches this
max_txn_gb       = 25             # most data one offload transaction may delete
max_container_gb = 70             # a container bigger than this is refused at registration

[activity]
settle_minutes   = 10             # a file must be unchanged this long before it counts as stable
scan_interval_min = 5             # how often the full scan runs
process_scan_sec = 60             # how often running processes are checked against containers
clock_jump_hours = 24             # wall clock this far ahead of the time that passed: a clock step (minimum 1)

[sync]
tpslimit         = 4              # Drive API calls per second
transfers        = 4              # files one batch moves at once; read at daemon start (a reload does not apply it)
bwlimit_while_active = "5M"       # upload cap while a game or editor is active
bwlimit_idle     = ""             # empty = unlimited
delete_grace_hours = 24           # a deleted file stays on Drive this long before going to Drive trash
max_user_delete_pct = 20          # a scan that sees more than this share of files vanish is treated as a fault
max_user_delete_files = 500       # or more than this many files
verify_full_every_days = 14       # full MD5 re-check of everything on Drive

[restore]
restore_wait_minutes = 60         # the launch wrapper waits this long, then gives up with a message
reserve_extra_gb = 2              # free space kept spare during a restore

[power]
pause_below_battery_pct = 0       # 0 = never pause; e.g. 20 pauses uploads on battery under 20 percent

[cache]
cache_max_gb     = 5

[notify]
quiet_hours      = ""            # e.g. "23:00-07:00"; urgent notices still show

[mount]
browse_mount     = "~/Cloud"      # read-only rclone mount; "" to disable

[scan_stats]                      # only for `hotswap scan-stats`; packed mode itself is not implemented
many_files       = 2000           # suggest packed mode for more than this many files ...
small_median_mb  = 1.0            # ... whose median size is under this
```

**`hotswap scan-stats <path>`** prints the file count, total size, a size histogram, the median file size, empty files, symlinks, the longest path and one line: `plain mirror is fine` or `many small files: consider packed mode`. It runs without the daemon, works on any path, follows no symlink below it and writes nothing. `--many-files` and `--small-median-mb` override the two values above.

**Rules for these values**

| Rule | Why |
| --- | --- |
| `low_free_gb` < `target_free_gb`, and `target_free_gb` < `size_gb` | Otherwise the daemon would evict forever or never stop. Refused at load. |
| `max_txn_gb` >= largest allowed container only if you want one-shot offloads; otherwise a bigger container is offloaded over several transactions | Keeps one failed transaction small. |
| `max_container_gb` < `size_gb` - `target_free_gb` | A container that big could never fit with free space left. |
| `idle_days` minimum is 1 | Zero would mean "evict anything", which the rules forbid. |
| `mode = "live"` can only be set by `hotswap go-live` | It checks that the last dry-run produced a plan and that the invariants test passes. |
| Changing `area.require_mountpoint`, `history.enabled`, `history.keep_days`, `sync.delete_grace_hours`, `sync.max_user_delete_pct`, `sync.max_user_delete_files`, `eviction.idle_days`, `activity.recent_change_minutes`, `activity.in_use_check` or `activity.clock_jump_hours` while live returns to dry-run until `hotswap go-live` is run again | These decide what can be lost. The go-live record that holds their values is a plain database value: it protects against mistakes, not against an attacker (D34). |

**Per-container overrides** (`.hotswap.toml` inside a container)

```toml
keep = false                 # same as having .hotswap-keep
skip = ["cache/", "*.tmp"]   # excluded from sync, like disposables
disposable = ["build/"]      # deleted first when space is needed
idle_days = 60               # a longer idle time for this container only (never shorter than the global value)
```

A per-container `idle_days` can only make that container safer. It can raise the value, never go below the global one, so the single global rule stays the floor.

## Build plan and testing on a throwaway folder first

The rule for the whole build: nothing touches your real games or real Drive data until the system has passed every test against fake data. The daemon starts in dry-run mode and stays there until `hotswap go-live`.

**Language and layout.** Python 3.12 for the daemon, CLI and Nautilus extension (all of it is I/O-bound and rclone does the heavy lifting), SQLite from the standard library, `rclone` as a subprocess. A single package `hotswap/` with modules: `db`, `journal`, `scan`, `policy`, `offload`, `restore`, `lock`, `rclone`, `daemon`, `cli`, `nautilus_ext`. Policy (which container to evict) is a pure function with no I/O, so it is tested with plain tables.

**Phases**

| # | Phase | Done when |
| --- | --- | --- |
| 0 | Measure and check the machine | Internet speed is measured (a 1 GB file up and down through rclone). Home folder encryption is ruled out. rclone is installed and the Drive remote works. Free space is confirmed. Numbers are recorded in the experiment log. |
| 1 | Skeleton and database | Schema, journal, state machine and config loader exist, with unit tests for every state transition and for the crash-recovery table. |
| 2 | Policy | The five eviction rules plus step 0 are a pure function. Tests cover every row of the worked example and every edge case in the eviction section, including ties, an empty candidate list and the "nothing idle 30 days" case. |
| 3 | Test harness | A fake Drive (a local folder behind the same rclone interface) and a fake area (a small loop image or just a tmpfs folder) so everything can run without the network. Fault injection: kill the process at any journal step, fail a transfer, corrupt a byte, drop the network. |
| 4 | Offload and restore | Both transactions run end to end on throwaway containers in the fake setup. The crash test kills the daemon at every step and checks that recovery reaches a correct state with no data lost. |
| 5 | Locking and the launch wrapper | `chmod 000` locking, reconciliation, `hotswap run`, and the handle check. Tested with a script that pretends to be a game. |
| 6 | Real Drive, throwaway container | Same tests against the real Drive, inside a folder named `HotSwap-TEST`, with 1 to 2 GB of generated files. This is the first time real network is used. |
| 7 | Real area, dry-run | The real 80 GB image is created and mounted. Test containers only. Daemon runs in dry-run for several days and the plan it prints is read by a human. |
| 8 | Boot and linger | `enable-linger`, the user unit, a reboot test, and a power-pull test during an offload (with test data). |
| 9 | File manager | The Nautilus extension: emblems, menu, state column. |
| 10 | Pilot with Metro | Move one real, already-backed-up game into the area, with the original kept elsewhere until the pilot has passed. |
| 11 | Go live | `hotswap go-live`, the first real offload watched by hand, then the rest. |

**Invariants test suite.** Eight tests, one per invariant listed in the Sync section. They run in every phase after 3 and are the gate for `go-live`. The most important ones: no file is deleted locally unless its MD5 on live Drive matches; a crash at any journal step recovers; an unmounted area never causes deletions on Drive; nothing outside the area is ever touched.

**Fault-injection list** (each is a named test)

- kill -9 at every journal state of an offload and a restore;
- power loss simulated by dropping the loop device mid-write;
- Drive returns an error, a timeout, a rate-limit, a truncated file, a wrong MD5, a duplicate name;
- network drops mid-restore and comes back;
- disk fills during a restore;
- a file changes while it is being uploaded;
- a process opens a file just after the lock;
- the area is unmounted while the daemon runs;
- the image file is missing at boot;
- clock jumps backwards and forwards;
- a file is replaced by a symlink or a directory;
- names with spaces, a leading dash, a newline, invalid UTF-8, names differing only in case;
- a 4 GB file, a folder with 100,000 tiny files, a path at the depth limit;
- two daemons started at once (the second must refuse);
- the config is edited to an invalid value while running.

**What you do yourself** (the only manual steps, all sudo)

1. `sudo loginctl enable-linger harsh`
2. Create and format the image, add the fstab line, mount it, then `sudo chattr +i` on the empty mountpoint **before** mounting. The build prompt prints the exact commands, and `hotswap setup-area` checks the result.
3. `rclone config` for the Drive remote. Use your own client ID (see Open questions) and publish the OAuth app to "In production" so the token does not expire after 7 days.
4. Install Heroic as the .deb (not Flatpak) so the pre-launch hook can run `hotswap run`.

**Order of the first real use.** Run `hotswap make-room` first if the disk is tight. The game installer does not ask for space, so an install into a full area would fail halfway. Then install or move the game into `/mnt/hotswap/Games`, let it settle for `settle_minutes`, and look at `hotswap status`.

**Experiment log.** Each phase, when run by Claude Code, writes an entry under `docs/experiments/` with date, time, metadata, exact counts, bugs and the revert commit, plus a running done / to-do / bugs file. This is your rule; the build prompt carries it.

**Who runs what.** All test runs and verification go to Claude Code. Chat Claude reviews its reports and decides the next step. Because chat cannot message you when a run ends, the prompt tells Claude Code to write a short report file and print a final summary.

## Open questions and risks

Everything here is either unverified or a decision for later. Items marked **blocks go-live** must be settled before the first real offload.

**A. Things that must be tested on your machine**

| # | Question | Why it matters | How it gets answered |
| --- | --- | --- | --- |
| 1 | Does Heroic's pre-launch script run, does Heroic wait for it, and which environment variables does it get? | The whole restore-on-launch flow depends on it. **Blocks go-live.** | A throwaway game plus a logging script in phase 5. Fallback: a launcher `.desktop` file that calls `hotswap run`. |
| 2 | Does Heroic treat a `chmod 000` install folder as broken, and try to repair or reinstall it? | A reinstall into a locked folder could write over a half-restored game. **Blocks go-live.** | Same test. Fallback: move the install folder into a path Heroic does not scan. |
| 3 | Flatpak or .deb Heroic | A Flatpak sandbox may not see `/mnt/hotswap` or run the hook. The doc recommends the .deb. | Decided by test 1. |
| 4 | Your real internet speed | Restore time is the main user-visible cost. 20 GB takes 17 minutes at 20 MB/s, 6.7 at 50, 3.3 at 100. A 50 GB upload at 10 MB/s takes 83 minutes. | Phase 0 measurement. It also sets sensible defaults for `restore_wait_minutes`. |
| 5 | Does Nautilus show the mount in the sidebar? | Cosmetic only; a bookmark covers it. | Phase 9. |
| 6 | Do any of your indexers or backup tools open files in the area? | They would count as activity and keep containers from going idle. | `hotswap doctor` lists processes that touched the area in the last day. |

**Accepted limits** (decided by the owner, December 7)

- **An edit that keeps size and modification time is treated as bit rot** (D55): the Drive copy is the good one, and the local bytes are kept in `.hotswap-kept/`.
- **An edit inside a locked PARTIAL folder stays local only** until the container is restored (D56).
- **No quarantine** (D57): an offload deletes a verified file at once. The design is in `reports/REPORT-integrity-campaign.md`, Stage 6. **Build it before the first container that holds irreplaceable data.**

**B. Google Drive risks**

| Risk | Detail | Plan |
| --- | --- | --- |
| OAuth token expiry | With rclone's shared client ID, or an OAuth app left in Testing mode, refresh tokens can expire after 7 days. **Blocks go-live.** | Create your own client ID and publish the app to production (no review is needed for personal use with the drive scope). Detect `invalid_grant` and notify clearly. |
| Daily limits | About 750 GiB per day upload, far more for download. A 70 GB container is well inside it, but a mass re-upload after a bug is not. | The daemon counts bytes per day and stops at 600 GiB. |
| Small-file speed | Roughly 2 small files per second regardless of bandwidth. 100,000 tiny files would take about 14 hours. | Projects with many small files should use archive mode (see D). The preflight warns by estimated time. |
| Item limit | Personal Drive accounts report a 5 million item cap. | A per-container file count is checked at registration; archive mode helps here too. |
| Trash retention | Deleted items sit in Drive trash and count against your quota until emptied or auto-deleted after 30 days. | Documented; `hotswap trash-report` shows the size. The daemon never empties the trash on its own. |
| Duplicate names | Drive allows two files with the same name in one folder; rclone sees both. | Preflight and Drive-side checks refuse to proceed on a container with duplicates and show it in ATTENTION. |
| Quota | The 5 TB figure is for the whole account (it includes Gmail and Photos). | `hotswap status` shows free quota; the daemon refuses an offload that would exceed it. |
| Shared or edited by another device | Someone or something else edits the Drive copy. | The re-verification against live Drive before local deletion catches it; the container goes to ATTENTION, never silently overwritten. |

**C. Local-system risks**

- **Image corruption.** A power cut can damage the ext4 image. Mitigation: ext4 journal, `fsck` at mount time, and the fact that every file is on Drive before it is ever deleted locally. Files that are NEW or DIRTY are the only ones at risk, and the daemon tries to upload them within minutes.
- **Disk gets full outside the area.** The image is preallocated, so it cannot grow into your free space. But if the rest of the disk is full, the cache and database could fail to write. The daemon pauses when free space on `/` is under 3 GB and notifies.
- **Case-insensitive names.** ext4 is case-sensitive and Drive is not exact about it. Two files that differ only in case are flagged in preflight and block registration.
- **Hardlinks.** Drive stores no hardlinks; a hardlinked pair would become two copies and then separate files after a restore. Preflight lists them and the manifest records the link so a restore can recreate it, but this is a v2 feature, so v1 refuses containers with hardlinks.
- **Special files** (sockets, FIFOs, device nodes) cannot go to Drive and are refused.
- **Permissions.** Executable bits and other modes come back from the manifest. Ownership is always your user.
- **Root-owned files** inside a container (from an installer run with sudo) cannot be read by the daemon. Preflight flags them.
- **A bug in the daemon.** This is the biggest risk. It is why dry-run is the default, why everything goes through a journal, and why deletions require a fresh MD5 match against live Drive.

**D. Design questions still open**

| # | Question | Leaning |
| --- | --- | --- |
| 1 | Per-file mode or archive mode for projects with huge numbers of small files | Per-file by default. Archive mode (one tar or zstd file per container) as an option for containers over a file-count threshold, since Drive is slow for small files. Archive mode loses partial restore. |
| 2 | How to move `~/Documents/GITHUB PROJECTS` into the area | A symlink from the old path to `/mnt/hotswap/Projects`. Risk: tools that resolve symlinks, and the rule that you only move a project there once it is mature. Needs a decision per project. |
| 3 | What `.hotswap-keep` means for sync | Proposed: keep means never evicted, but still synced to Drive (so it is also a backup). A second marker for "neither" is `.hotswap-skip`. |
| 4 | Encryption of the Drive copy | Not in v1. rclone crypt would hide names and break the browse mount's usefulness. Revisit if you want it. |
| 5 | A second machine using the same Drive area | Refused in v1 by the area ID. Needs real conflict handling. |
| 6 | fanotify-based activity detection | v2. It needs root (`CAP_SYS_ADMIN`). v1 uses the process scan and mtimes. |
| 7 | Save-game backup | Separate, optional job. Not part of the eviction system. |
| 8 | Stub placeholders | Rejected, as discussed: a tiny placeholder still takes space and does not reduce usage. The lock plus the Nautilus emblem replaces it. |
| 9 | `max_container_gb = 70` | A proposed default. A 70 GB container leaves only 10 GB for everything else, so you may want it lower, such as 50. |
| 10 | The five eviction rules | Reconstructed from your earlier messages. Read the Eviction policy section and confirm it matches what you meant. |

**E. What this system does not do**

- It does not back up your whole disk.
- It does not protect against deleting something by mistake and then waiting past the 24 hour grace and the 30 day Drive trash.
- It does not make a game run faster, and it does not let a game run from Drive.
- It does not evict anything newer than `idle_days`, even if the area is full. The area can fill up, and then the daemon notifies instead of deleting.
- It is not a replacement for a proper backup of important files.
