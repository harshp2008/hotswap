"""The test sandbox: one throwaway directory per test session, `/tmp/hotswap-sandbox.XXXXXX`.

Rules (review prompt): this project only ever deletes directories it created itself, recognised by a marker file;
anything else is listed, never removed. A directory counts as ours only when ALL of these hold:

- its real path is exactly `/tmp/hotswap-sandbox.<6+ letters/digits>` (no symlink anywhere in it),
- it is a plain directory owned by the current user,
- it holds the marker `.hotswap-test-sandbox`, a regular file owned by the current user whose content names
  this very directory (a marker copied into another folder does not validate),
- it is not a mount point and no file system is mounted anywhere below it (`findmnt`).

There is no `rm -rf` on a variable path anywhere: removal is `shutil.rmtree` on a path that passed `is_ours`.

usage:  python3 -m tests.harness.sandbox create          -> prints the new sandbox path
        python3 -m tests.harness.sandbox remove PATH     -> removes PATH if it is ours, else says why not
        python3 -m tests.harness.sandbox clean [--dry]   -> removes our leftovers, lists everything else
"""
from __future__ import annotations

import glob
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile

PREFIX = "/tmp/hotswap-sandbox."
LEGACY_PREFIX = "/tmp/w11c-sandbox."        # used by this project before the rename AND by other tools: never removed
MARKER = ".hotswap-test-sandbox"
_NAME = re.compile(r"^/tmp/hotswap-sandbox\.[A-Za-z0-9_]{6,}$")


def marker_text(path: str) -> str:
    """What the marker file of a sandbox must say."""
    return f"created by the hotswap test suite for {path}\n"


def create() -> str:
    """Make a new marked sandbox and return its path."""
    p = tempfile.mkdtemp(prefix="hotswap-sandbox.", dir="/tmp")
    fd = os.open(os.path.join(p, MARKER), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(marker_text(p))
    return p


def _mounts() -> list[str]:
    r = subprocess.run(["findmnt", "-rn", "-o", "TARGET"], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError("findmnt failed: cannot prove that nothing is mounted in the sandbox")
    return [ln.replace("\\x20", " ") for ln in r.stdout.splitlines() if ln]


def is_ours(path: str) -> tuple[bool, str]:
    """(may it be removed, why not) for a path."""
    if not _NAME.match(path):
        return False, "name does not match /tmp/hotswap-sandbox.XXXXXX"
    if os.path.realpath(path) != path:
        return False, "path goes through a symlink"
    try:
        st = os.lstat(path)
    except OSError as e:
        return False, f"cannot stat: {e.strerror}"
    if not stat.S_ISDIR(st.st_mode):
        return False, "not a plain directory"
    if st.st_uid != os.getuid():
        return False, "not owned by the current user"
    mk = os.path.join(path, MARKER)
    try:
        mst = os.lstat(mk)
        if not stat.S_ISREG(mst.st_mode) or mst.st_uid != os.getuid():
            return False, "marker is not a regular file owned by the current user"
        with open(mk, "r", encoding="utf-8", errors="replace") as fh:
            if fh.read() != marker_text(path):
                return False, "marker does not name this directory"
    except FileNotFoundError:
        return False, "no hotswap marker"
    except OSError as e:
        return False, f"marker unreadable: {e.strerror}"
    try:
        for m in _mounts():
            if m == path or m.startswith(path + "/"):
                return False, f"a file system is mounted at {m}"
    except RuntimeError as e:
        return False, str(e)
    return True, ""


def _open_locked_dirs(path: str) -> None:
    """Locked (0000) test containers must be traversable before they can be removed. Never follows a symlink."""
    for dirpath, dirnames, _files in os.walk(path, followlinks=False):
        for d in dirnames:
            full = os.path.join(dirpath, d)
            try:
                if not os.path.islink(full):
                    os.chmod(full, 0o700)
            except OSError:
                pass


def remove(path: str) -> tuple[bool, str]:
    """Remove a sandbox, only if it is provably ours."""
    ok, why = is_ours(path)
    if not ok:
        return False, why
    _open_locked_dirs(path)
    ok, why = is_ours(path)                          # check again right before the removal
    if not ok:
        return False, why
    shutil.rmtree(path)
    return True, ""


def clean(dry: bool = False) -> int:
    """Remove every leftover sandbox that is ours."""
    removed = 0
    for d in sorted(glob.glob(PREFIX + "*")):
        ok, why = is_ours(d)
        if not ok:
            print(f"left alone (not ours: {why}): {d}")
            continue
        if dry:
            print(f"would remove {d}")
            removed += 1
            continue
        ok, why = remove(d)
        print(f"removed {d}" if ok else f"left alone ({why}): {d}")
        removed += ok
    for d in sorted(glob.glob(LEGACY_PREFIX + "*")):
        print(f"left alone (old prefix, shared with another tool; check by hand): {d}")
    print(f"{'would remove' if dry else 'removed'}: {removed} sandbox(es)")
    return 0


def main(argv: list[str]) -> int:
    """Command line: create, remove or clean."""
    if not argv:
        print(__doc__)
        return 2
    if argv[0] == "create":
        print(create())
        return 0
    if argv[0] == "remove" and len(argv) == 2:
        ok, why = remove(argv[1])
        if not ok:
            print(f"not removed ({why}): {argv[1]}", file=sys.stderr)
        return 0 if ok else 1
    if argv[0] == "clean":
        return clean(dry="--dry" in argv[1:])
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
