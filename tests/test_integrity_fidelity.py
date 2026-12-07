"""Integrity campaign, Stage 2: round-trip fidelity.

A container goes to Drive and comes back. Everything that describes it must come back as it was, not only the bytes:
type, permission bits, size, SHA-256, mtime (files, folders, symlinks, the container folder itself), symlink target,
extended attributes (user.* and POSIX ACLs), sparseness. What cannot come back (a hard link, a FIFO, an attribute an
unprivileged daemon cannot set) is refused: at registration, and when it appears later, before anything is deleted.

The full manifest is `tests.harness.fidelity.manifest`; `compare` lists every difference.
Throwaway areas only: the fake Drive, and the real rclone binary against a local folder.
"""
import os
import random

import pytest

from hotswap.errors import Refused
from hotswap.lock import is_locked, window
from hotswap.rclone import RcloneRemote
from tests.harness import fidelity as F
from tests.harness.env import MB, Env


def world(name, capacity_mb=256, remote=None, **kw):
    e = Env(name=name, capacity_mb=capacity_mb, **kw)
    if remote == "rclone":
        e.fd = RcloneRemote(os.path.join(e.root, "rclone-remote"), tpslimit=100)
        e.restart()
    e.start()
    e.add_collection("Games")
    return e


def nasty(e, name="g1", **kw):
    """Build the nasty tree, register it, sync it. Returns (container, the full manifest before anything moved)."""
    root = os.path.join(e.area, "Games", name)
    made = F.nasty_tree(root, random.Random(7), **kw)
    assert {"exec", "symlinks", "mtimes", "dir_mtimes", "sparse", "xattrs"} <= set(made), made
    r = e.svc.handle("register", {"path": root})
    cid = r["container"]["id"]
    back = e.clock.now() - 40 * 86400
    e.svc.db.update("containers", "id", cid, registered_at=back, last_change_seen=back - 3600)
    before = F.manifest(root)              # after registration: the .hotswap-id marker changed the folder's own time
    e.sync(cid)
    assert set(e.files(cid).values()) == {"SYNCED"}, e.files(cid)
    assert F.manifest(root) == before, "a sync changes nothing on the local side"
    return {"id": cid, "path": root}, before


def same(c, before):
    with window(c["path"]) if is_locked(c["path"]) else _null():
        pass
    diffs = F.compare(before, F.manifest(c["path"]))
    assert diffs == [], "\n".join(map(repr, diffs[:20]))


def refused(res, code="unsyncable"):
    """The job's result: an offload that was refused before it began."""
    assert res["state"] == "failed" and res["error"]["code"] == code, res
    return res["error"]


class _null:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


# ---- the four round trips ---------------------------------------------------------------------------------------------
def test_whole_container_round_trip_keeps_every_recorded_property():
    e = world("fidw")
    c, before = nasty(e)
    assert e.offload(c["id"])["state"] == "done"
    assert e.container(c["id"])["state"] == "OFFLOADED"
    assert e.restore(c["id"])["state"] == "done"
    assert e.container(c["id"])["state"] == "LOCAL" and not is_locked(c["path"])
    same(c, before)
    st = os.lstat(os.path.join(c["path"], "disk/sparse.img"))
    assert st.st_blocks * 512 <= 2 * MB, "the restored disk image has its holes back"
    assert e.svc.ctx.idle_days(e.svc.ctx.row(c["id"])) < 1, "old mtimes do not make a just-restored container idle"
    assert not [n for n in e.svc.ctx.db.q("SELECT kind FROM notices") if n["kind"] == "restore_fidelity"]


def test_partial_offload_then_restore_keeps_every_recorded_property():
    e = world("fidp")
    c, before = nasty(e)
    some = ["bin/game.x86_64", "disk/sparse.img", "times/past.sav", "names/with space.txt", "modes/readonly",
            "a/b/c/d/deep.txt", "empty.dat"]
    e.svc.offload_engine.offload(c["id"], some, who="user", reason="t", rules="t")
    assert e.container(c["id"])["state"] == "PARTIAL"
    assert {r: s for r, s in e.files(c["id"]).items() if r in some} == dict.fromkeys(some, "EVICTED")
    assert e.restore(c["id"])["state"] == "done"
    same(c, before)


