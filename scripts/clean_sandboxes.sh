#!/usr/bin/env bash
# Remove leftover test sandboxes of THIS project and list everything else.
# Only /tmp/hotswap-sandbox.* directories that pass tests/harness/sandbox.py:is_ours() are removed (owner, a marker
# that names the directory, no symlink, nothing mounted inside, checked with findmnt). Directories with the old
# prefix /tmp/w11c-sandbox.* are shared with another tool and are only listed. Removal is done by the Python helper
# on a path that passed is_ours(); this script never deletes anything itself.
# usage: scripts/clean_sandboxes.sh [--dry]
set -u
cd "$(dirname "${BASH_SOURCE[0]}")/.." || exit 2
exec python3 -m tests.harness.sandbox clean "$@"
