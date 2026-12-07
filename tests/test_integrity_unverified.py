"""Integrity campaign, Stage 1: B47 and "no lying records".

A file whose bytes are not verified equal to the recorded hash is never marked SYNCED. It is UNVERIFIED: its container
stays locked (PARTIAL) with ATTENTION `unverified_files`, nothing uploads it, nothing evicts it, a rebuild does not trust
it, and the next restore repairs it from Drive. The local bytes it replaces are kept aside in `<area>/.hotswap-kept/`,
never silently dropped (D40).

Throwaway areas only (fake Drive, and the real rclone binary against a local folder in the last test).
"""
import errno
import os
import sqlite3

import pytest

from hotswap.errors import HotswapError, Offline
from hotswap.lock import is_locked, window
from tests.harness.env import Env


def new_env(name="uv", **kw):
    e = Env(name=name, **kw)
    e.start()
    e.add_collection("Games")
    return e


def rot(p):
    """Bit rot: different bytes, same size, same mtime, same inode."""
    st = os.lstat(p)
    with open(p, "r+b") as fh:
        b = fh.read(8)
        fh.seek(0)
        fh.write(bytes(x ^ 0x5A for x in b))
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
    st2 = os.lstat(p)
    assert (st2.st_size, st2.st_mtime_ns, st2.st_ino) == (st.st_size, st.st_mtime_ns, st.st_ino)


def partial_with_rot(e, batch=True):
    """g1: a.bin and b.bin offloaded, z.bin stays local and then rots (stat unchanged)."""
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 3001, "z.bin": 3002})
    p = os.path.join(c["path"], "z.bin")
    good = open(p, "rb").read()
    e.svc.offload_engine.offload(c["id"], ["a.bin", "b.bin"], who="user", reason="t", rules="t")
    assert e.container(c["id"])["state"] == "PARTIAL"
    with window(c["path"]):
        rot(p)
        rotten = open(p, "rb").read()
    return c, p, good, rotten


def drive_obj(e, c, rel):
    return f"{e.area_id}/{e.svc.ctx.row(c['id'])['drive_path']}/{rel}"


def b47_state(e):
    """Reproduce B47: the corrupt file's own download fails while the rest of its batch arrives."""
    c, p, good, rotten = partial_with_rot(e)
    e.fd.fail_next("download", count=1, match="*z.bin")          # its own transfer in the batch fails
    try:
        e.restore(c["id"])
    except HotswapError:
        pass
    e.svc.run_jobs()
    return c, p, good, rotten


def objects(e):
    """Drive objects of the containers (the daemon's own state backup, `_state/`, and its history are left out)."""
    return {k: v for k, v in e.fd.all_objects().items() if "/_state/" not in "/" + k and "/.history/" not in k}


def uploads_of(e, rel):
    return [ev for ev in e.fd.events if ev[0] in ("upload", "write", "moveto", "copyto", "trash") and ev[1].endswith(rel)]


# ---- B47 itself --------------------------------------------------------------------------------------------------------
def test_b47_a_failed_redownload_of_a_corrupt_file_is_never_marked_synced():
    e = new_env()
    c, p, good, rotten = b47_state(e)
    d = e.container(c["id"])
    assert e.files(c["id"])["z.bin"] == "UNVERIFIED", "never SYNCED while its bytes do not match"
    assert d["attention"] == "unverified_files" and d["state"] == "ATTENTION"
    assert d["base_state"] == "PARTIAL" and d["locked"] and is_locked(c["path"])
    assert e.files(c["id"])["a.bin"] == "SYNCED" and e.files(c["id"])["b.bin"] == "SYNCED"   # they did arrive
    n = [x for x in e.svc.handle("notices", {})["notices"] if x["kind"] == "unverified_files"]
    assert n and "z.bin" in n[0]["message"]
    # the next restore repairs it; the rotten bytes are kept aside, not dropped
    assert e.restore(c["id"])["state"] == "done"
    assert open(p, "rb").read() == good
    assert e.files(c["id"])["z.bin"] == "SYNCED" and not e.container(c["id"])["attention"]
    kept = kept_files(e)
    assert list(kept.values()) == [rotten], kept


def kept_files(e):
    out = {}
    base = os.path.join(e.area, ".hotswap-kept")
    for dp, _dn, fs in os.walk(base):
        for f in fs:
            out[os.path.relpath(os.path.join(dp, f), base)] = open(os.path.join(dp, f), "rb").read()
    return out


