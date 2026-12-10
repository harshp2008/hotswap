"""B80 for a container that is already locked (PARTIAL).

An offload of more of a PARTIAL container verified a file, found it missing on Drive, marked it DIRTY inside the lock
(where nothing is ever synced) and deleted the others; for a file whose Drive copy has another MD5 it deleted the
others as well. Now the whole offload is cancelled before any delete and the container stays exactly as it was: PARTIAL,
locked, every row SYNCED or EVICTED as before. The file Drive lacks is remembered on its row (`files.error`); once the
container is open again a scan makes it DIRTY and the sync uploads it (the same rule as D67).

Throwaway areas and the fake Drive only; every "killed" is a real SIGKILL in a child process.
"""
import hashlib
import os

import pytest

from hotswap import faults
from hotswap.lock import is_locked
from tests.test_integrity_faults import _crash_child, new_env, tree

FILES = {"a.bin": 5000, "b.bin": 3000, "c.bin": 3000, "d.bin": 2000}


def md5(b: bytes) -> str:
    return hashlib.md5(b, usedforsecurity=False).hexdigest()


def dobj(e, c, rel):
    return f"{e.area_id}/{e.svc.ctx.row(c['id'])['drive_path']}/{rel}"


def partial():
    """A PARTIAL container: a.bin is offloaded; b, c and d are local and SYNCED inside the lock."""
    e = new_env("b80p")
    c = e.make("Games", "g1", FILES)
    want = tree(e, c)
    e.svc.offload_engine.offload(c["id"], ["a.bin"], who="user", reason="t", rules="t")
    assert e.container(c["id"])["base_state"] == "PARTIAL" and is_locked(c["path"])
    return e, c, want


def picture(e, c):
    """Everything an offload could change: rows, states, lock, bytes, and what is on Drive."""
    r = e.svc.ctx.row(c["id"])
    return {"files": e.files(c["id"]), "state": r["state"], "locked": r["locked"], "saved": r["saved_mode"],
            "mode": oct(os.lstat(c["path"]).st_mode), "generation": r["generation"], "tree": tree(e, c),
            "drive": {k: v for k, v in e.fd.all_objects().items() if k.startswith(dobj(e, c, ""))}}


def no_dirty_in_the_lock(e, c):
    assert is_locked(c["path"]) and e.svc.ctx.row(c["id"])["state"] == "PARTIAL"
    bad = {k: s for k, s in e.files(c["id"]).items() if s in ("NEW", "DIRTY", "EVICTING")}
    assert not bad, bad
    assert e.svc.db.scalar("SELECT COUNT(*) FROM txns WHERE status='PLANNED'", (), 0) == 0


def try_offload(e, c):
    return e.svc.offload_engine.offload(c["id"], None, who="user", reason="t", rules="t")


def recover(e):
    e.restart()
    e.start()
    e.svc.run_jobs()


def break_drive(e, c, how):
    """Make Drive not vouch for b.bin. Returns what undoes it (a listing that was stale is right again)."""
    k = dobj(e, c, "b.bin")
    if how == "missing":
        e.fd.delete_raw(k)
    elif how == "wrong md5":
        e.fd.put_raw(k, b"x" * 3000)                       # the same size
    elif how == "stale listing":
        real = e.fd.lsjson
        e.fd.lsjson = lambda path="", recursive=False: [x for x in real(path, recursive) if not x.path.endswith("b.bin")]
        return lambda: setattr(e.fd, "lsjson", real)
    return lambda: None


# ---- cancelled before any delete, the container exactly as it was ----------------------------------------------------------
@pytest.mark.parametrize("how, code", [("missing", "upload_first"), ("stale listing", "upload_first"),
                                       ("wrong md5", "drive_changed")])
def test_the_offload_is_cancelled_before_any_delete_and_the_container_is_as_it_was(how, code):
    e, c, _ = partial()
    back = break_drive(e, c, how)
    before = picture(e, c)
    unlinked = []
    faults.set_hook(lambda n: unlinked.append(n) if n == "evict.before_unlink" else None)
    try:
        r = try_offload(e, c)
    finally:
        faults.set_hook(None)
        back()
    assert r.get("refused") == code and r["files"] == ["b.bin"], r
    assert unlinked == []
    after = picture(e, c)
    assert after == before
    no_dirty_in_the_lock(e, c)
    n = [x for x in e.svc.handle("notices", {})["notices"] if x["severity"] == "urgent"
         and x["container_id"] == c["id"] and "b.bin" in x["message"]]
    assert n, "you are told which file it is"


@pytest.mark.parametrize("fault", ["listing fails", "offline"])
def test_drive_down_during_the_verify_leaves_the_container_as_it_was(fault):
    e, c, want = partial()
    before = picture(e, c)

    def hook(name):
        if name == "evict.after_evicting_marks":
            if fault == "offline":
                e.fd.offline = True
            else:
                e.fd.fail_next("lsjson", count=5)
    faults.set_hook(hook)
    try:
        with pytest.raises(Exception):
            try_offload(e, c)
    finally:
        faults.set_hook(None)
        e.fd.offline = False
        e.fd._fail.clear()
    assert picture(e, c) == before
    no_dirty_in_the_lock(e, c)
    assert e.restore(c["id"])["state"] == "done" and tree(e, c) == want


def test_drive_down_before_the_offload_refuses_it():
    e, c, _ = partial()
    before = picture(e, c)
    e.fd.offline = True
    with pytest.raises(Exception):
        try_offload(e, c)
    e.fd.offline = False
    assert picture(e, c) == before


