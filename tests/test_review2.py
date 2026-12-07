"""Second independent review (branch review2): attacks on the phase 6b paths (batched verify-before-delete, offline
detection, go-live) and on the phase 5b hooks. Each test names the invariant it attacks; the regression tests for the
bugs found here are marked with their B number (docs/BUGS.md).

Everything runs on throwaway areas under the sandbox with the fake Drive, a throwaway HOME / XDG_* (conftest.py), and
real child processes where a script is executed.
"""
import os
import random
import resource
import time

import pytest

from hotswap import faults
from hotswap.errors import HotswapError
from tests.harness.env import Env


def code(fn, *a, **k):
    try:
        fn(*a, **k)
    except HotswapError as x:
        return x.code
    return None


def read(p):
    with open(p, "rb") as fh:
        return fh.read()


def write(p, data: bytes):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as fh:
        fh.write(data)


@pytest.fixture
def e():
    env = Env(name="rv2")
    env.start()
    env.add_collection("Games")
    yield env
    faults.set_hook(None)


def drive_has(e, cid, rel) -> bool:
    c = e.svc.ctx.row(cid)
    return any(x.path == rel for x in e.svc.ctx.store.lsjson(c["drive_path"], recursive=True) if not x.is_dir)


# ---- B32: an error in the middle of a delete batch ------------------------------------------------------------------------

def _fail_at(name: str, n: int, exc: Exception):
    seen = {"n": 0}

    def hook(point):
        if point == name:
            seen["n"] += 1
            if seen["n"] == n:
                raise exc
    return hook


@pytest.mark.parametrize("exc", [OSError(5, "Input/output error"), FileNotFoundError(2, "No such file or directory")])
def test_b32_error_mid_batch_never_marks_an_unlinked_file_synced(e, exc):
    """Invariant: a row says SYNCED only while the local file exists. Attack: the first file of a delete batch is
    unlinked, then an OSError (a read error, or the next file vanishing between its lstat and its open) escapes
    `_one` for the second file. Before the fix the abort put EVICTING back to SYNCED for EVERY pending row, so the
    unlinked file became SYNCED-but-absent; the next scan called that a user deletion and, after the grace period,
    moved its Drive copy out of the live path (history)."""
    files = {f"f{i:02d}.bin": 2000 + i for i in range(12)}      # 12 files: one loss stays under the mass-delete guard
    c = e.make("Games", "g1", files)
    faults.set_hook(_fail_at("evict.before_unlink", 2, exc))
    try:
        e.offload("g1")
    finally:
        faults.set_hook(None)
    st = e.files("g1")
    for rel in files:
        with _window(c["path"]):
            present = os.path.lexists(os.path.join(c["path"], rel))
        if not present:
            assert st[rel] == "EVICTED", f"{rel} was unlinked but its row says {st[rel]}"
    assert any(v == "EVICTED" for v in st.values()), st
    # the next scans and the user-delete propagation must not treat the offloaded file as a user deletion
    e.svc.handle("scan", {})
    e.clock.advance(seconds=(e.svc.cfg.sync.delete_grace_hours + 1) * 3600)
    e.svc.tick(force_scan=True)
    e.svc.sync.propagate_user_deletes()
    for rel, s in e.files("g1").items():
        assert s != "USER_DELETED", (rel, e.files("g1"))
        assert drive_has(e, c["id"], rel), f"{rel}: its Drive copy left the live path"
    # and the container comes back whole
    e.restore("g1")
    with _window(c["path"]):
        assert sorted(os.listdir(c["path"])) == sorted([".hotswap-id", *files])
        for rel in files:
            assert os.path.getsize(os.path.join(c["path"], rel)) == files[rel]


def test_b32_error_after_an_unlink_counts_the_file_as_offloaded(e):
    """The error comes after the unlink of the first file (inside `_one`): that file is gone and Drive holds the
    verified copy, so it is EVICTED, never SYNCED."""
    files = {f"f{i:02d}.bin": 2000 + i for i in range(6)}
    e.make("Games", "g1", files)
    faults.set_hook(_fail_at("evict.after_unlink", 1, OSError(5, "Input/output error")))
    try:
        e.offload("g1")
    finally:
        faults.set_hook(None)
    st = {k: v for k, v in e.files("g1").items() if k in files}
    assert "SYNCED" not in st.values() or all(
        v != "SYNCED" or os.path.lexists(os.path.join(e.container("g1")["path"], k)) for k, v in st.items()), st
    assert list(st.values()).count("EVICTED") >= 1, st


