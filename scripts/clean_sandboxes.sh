#!/usr/bin/env bash
# Remove leftover test sandboxes: only real directories named /tmp/w11c-sandbox.* that belong to the current user
# AND contain the marker file .hotswap-test-sandbox written by this project's test suite (other tools use the same prefix).
# Before each removal: it must not be a symlink or a mount point (findmnt), and locked (0000) test folders are opened first.
# usage: scripts/clean_sandboxes.sh [--dry]
set -u
DRY=0
[ "${1:-}" = "--dry" ] && DRY=1
n=0
for d in /tmp/w11c-sandbox.*; do
    [ -e "$d" ] || continue
    [ -d "$d" ] && [ ! -L "$d" ] || { echo "skip (not a plain directory): $d"; continue; }
    [ "$(stat -c %u "$d")" = "$(id -u)" ] || { echo "skip (not mine): $d"; continue; }
    [ -f "$d/.hotswap-test-sandbox" ] || { echo "skip (no hotswap marker, not ours): $d"; continue; }
    target="$(findmnt -T "$d" -n -o TARGET 2>/dev/null)"
    if [ "$target" = "$d" ] || [ "$target" = "/mnt/hotswap" ]; then
        echo "skip (mount point $target): $d"
        continue
    fi
    if [ "$DRY" = 1 ]; then echo "would remove $d ($(du -sh "$d" 2>/dev/null | cut -f1))"; n=$((n + 1)); continue; fi
    find "$d" -type d ! -perm -u+rwx -exec chmod u+rwx {} + 2>/dev/null
    rm -rf -- "$d" && n=$((n + 1))
done
echo "$([ "$DRY" = 1 ] && echo would\ remove || echo removed): $n sandbox(es)"
