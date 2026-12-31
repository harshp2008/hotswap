# Experiment: real restore test with Pacify, and making room for Assassin's Creed Unity

- **Date:** 2026-12-30   **Start:** 13:45 IST   **End:** open (see To do)
- **Laptop:** `harsh` (main), HP Laptop 15-fd1xxx, Intel Core Ultra 7 155H (22 threads), 22 GiB RAM, Ubuntu 24.04.5,
  GNOME Shell 46.0, kernel 7.0.0-56-generic.
- **Code:** branch `steam-onboard` at `5d12896` (the running daemon is the editable install from this checkout; no code changed).
- **Load while running:** high (other unattended runs building and testing). Timings below are not benchmarks.

## Results

| Step | Result |
| --- | --- |
| Safety copies (`~/hotswap-safety-2026-12-30`) | Pacify 119 files and its `compatdata` 769 files, checksums equal to the originals |
| Watch Dogs 2 save backup | `gdrive:Backups/WD2-saves/wd2-saves-2026-12-30.tar.gz`, `rclone check` 0 differences. The saves (12-23) were newer than the 12-20 backup |
| Pacify `verify` | OK 119 |
| Pacify `offload --force` | 118 files, 5 973 750 193 bytes freed, about 2 minutes |
| Pacify `restore` | about 22 minutes at the 5 MB/s cap |
| Pacify after restore | all 119 files identical, save data (769 files) unchanged, `verify` OK 119, Steam link intact |
| Watch Dogs 2 `preflight` | refused: names differ only by case (`system32/driverstore` and `DriverStore`) |
| Watch Dogs 2 archive | `gdrive:Backups/WD2-full/watch-dogs-2-2026-12-30.tar.zst`, 28.942 GiB, uploaded in 27 minutes |
| Archive check | downloaded and compared with the local folder (`tar --compare`), exit 0, 22.5 minutes |

## Choices, and how to undo them

- Watch Dogs 2 is kept as a plain `tar.zst` on Drive, not as a hotswap container, because preflight refuses it and nothing
  in the game's prefix was to be changed. Undo (restore):
  `rclone cat gdrive:Backups/WD2-full/watch-dogs-2-2026-12-30.tar.zst | zstd -d | tar -C /mnt/hotswap/Games -xpf -`
- The leftover Ubisoft Connect from Unity (no game running) was closed: `taskkill /IM upc.exe`, then SIGTERM.
  Undo: start the game again.

## Bugs and findings

- **Transfer cap always on:** `daemon.py` `build_remote` passes `sync.bwlimit_while_active` (5M) to every transfer, also with
  no game running. DESIGN.md says the cap is for while a game or editor is active. Not fixed (no code change in this run).
- A command guard on the laptop blocks `rm -rf`, so the owner removes the verified local copies.

## Done

- Real offload and restore of a real game, checked by checksum.
- Watch Dogs 2 on Drive and checked.

## To do

1. Owner: remove `"/mnt/hotswap/Games/Watch Dogs 2/prefix"` and `~/hotswap-safety-2026-12-30/Pacify` (both verified copies).
2. `hotswap steam add 289650` (Unity, needs 49.59 GiB; 48.57 GiB free before step 1).
3. Owner: start Unity and Pacify once. Then `hotswap steam add 289650 --delete-original`.