def test_b32_abort_outside_a_file_leaves_the_gone_files_to_recovery(e, monkeypatch):
    """The commit of a delete batch itself fails (after its unlinks). The abort must not call the unlinked files
    SYNCED: they stay EVICTING with an open transaction, and crash recovery marks them EVICTED against Drive."""
    files = {f"f{i:02d}.bin": 2000 + i for i in range(6)}
    c = e.make("Games", "g1", files)
    real = e.svc.ctx.journal.mark_done
    calls = {"n": 0}

    def boom(tid, rels):
        calls["n"] += 1
        if rels:
            raise RuntimeError("database went away")
        return real(tid, rels)
    monkeypatch.setattr(e.svc.ctx.journal, "mark_done", boom)
    e.offload("g1")
    monkeypatch.setattr(e.svc.ctx.journal, "mark_done", real)
    st = e.files("g1")
    with _window(c["path"]):
        gone = [r for r in files if not os.path.lexists(os.path.join(c["path"], r))]
    assert gone, "the batch should have unlinked files before the commit failed"
    for r in gone:
        assert st[r] != "SYNCED", (r, st)
    e.restart()
    e.start()
    st = e.files("g1")
    for r in gone:
        assert st[r] == "EVICTED", (r, st)
    e.svc.handle("scan", {})
    assert "USER_DELETED" not in e.files("g1").values()
    e.restore("g1")
    with _window(c["path"]):
        for rel in files:
            assert os.path.getsize(os.path.join(c["path"], rel)) == files[rel]


def test_b32_unreadable_file_at_verification_stays_and_the_others_go(e, monkeypatch):
    """A read error on one file while everything is verified must not fail the whole offload: that file stays
    (SYNCED, untouched) and the others are offloaded."""
    import hotswap.offload as off
    files = {f"f{i:02d}.bin": 2000 + i for i in range(5)}
    c = e.make("Games", "g1", files)
    real = off.md5_at

    def md5_at(dfd, name, *a, **k):
        if name == "f02.bin":
            raise PermissionError(13, "Permission denied")
        return real(dfd, name, *a, **k)
    monkeypatch.setattr(off, "md5_at", md5_at)
    r = e.offload("g1")
    assert r["result"]["files"] == 4 and [x[0] for x in r["result"]["cancelled"]] == ["f02.bin"], r
    st = e.files("g1")
    assert st["f02.bin"] == "SYNCED" and [st[k] for k in files if k != "f02.bin"] == ["EVICTED"] * 4, st
    with _window(c["path"]):
        assert read(os.path.join(c["path"], "f02.bin"))


# ---- B33: entries the walk cannot represent were hidden inside the lock ----------------------------------------------------

def _make_bad_name(root):
    write(os.path.join(root, "notes\tfrom the web.txt"), b"only copy of this text")
    return ["notes\tfrom the web.txt"]


def _make_unreadable_dir(root):
    write(os.path.join(root, "saves", "slot1.sav"), b"only copy of this save")
    os.chmod(os.path.join(root, "saves"), 0)
    return ["saves"]


def _make_too_deep(root):
    from hotswap.scan import MAX_DEPTH
    rel = "/".join(["d"] * (MAX_DEPTH + 1))
    write(os.path.join(root, rel, "deep.txt"), b"only copy, too deep to sync")
    return [rel]


@pytest.mark.parametrize("make", [_make_bad_name, _make_unreadable_dir, _make_too_deep], ids=["bad_name", "unreadable_dir", "too_deep"])
@pytest.mark.parametrize("when", ["before_offload", "during_offboard"])
def test_b33_offload_never_locks_in_an_entry_that_cannot_be_synced(e, make, when, monkeypatch):
    """Invariant: a container is locked and called offloaded only when everything in it is known and on Drive (B19).
    Attack: an entry the walk cannot represent - a name with a control character (B24: Drive cannot keep it), a
    folder the daemon cannot read, a file deeper than MAX_DEPTH - appears after registration, either before the
    offload or while offboard.sh runs (between the last scan and the lock). The scan skips such entries (only a
    notice), so before the fix the offload locked the container with the only copy hidden inside, the container
    showed OFFLOADED, and nothing would ever sync it."""
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 2500})
    made = []
    if when == "before_offload":
        made = make(c["path"])
    else:
        real = e.svc.ctx.hooks.offboard

        def offboard(cid, reason):
            made.extend(make(c["path"]))
            return real(cid, reason)
        monkeypatch.setattr(e.svc.ctx.hooks, "offboard", offboard)
    try:
        e.offload("g1")
        cont = e.container("g1")
        assert cont["state"] == "LOCAL" and not cont["locked"], cont
        assert os.lstat(c["path"]).st_mode & 0o777 != 0, "the container was left locked"
        assert {k: v for k, v in e.files("g1").items() if k != ".hotswap-id"} == {"a.bin": "SYNCED", "b.bin": "SYNCED"}
    finally:
        for m in made:
            p = os.path.join(c["path"], m)
            if os.path.isdir(p):
                os.chmod(p, 0o755)
    assert os.path.lexists(os.path.join(c["path"], made[0]))


class _window:
    """Look inside a possibly locked container from the test (as the daemon's own window does)."""

    def __init__(self, path):
        self.path = path
        self.mode = None

    def __enter__(self):
        self.mode = os.lstat(self.path).st_mode & 0o7777
        if self.mode == 0:
            os.chmod(self.path, 0o700)
        return self

    def __exit__(self, *a):
        if self.mode == 0:
            os.chmod(self.path, 0)
        return False