# ---- real kills ---------------------------------------------------------------------------------------------------------------
POINTS = ["evict.after_lock#1", "evict.after_evicting_marks#1", "evict.after_verify_all#1", "evict.after_cancel#1"]


@pytest.mark.parametrize("point", POINTS)
@pytest.mark.parametrize("how", ["missing", "wrong md5"])
def test_killed_on_the_way_to_the_cancel(how, point):
    e, c, _ = partial()
    break_drive(e, c, how)
    before = picture(e, c)
    _crash_child(e, "offload", c["id"], point)
    recover(e)
    no_dirty_in_the_lock(e, c)
    after = picture(e, c)
    assert after["tree"] == before["tree"] and after["files"] == before["files"] and after["drive"] == before["drive"]


@pytest.mark.parametrize("point", ["evict.after_evicting_marks#1", "evict.after_verify_all#1"])
def test_killed_and_drive_down_at_the_next_start(point):
    e, c, want = partial()
    e.fd.delete_raw(dobj(e, c, "b.bin"))
    before = picture(e, c)
    _crash_child(e, "offload", c["id"], point)
    e.restart()
    e.fd.offline = True
    e.start()
    e.svc.run_jobs()
    no_dirty_in_the_lock(e, c)
    assert picture(e, c)["tree"] == before["tree"]
    e.fd.offline = False
    recover(e)
    no_dirty_in_the_lock(e, c)
    assert e.restore(c["id"])["state"] == "done" and tree(e, c) == want


# ---- and then: a restore plus a sync puts the file on Drive ---------------------------------------------------------------
@pytest.mark.parametrize("killed", [False, True])
def test_after_a_restore_the_missing_file_is_uploaded_again(killed):
    e, c, want = partial()
    k = dobj(e, c, "b.bin")
    e.fd.delete_raw(k)
    if killed:
        _crash_child(e, "offload", c["id"], "evict.after_verify_all#1")
        recover(e)
    else:
        try_offload(e, c)
    recover(e)                                             # remembered in the database, not in memory
    assert e.restore(c["id"])["state"] == "done"
    assert e.container(c["id"])["state"] == "LOCAL" and tree(e, c) == want
    e.sync(c["id"])
    assert e.fd.all_objects().get(k) == md5(want["b.bin"])
    assert set(e.files(c["id"]).values()) == {"SYNCED"} and e.fd.violations == []
    assert try_offload(e, c)["state"] == "OFFLOADED"
    assert e.restore(c["id"])["state"] == "done" and tree(e, c) == want


def test_after_a_stale_listing_the_same_offload_simply_works():
    e, c, want = partial()
    back = break_drive(e, c, "stale listing")
    assert try_offload(e, c).get("refused") == "upload_first"
    back()
    assert try_offload(e, c)["state"] == "OFFLOADED"
    sent = []

    def count(local, path):
        sent.append(path)
        e.fd.on_upload = count                             # the fake forgets its hook at every call
    e.fd.on_upload = count
    assert e.restore(c["id"])["state"] == "done" and tree(e, c) == want
    e.sync(c["id"])
    assert not [p for p in sent if p.endswith(".bin")] and set(e.files(c["id"]).values()) == {"SYNCED"}


def test_the_cleaner_does_not_hash_the_same_container_again_every_minute():
    """It picks a PARTIAL container first. Before, the DIRTY row made it skip the container ("unverified"); the file
    Drive lacks still does, until you restore the container or offload it yourself."""
    e, c, _ = partial()
    e.fd.delete_raw(dobj(e, c, "b.bin"))
    try_offload(e, c)
    v = next(x for x in e.svc.views() if x.id == c["id"])
    assert v.unverified
    n = e.fd.calls["lsjson"]
    plan = e.svc.handle("make-room", {"bytes": 10 ** 9, "absolute": False, "wait": 60})
    e.svc.run_jobs()
    assert not [a for a in (plan.get("result") or {}).get("actions", []) if a.get("container") == "g1"], plan
    assert e.fd.calls["lsjson"] == n


def test_an_open_container_is_cancelled_as_before():
    e = new_env("b80o")
    c = e.make("Games", "g1", FILES)
    e.fd.delete_raw(dobj(e, c, "b.bin"))
    r = try_offload(e, c)
    assert r["refused"] == "upload_first" and e.files(c["id"])["b.bin"] == "DIRTY"
    assert e.container(c["id"])["state"] == "LOCAL" and not is_locked(c["path"])


# ---- a listing that goes wrong only after the verify -----------------------------------------------------------------------
@pytest.mark.parametrize("batch", [1, 100])
def test_a_file_that_goes_missing_after_the_verify_is_not_dirty_in_the_lock_and_ends_the_offload(batch):
    e, c, want = partial()
    e.svc.offload_engine.batch_files = batch

    def hook(name):
        if name == "evict.after_verify_all":
            e.fd.delete_raw(dobj(e, c, "b.bin"))
    faults.set_hook(hook)
    try:
        try_offload(e, c)
    finally:
        faults.set_hook(None)
    no_dirty_in_the_lock(e, c)
    assert e.files(c["id"])["b.bin"] == "SYNCED"
    assert [s for s in e.files(c["id"]).values()].count("EVICTED") == 1, "nothing more is deleted after it"
    assert e.restore(c["id"])["state"] == "done" and tree(e, c) == want
    e.sync(c["id"])
    assert e.fd.all_objects().get(dobj(e, c, "b.bin")) == md5(want["b.bin"])