def test_make_room_then_restore_keeps_every_recorded_property():
    e = world("fidm")
    c, before = nasty(e, future=False)      # a 2040 mtime makes a container never idle: make-room would skip it
    e.clock.advance(minutes=40 * 1440)      # the fixture's files were written just now
    e.svc.handle("make-room", {"gb": 0.249, "wait": 60})       # all but nothing of the 256 MiB area: it must offload
    assert e.container(c["id"])["state"] in ("PARTIAL", "OFFLOADED"), e.container(c["id"])
    assert e.restore(c["id"])["state"] == "done"
    same(c, before)


def test_interrupted_restore_then_resumed_keeps_every_recorded_property():
    e = world("fidi", cfg={"sync": {"batch_files": 4}})
    c, before = nasty(e)
    e.offload(c["id"])
    e.fd.fail_next("download", count=1, match="*sparse.img")        # one batch fails half-way
    assert e.restore(c["id"])["state"] != "done"
    e.svc.run_jobs()
    assert e.container(c["id"])["state"] in ("PARTIAL", "OFFLOADED") and is_locked(c["path"])
    assert e.restore(c["id"])["state"] == "done"
    same(c, before)


def test_restore_after_a_rebuild_keeps_every_recorded_property():
    """The catalog is lost (reinstall); everything recorded comes back from the manifest on Drive."""
    e = world("fidr")
    c, before = nasty(e)
    e.offload(c["id"])
    e.lose_database()
    rep = e.svc.handle("rebuild", {})
    assert any(x["id"] == c["id"] for x in rep["containers"]), rep
    assert e.restore(c["id"])["state"] == "done"
    same(c, before)


def test_partial_container_rebuilt_then_restored_keeps_every_recorded_property():
    e = world("fidq")
    c, before = nasty(e)
    e.svc.offload_engine.offload(c["id"], ["bin/game.x86_64", "disk/sparse.img", "times/future.sav"],
                                 who="user", reason="t", rules="t")
    e.lose_database()
    e.svc.handle("rebuild", {})
    assert e.restore(c["id"])["state"] == "done"
    same(c, before)


def test_round_trip_through_the_real_rclone_binary_on_a_local_folder():
    e = world("fidl", remote="rclone")
    c, before = nasty(e, sparse_mb=2)
    e.offload(c["id"])
    assert e.restore(c["id"])["state"] == "done"
    same(c, before)


def test_a_one_gib_file_round_trips_byte_exact_with_its_time():
    e = world("fidb", capacity_mb=4096)
    c, before = nasty(e, big_bytes=1 << 30, sparse_mb=4)
    assert before["data/big.pak"]["size"] == 1 << 30
    e.offload(c["id"])
    assert not os.path.exists(os.path.join(e.area, "Games/g1/data/big.pak")) or is_locked(c["path"])
    assert e.restore(c["id"])["state"] == "done"
    same(c, before)


# ---- what changed after the sync -------------------------------------------------------------------------------------
def test_an_attribute_changed_after_the_sync_is_recorded_and_comes_back():
    e = world("fidx")
    c, _ = nasty(e)
    p = os.path.join(c["path"], "bin/run.sh")
    os.setxattr(p, "user.later", b"added after the first sync")
    gen = e.svc.ctx.row(c["id"])["generation"]
    e.sync(c["id"])
    assert e.svc.ctx.row(c["id"])["generation"] > gen
    assert e.files(c["id"])["bin/run.sh"] == "SYNCED"
    before = F.manifest(c["path"])
    e.offload(c["id"])
    e.restore(c["id"])
    same(c, before)
    assert os.getxattr(p, "user.later") == b"added after the first sync"


# ---- what cannot come back is refused --------------------------------------------------------------------------------
def test_a_hard_link_is_refused_at_registration():
    e = world("fidh")
    root = os.path.join(e.area, "Games", "h1")
    os.makedirs(root)
    with open(os.path.join(root, "a.bin"), "wb") as fh:
        fh.write(b"x" * 1000)
    os.link(os.path.join(root, "a.bin"), os.path.join(root, "b.bin"))
    with pytest.raises(Refused) as ei:
        e.svc.handle("register", {"path": root})
    assert "hardlink" in str(ei.value) or "hardlink" in repr(getattr(ei.value, "data", "")), ei.value