# ---- (a) never uploaded over the Drive copy ----------------------------------------------------------------------------
def test_an_unverified_file_is_never_uploaded_even_when_the_lock_is_broken_by_hand():
    e = new_env()
    c, p, good, rotten = b47_state(e)
    before = objects(e)
    e.fd.events.clear()
    os.chmod(c["path"], 0o755)                                   # the user opens the folder by hand
    e.svc.tick(force_scan=True)
    e.svc.run_jobs()
    e.sync()
    e.svc.tick(force_scan=True)
    e.svc.run_jobs()
    assert is_locked(c["path"]), "the lock is put back"
    assert e.files(c["id"])["z.bin"] == "UNVERIFIED"
    assert objects(e) == before and not uploads_of(e, "z.bin")


# ---- (b) never kept as a user edit -------------------------------------------------------------------------------------
def test_an_unverified_file_edited_through_a_broken_lock_is_kept_aside_not_uploaded():
    e = new_env()
    c, p, good, rotten = b47_state(e)
    before = objects(e)
    os.chmod(c["path"], 0o755)
    with open(p, "wb") as fh:                                   # a real edit: new size and mtime
        fh.write(b"the user's own bytes")
    e.svc.tick(force_scan=True)
    assert e.files(c["id"])["z.bin"] == "UNVERIFIED", "not DIRTY"
    assert e.restore(c["id"])["state"] == "done"
    assert open(p, "rb").read() == good and e.files(c["id"])["z.bin"] == "SYNCED"
    assert b"the user's own bytes" in kept_files(e).values()
    e.sync()
    assert objects(e) == before


def test_rot_found_by_an_offload_is_unverified_not_dirty():
    """Before: the offload's re-hash marked the rotten file DIRTY, and the next sync uploaded the rot over the good
    Drive copy (the good one only in history)."""
    e = new_env()
    c = e.make("Games", "g2", {"a.bin": 4000, "z.bin": 4001})
    p = os.path.join(c["path"], "z.bin")
    good = open(p, "rb").read()
    rot(p)
    before = objects(e)
    r = e.offload(c["id"])
    assert r["state"] == "done"
    assert e.files(c["id"]) == {".hotswap-id": "SYNCED", "a.bin": "EVICTED", "z.bin": "UNVERIFIED"}
    d = e.container(c["id"])
    assert d["attention"] == "unverified_files" and d["locked"]
    e.sync()
    e.svc.tick(force_scan=True)
    e.svc.run_jobs()
    assert objects(e) == before
    assert e.restore(c["id"])["state"] == "done"
    assert open(p, "rb").read() == good
    assert e.container(c["id"])["state"] == "LOCAL" and not e.container(c["id"])["locked"]


def test_a_read_error_while_verifying_is_unverified(monkeypatch):
    from hotswap import offload as off
    e = new_env()
    c = e.make("Games", "g3", {"a.bin": 4000, "z.bin": 4001})
    real = off.md5_at

    def eio(dfd, name, *a, **k):
        if name == "z.bin":
            raise OSError(errno.EIO, "Input/output error")
        return real(dfd, name, *a, **k)
    monkeypatch.setattr(off, "md5_at", eio)
    e.offload(c["id"])
    monkeypatch.undo()
    assert e.files(c["id"])["z.bin"] == "UNVERIFIED" and e.files(c["id"])["a.bin"] == "EVICTED"
    assert os.path.lexists(p := os.path.join(c["path"], "z.bin")) or True
    with window(c["path"]):
        assert os.path.exists(p)


# ---- (c) never evicted without verification ----------------------------------------------------------------------------
def test_an_unverified_file_is_never_evicted():
    e = new_env()
    c, p, good, rotten = b47_state(e)
    with pytest.raises(HotswapError):
        e.offload(c["id"])
    e.space.extra = e.capacity                                   # the disk is full: the cleaner wants everything
    e.svc.tick(force_scan=True)
    e.svc.run_jobs()
    e.svc.handle("make-room", {"gb": 1.0, "wait": 30})
    e.space.extra = 0
    with window(c["path"]):
        assert open(p, "rb").read() == rotten
    assert e.files(c["id"])["z.bin"] == "UNVERIFIED"
    rows = e.svc.db.q("SELECT p.rel FROM plan p JOIN txns t ON t.id=p.txn_id WHERE t.kind='EVICT' AND p.rel='z.bin' "
                      "AND p.status='DONE'")
    assert not rows


# ---- (d) not trusted after a rebuild -----------------------------------------------------------------------------------
def test_an_unverified_file_is_not_trusted_after_a_rebuild():
    e = new_env()
    c, p, good, rotten = b47_state(e)
    before = objects(e)
    e.lose_database()
    e.start()
    rep = e.svc.handle("rebuild", {})
    assert any(x["id"] == c["id"] for x in rep["containers"])
    assert e.files(c["id"])["z.bin"] != "SYNCED"
    e.sync()
    assert objects(e) == before
    assert e.restore(c["id"])["state"] == "done"
    assert open(p, "rb").read() == good and e.files(c["id"])["z.bin"] == "SYNCED"
    assert rotten in kept_files(e).values()
    e.sync()
    assert objects(e) == before


