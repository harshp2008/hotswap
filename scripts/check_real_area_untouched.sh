#!/usr/bin/env bash
# READ-ONLY check that the real storage partition was not touched by test runs.
# Usage: check_real_area_untouched.sh baseline|verify
# Only runs stat / ls / findmnt / df (never writes to /mnt/hotswap).
# The baseline file lives in the repo (docs/experiments/), not on the partition.
set -u
STATE="${HOTSWAP_BASELINE_FILE:-docs/experiments/real-area-baseline.txt}"
AREA="${HOTSWAP_REAL_AREA:-/mnt/hotswap}"

snap() {
  echo "mount: $(findmnt -n -o TARGET,SOURCE,FSTYPE,OPTIONS "$AREA")"
  echo "root-stat: $(stat -c '%i %U %a mtime=%Y ctime=%Z' "$AREA")"
  echo "entries: $(ls -A "$AREA" | tr '\n' ' ')"
  echo "lost+found-stat: $(stat -c '%i %U %a mtime=%Y ctime=%Z' "$AREA/lost+found")"
  echo "used-bytes: $(df -B1 --output=used "$AREA" | tail -1 | tr -d ' ')"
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
      echo "REAL AREA UNTOUCHED (identical to baseline)"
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
