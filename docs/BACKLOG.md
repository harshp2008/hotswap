
## One-step setup with the launcher on the hotswap drive (Harsh, 29 Dec 2026)
An installer for this layout: put Heroic (or another launcher) on the same drive as hotswap, and link Steam and other game paths automatically, so new installs just work without manual steps. Approach not yet decided.

## Make room before a download (Harsh, 29 Dec 2026)
Know the install size first, free space before the download starts, offload long-idle games without asking, ask before offloading recent ones, keep a 10-15 GB buffer for downloads, and refuse early what can never fit. Idea to try: `hotswap install <appid>` using `aurelia install --dry-run --json` for the size.

## Say so when Drive is full (trust check, 31 Dec 2026)
When Drive refuses an upload with `storageQuotaExceeded`, the sync job retries quietly and no notice is raised (campaign 4, s14b). Classify it in `rclone._classify` and raise one notice with the Drive numbers. Not urgent: Drive has 4.66 TiB free.

## Large files survive a dropped link without starting again (trust check, 31 Dec 2026)
rclone does not resume a file on Drive, so a transfer cut at 90 % starts that file from zero (up to 1 h 25 min for the 99.7 GB disk image). Options: split very large files into parts on Drive, or move them with a resumable upload outside rclone. Measure first.