def test_a_present_file_in_a_locked_container_after_a_rebuild_is_never_kept_as_an_edit():
    """Before: rebuild marked a locked container's files EVICTED; the restore's place() found the rotten file at the
    name, called it a conflict and kept it as DIRTY, to be uploaded over the good copy."""
    e = new_env()
    c, p, good, rotten = partial_with_rot(e)
    before = objects(e)
    e.lose_database()
    e.start()
    e.svc.handle("rebuild", {})
    assert e.restore(c["id"])["state"] == "done"
    assert open(p, "rb").read() == good and e.files(c["id"])["z.bin"] == "SYNCED"
    e.sync()
    assert objects(e) == before


# ---- (e) not readable while locked -------------------------------------------------------------------------------------
def test_an_unverified_file_cannot_be_read_while_its_container_is_locked():
    e = new_env()
    c, p, good, rotten = b47_state(e)
    with pytest.raises(PermissionError):
        open(p, "rb")
    e.restart()
    e.start()
    with pytest.raises(PermissionError):
        open(p, "rb")


# ---- the other ways a restore can stop with a rotten file in place -----------------------------------------------------
@pytest.mark.parametrize("how", ["network", "cancel", "crash"])
def test_a_restore_that_stops_leaves_the_rotten_file_unverified(monkeypatch, how):
    e = new_env(cfg={"sync": {"batch_files": 1}})
    c, p, good, rotten = partial_with_rot(e)
    prep = e.svc.restore_engine.prepare(c["id"])
    assert prep.corrupt == ["z.bin"]

    class Crash(BaseException):
        pass
    from hotswap.events import CancelToken
    token = CancelToken()
    if how == "cancel":
        token.cancel()
    else:
        def stop(*a, **k):
            raise Offline("gone") if how == "network" else Crash()
        monkeypatch.setattr(e.fd, "download_many", stop)
    try:
        e.svc.restore_engine.run(c["id"], prep, who="user", reason="t", cancel=token)
    except (Offline, Crash):
        pass
    monkeypatch.undo()
    e.restart()
    e.start()
    assert e.files(c["id"])["z.bin"] == "UNVERIFIED"
    assert e.container(c["id"])["attention"] == "unverified_files"
    e.svc.run_jobs()
    if e.container(c["id"])["base_state"] != "LOCAL":
        assert e.restore(c["id"])["state"] == "done"
    assert open(p, "rb").read() == good and e.files(c["id"])["z.bin"] == "SYNCED"


def test_a_database_from_before_the_unverified_state_is_migrated():
    e = new_env()
    c = e.make("Games", "g9", {"a.bin": 100})
    e.svc.close()
    db = os.path.join(e.state, "state.db")
    con = sqlite3.connect(db)
    # build a v1 files table by hand: the CHECK without UNVERIFIED and without the new columns
    con.executescript("""
        PRAGMA foreign_keys=OFF;
        ALTER TABLE files RENAME TO files_v2;
        CREATE TABLE files(
          id INTEGER PRIMARY KEY,
          container_id TEXT NOT NULL REFERENCES containers(id) ON DELETE CASCADE,
          rel TEXT NOT NULL,
          type TEXT NOT NULL DEFAULT 'file' CHECK(type IN ('file','symlink')),
          size INTEGER NOT NULL DEFAULT 0,
          mtime_ns INTEGER NOT NULL DEFAULT 0,
          inode INTEGER NOT NULL DEFAULT 0,
          mode INTEGER NOT NULL DEFAULT 420,
          local_md5 TEXT, drive_md5 TEXT, link_target TEXT,
          state TEXT NOT NULL CHECK(state IN ('NEW','DIRTY','SYNCED','EVICTING','EVICTED','RESTORING','USER_DELETED','LOST')),
          verified_at REAL, deleted_at REAL, error TEXT,
          UNIQUE(container_id, rel));
        INSERT INTO files SELECT id,container_id,rel,type,size,mtime_ns,inode,mode,local_md5,drive_md5,link_target,state,
          verified_at,deleted_at,error FROM files_v2;
        DROP TABLE files_v2;
        UPDATE meta SET value='1' WHERE key='schema_version';
    """)
    con.commit()
    con.close()
    e.restart()
    e.start()
    assert e.svc.db.get_meta("schema_version") == "2"
    rid = e.svc.db.one("SELECT id FROM files WHERE container_id=? AND rel='a.bin'", (c["id"],))["id"]
    e.svc.ctx.journal.set_file_state(rid, "UNVERIFIED")                 # the new CHECK accepts it
    assert e.files(c["id"])["a.bin"] == "UNVERIFIED"
