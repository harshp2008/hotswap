#!/usr/bin/env bash
# Run the whole test suite inside a throwaway sandbox and write an experiment record.
#   scripts/run_suite.sh [experiment-name] [pytest args...]
# Everything the tests create lives under `mktemp -d /tmp/w11c-sandbox.XXXXXX`; the trap removes it after a findmnt check.
# The real area (/mnt/hotswap) is only READ, by scripts/check_real_area_untouched.sh (stat/ls/findmnt/df).
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
NAME="${1:-suite}"
shift || true

SB="$(mktemp -d /tmp/w11c-sandbox.XXXXXX)"
echo "created by the hotswap test suite" >"$SB/.hotswap-test-sandbox"
cleanup() {
    case "$SB" in /tmp/w11c-sandbox.*) ;; *) echo "refusing to clean unexpected path: $SB" >&2; return 0;; esac
    # locked (0000) test containers must be traversable before they can be removed
    find "$SB" -type d ! -perm -u+rwx -exec chmod u+rwx {} + 2>/dev/null
    target="$(findmnt -T "$SB" -n -o TARGET 2>/dev/null)"
    if [ "$target" = "$SB" ] || [ "$target" = "/mnt/hotswap" ]; then
        echo "sandbox $SB is a mount point ($target): NOT removing" >&2
        return 0
    fi
    if [ -n "${HOTSWAP_KEEP_SANDBOX:-}" ]; then echo "keeping sandbox $SB" >&2; return 0; fi
    rm -rf -- "$SB"
}
trap cleanup EXIT INT TERM

cd "$HERE" || exit 2
export HOTSWAP_SANDBOX="$SB"
bash scripts/check_real_area_untouched.sh verify >"$SB/real-area-before.txt" 2>&1
BEFORE=$?

START="$(date +%s)"
python3 -m pytest tests -p no:cacheprovider --junitxml="$SB/junit.xml" "$@" 2>&1 | tee "$SB/pytest.out"
RC=${PIPESTATUS[0]}
END="$(date +%s)"

bash scripts/check_real_area_untouched.sh verify >"$SB/real-area-after.txt" 2>&1
AFTER=$?

python3 scripts/record_experiment.py --name "$NAME" --junit "$SB/junit.xml" --seconds "$((END - START))" \
    --pytest-rc "$RC" --real-before "$BEFORE" --real-after "$AFTER" --out docs/experiments
exit "$RC"
