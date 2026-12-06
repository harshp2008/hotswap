"""Test sandbox: every test area, fake Drive, DB and socket lives under one
`mktemp -d /tmp/w11c-sandbox.XXXXXX` directory (user rule). The directory is removed at the end of the session
after a `findmnt` check that it is on a normal filesystem and not a mount of something else.
Nothing in the tests may touch /mnt/hotswap; `tests/harness/sandbox.py` asserts every path is inside the sandbox.
"""
import os
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_ROOT: dict = {}


def sandbox_root() -> str:
    if "p" not in _ROOT:
        inherited = os.environ.get("HOTSWAP_SANDBOX", "")      # a crash-test child process shares its parent's sandbox
        if inherited.startswith("/tmp/w11c-sandbox.") and os.path.isdir(inherited):
            _ROOT["p"] = inherited
            _ROOT["child"] = True
            return inherited
        out = subprocess.run(["mktemp", "-d", "/tmp/w11c-sandbox.XXXXXX"], capture_output=True, text=True, check=True)
        _ROOT["p"] = out.stdout.strip()
    return _ROOT["p"]


def pytest_sessionfinish(session, exitstatus):
    p = _ROOT.get("p")
    if _ROOT.get("child"):
        return
    if not p or not p.startswith("/tmp/w11c-sandbox."):
        return
    fm = subprocess.run(["findmnt", "-T", p, "-o", "TARGET,FSTYPE", "-n"], capture_output=True, text=True)
    target = fm.stdout.split()[0] if fm.stdout.split() else "?"
    if target == p or target in ("/mnt/hotswap",):  # never delete through a mount of something else
        print(f"\nsandbox {p} is a mount point ({fm.stdout.strip()}), NOT removing", file=sys.stderr)
        return
    if os.environ.get("HOTSWAP_KEEP_SANDBOX"):
        print(f"\nkeeping sandbox {p}", file=sys.stderr)
        return
    _chmod_tree(p)
    shutil.rmtree(p, ignore_errors=True)


def _chmod_tree(p: str) -> None:
    """Locked (0000) test containers must be openable to delete them."""
    for dirpath, dirnames, _files in os.walk(p):
        for d in dirnames:
            full = os.path.join(dirpath, d)
            try:
                if not os.path.islink(full):
                    os.chmod(full, 0o700)
            except OSError:
                pass
    try:
        os.chmod(p, 0o700)
    except OSError:
        pass


@pytest.fixture(scope="session")
def sandbox():
    return sandbox_root()
