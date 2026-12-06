#!/usr/bin/env bash
# READ-ONLY: a listing of the real ~/.local/share/applications, ~/.local/bin and the hotswap data/state/config folders.
#   check_real_home_untouched.sh baseline|verify     (baseline file: docs/experiments/real-home-baseline.txt)
# Writes only the baseline file inside this repo; never writes into the home folders it looks at.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STATE="${HOTSWAP_HOME_BASELINE_FILE:-$HERE/docs/experiments/real-home-baseline.txt}"
cd "$HERE" || exit 2
case "${1:-}" in
  baseline)
    python3 -m tests.harness.realhome --list > "$STATE"
    echo "baseline: $(sha256sum < "$STATE" | cut -c1-16) ($(wc -l < "$STATE") entries) -> $STATE"
    ;;
  verify)
    python3 -m tests.harness.realhome --list > "$STATE.now"
    if diff -u "$STATE" "$STATE.now"; then
      echo "REAL HOME (launchers, ~/.local/bin, hotswap folders) UNTOUCHED"
      rm -f -- "$STATE.now"
      exit 0
    else
      echo "REAL HOME DIFFERS FROM BASELINE"
      exit 1
    fi
    ;;
  *)
    echo "usage: $0 baseline|verify"
    exit 2
    ;;
esac
