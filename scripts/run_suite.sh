#!/usr/bin/env bash
# Run the whole test suite inside a throwaway sandbox and write an experiment record.
#   scripts/run_suite.sh [experiment-name] [pytest args...]
# Everything the tests create lives under /tmp/hotswap-sandbox.XXXXXX, made by tests/harness/sandbox.py with a marker
# that names it. The trap asks the same helper to remove it, which it does only if the directory is provably ours
# (marker, owner, no symlink, nothing mounted inside: findmnt). This script never deletes a variable path itself.
# The real area (/mnt/hotswap) is only READ, by scripts/check_real_area_untouched.sh (stat/ls/findmnt/df).
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
NAME="${1:-suite}"
shift || true

cd "$HERE" || exit 2
SB="$(python3 -m tests.harness.sandbox create)" || exit 2
cleanup() {
    if [ -n "${HOTSWAP_KEEP_SANDBOX:-}" ]; then echo "keeping sandbox $SB" >&2; return 0; fi
    (cd "$HERE" && python3 -m tests.harness.sandbox remove "$SB")
}
trap cleanup EXIT INT TERM

export HOTSWAP_SANDBOX="$SB"
bash scripts/check_real_area_untouched.sh verify >"$SB/real-area-before.txt" 2>&1
BEFORE=$?
bash scripts/check_real_home_untouched.sh verify >"$SB/real-home-before.txt" 2>&1
HOME_BEFORE=$?

START="$(date +%s)"
python3 -m pytest tests -p no:cacheprovider --junitxml="$SB/junit.xml" "$@" 2>&1 | tee "$SB/pytest.out"
RC=${PIPESTATUS[0]}
END="$(date +%s)"

bash scripts/check_real_area_untouched.sh verify >"$SB/real-area-after.txt" 2>&1
AFTER=$?
bash scripts/check_real_home_untouched.sh verify >"$SB/real-home-after.txt" 2>&1
HOME_AFTER=$?

python3 scripts/record_experiment.py --name "$NAME" --junit "$SB/junit.xml" --seconds "$((END - START))" \
    --pytest-rc "$RC" --real-before "$BEFORE" --real-after "$AFTER" \
    --home-before "$HOME_BEFORE" --home-after "$HOME_AFTER" --out docs/experiments
exit "$RC"