@pytest.mark.parametrize("inside", [True, False])
def test_a_hard_link_made_after_registration_stops_the_offload_before_any_delete(inside):
    """Before: the scan of a registered container did not look at link counts. Offloading a.bin deleted one name of
    a shared inode; the restore made a separate copy: the link was silently gone (edits then diverge)."""
    e = world("fidk")
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 3000})
    other = os.path.join(e.root, "outside-the-area.bin") if not inside else os.path.join(c["path"], "c.bin")
    os.link(os.path.join(c["path"], "a.bin"), other)
    drive_before = e.fd.all_objects()
    err = refused(e.offload(c["id"]))
    assert "a.bin" in str(err["data"]), err
    assert os.path.exists(os.path.join(c["path"], "a.bin")) and os.path.exists(other)
    assert os.lstat(other).st_nlink == 2 and not is_locked(c["path"])
    assert e.container(c["id"])["state"] == "LOCAL"
    assert {k for k in e.fd.all_objects() if "/_state/" not in "/" + k} >= {k for k in drive_before if "/_state/" not in "/" + k}


def test_a_hard_link_made_after_registration_is_never_evicted_by_make_room():
    e = world("fidk2")
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 3000})
    os.link(os.path.join(c["path"], "a.bin"), os.path.join(e.root, "elsewhere.bin"))
    e.svc.handle("make-room", {"gb": 1.0, "wait": 60})
    assert os.lstat(os.path.join(e.root, "elsewhere.bin")).st_nlink == 2
    assert e.container(c["id"])["state"] == "LOCAL"


def test_a_fifo_made_after_registration_stops_the_offload():
    e = world("fidf")
    c = e.make("Games", "g1", {"a.bin": 3000})
    os.mkfifo(os.path.join(c["path"], "pipe"))
    err = refused(e.offload(c["id"]))
    assert "pipe" in str(err["data"]), err
    assert os.path.exists(os.path.join(c["path"], "a.bin")) and not is_locked(c["path"])


def test_an_attribute_that_cannot_be_set_back_is_refused(monkeypatch):
    """security.capability (and trusted.*) need privileges the daemon does not have: such a file could only come back
    without it. Refused at registration and, when it appears later, before any delete."""
    import hotswap.scan as scan_mod
    from hotswap.util import read_xattrs as real
    flagged = {}

    def fake(path, **kw):
        keep, bad = real(path, **kw)
        if os.path.basename(path) in flagged:
            bad = bad + [flagged[os.path.basename(path)]]
        return keep, bad
    monkeypatch.setattr(scan_mod, "read_xattrs", fake)
    e = world("fidc")
    root = os.path.join(e.area, "Games", "cap")
    os.makedirs(root)
    with open(os.path.join(root, "ping"), "wb") as fh:
        fh.write(b"\x7fELF" + b"x" * 100)
    flagged["ping"] = "security.capability"
    with pytest.raises(Refused) as ei:
        e.svc.handle("register", {"path": root})
    assert "extended attributes" in str(ei.value) or "extended attributes" in repr(getattr(ei.value, "data", ""))
    flagged.clear()
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 10})
    flagged["b.bin"] = "trusted.overlay.opaque"
    err = refused(e.offload(c["id"]))
    assert "b.bin" in str(err["data"]), err
    assert os.path.exists(os.path.join(c["path"], "a.bin"))


def test_the_xattr_reader_keeps_user_and_acl_names_and_flags_the_rest(monkeypatch):
    from hotswap import util
    names = ["user.a", "system.posix_acl_access", "security.selinux", "security.capability", "trusted.x"]
    monkeypatch.setattr(util.os, "listxattr", lambda p, follow_symlinks=False: names)
    monkeypatch.setattr(util.os, "getxattr", lambda p, n, follow_symlinks=False: b"\x01")
    keep, bad = util.read_xattrs("/nowhere")
    assert set(keep) == {"user.a", "system.posix_acl_access"} and bad == ["security.capability", "trusted.x"]


def test_manifest_on_drive_carries_what_drive_itself_does_not_keep():
    import json
    e = world("fidj")
    c, before = nasty(e)
    dp = e.svc.ctx.row(c["id"])["drive_path"]
    man = json.loads(e.fd.read_bytes(f"{e.area_id}/{dp}/.hotswap-manifest.json"))
    files = {m["path"]: m for m in man["files"]}
    dirs = {d["path"]: d for d in man["dirs"]}
    assert files["disk/sparse.img"].get("sparse") is True
    assert files["bin/game.x86_64"]["xattrs"] == {"user.hotswap.test": before["bin/game.x86_64"]["xattrs"]["user.hotswap.test"]}
    assert files["times/past.sav"]["mtime_ns"] == F.PAST
    assert dirs["a/b/c"]["mtime_ns"] == F.FUTURE and dirs["a/b"]["xattrs"] == {"user.dir.attr": "6f6e206120666f6c646572"}
    assert man["root_mtime_ns"] == before[""]["mtime_ns"]
