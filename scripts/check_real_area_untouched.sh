#!/usr/bin/env bash
# READ-ONLY check that the real storage partition was not touched by test runs.
# Usage: check_real_area_untouched.sh baseline|verify
# Only runs stat / ls / findmnt (never writes to /mnt/hotswap).
# The baseline file lives in the repo (docs/experiments/), not on the partition.
#
# The owner keeps a folder of their own at the top, _unmanaged, which changes all the time (D73). It is never opened,
# and nothing that it changes is compared: not its name in the list, not the top folder's times, not the used bytes.
# Compared: the mount; the top folder's inode, owner and mode; every other name at the top; lost+found and its times.
set -u
STATE="${HOTSWAP_BASELINE_FILE:-docs/experiments/real-area-baseline.txt}"
AREA="${HOTSWAP_REAL_AREA:-/mnt/hotswap}"

snap() {
  echo "mount: $(findmnt -n -o TARGET,SOURCE,FSTYPE,OPTIONS "$AREA")"
  echo "root-stat: $(stat -c '%i %U %a' "$AREA")"
  # one name per line, quoted, so that only a name that is exactly _unmanaged is left out
  echo "entries: $(ls -A -1 --quoting-style=c "$AREA" | grep -vxF '"_unmanaged"' | tr '\n' ' ')"
  echo "lost+found-stat: $(stat -c '%i %U %a mtime=%Y ctime=%Z' "$AREA/lost+found")"
}

case "${1:-}" in
  baseline)
    snap > "$STATE"
    echo "baseline written to $STATE"
    cat "$STATE"
    ;;
  verify)
    snap > "$STATE.now"
    if diff -u "$STATE" "$STATE.now"; then
      echo "REAL AREA UNTOUCHED (identical to baseline; _unmanaged not looked at)"
      rm -f -- "$STATE.now"
      exit 0
    else
      echo "REAL AREA DIFFERS FROM BASELINE"
      exit 1
    fi
    ;;
  *)
    echo "usage: $0 baseline|verify"
    exit 2
    ;;
esac
