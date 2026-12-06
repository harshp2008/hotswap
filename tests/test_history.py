"""Drive history (layer 2): every overwrite/removal moves the old copy to .history first; retention; restore; crash recovery."""
import os
import subprocess
import sys

import pytest

from hotswap.errors import HotswapError
from tests.conftest import sandbox_root
from tests.harness.env import MB, Env
from tests.test_crash import ROOT, child


def code(fn, *a, **k):
    try:
        fn(*a, **k)
    except HotswapError as x:
        return x.code
    return None


def modify(e, c, rel, data: bytes):
    p = os.path.join(c["path"], rel)
    with open(p, "wb") as fh:
        fh.write(data)
    e.svc.handle("scan", {})


def drive_obj(e, c, rel):
    d = e.svc.ctx.resolve(c["id"])["drive_path"]
    return f"{e.area_id}/{d}/{rel}"


@pytest.fixture
def e():
    env = Env(name="his")
    env.start()
    env.add_collection("Games")
    return env


def test_overwrite_moves_old_copy_to_history_first(e):
    c = e.make("Games", "g1", {"a": b"OLD" * 1000})
    modify(e, c, "a", b"NEW" * 2000)
    e.sync("g1")
    assert e.fd.peek(drive_obj(e, c, "a")) == b"NEW" * 2000
    vs = e.svc.handle("history-list", {"container": "g1", "path": "a"})["versions"]
    assert len(vs) == 1 and vs[0]["size"] == 3000
    assert e.fd.violations == []


def test_history_restore_brings_old_version_back(e):
    c = e.make("Games", "g1", {"a": b"OLD" * 1000})
    modify(e, c, "a", b"NEW" * 2000)
    e.sync("g1")
    assert code(e.svc.handle, "history-restore", {"container": "g1", "path": "a"}) == "needs_confirmation"
    e.svc.handle("history-restore", {"container": "g1", "path": "a", "replace_local": True})
    assert open(os.path.join(c["path"], "a"), "rb").read() == b"OLD" * 1000
    # the replaced newer copy is itself kept in history: nothing was destroyed
    vs = e.svc.handle("history-list", {"container": "g1", "path": "a"})["versions"]
    assert len(vs) >= 1
    assert e.fd.violations == []


def test_history_restore_of_offloaded_container_file(e):
    c = e.make("Games", "g1", {"a": b"OLD" * 1000, "b": b"B" * 100})
    modify(e, c, "a", b"NEW" * 2000)
    e.sync("g1")
    e.offload("g1")
    r = e.svc.handle("history-restore", {"container": "g1", "path": "a", "replace_local": True})
    assert r


def test_user_delete_goes_to_history_after_grace_not_permanent(e):
    files = {f"f{i}": b"F" * 3000 for i in range(12)}
    files["a"] = b"A" * 5000
    c = e.make("Games", "g1", files)       # 1 of 13 files: below the mass-delete guard (max_user_delete_pct)
    os.unlink(os.path.join(c["path"], "a"))
    e.clock.advance(minutes=15)
    e.svc.handle("scan", {})
    e.clock.advance(days=2)
    e.svc.handle("sync", {"force": True})
    e.svc.tick()
    assert e.fd.violations == []
    vs = e.svc.handle("history-list", {"container": "g1"})["versions"]
    assert any(v["path"].endswith("/a") for v in vs), vs
    assert not any("delete_raw" in str(ev) for ev in e.fd.events)


def test_retention_keep_days_purges_old_but_never_newest():
    e = Env(name="ret", cfg={"history": {"keep_days": 10.0}})
    e.start()
    e.add_collection("Games")
    c = e.make("Games", "g1", {"a": b"v0" * 500})
    for i in range(1, 4):
        modify(e, c, "a", (f"v{i}".encode()) * 500)
        e.sync("g1")
        e.clock.advance(days=1)
    assert len(e.svc.handle("history-list", {"container": "g1", "path": "a"})["versions"]) == 3
    e.clock.advance(days=30)
    r = e.svc.daily()
    left = e.svc.handle("history-list", {"container": "g1", "path": "a"})["versions"]
    assert len(left) == 1, left                       # all old ones purged, the newest kept
    assert len([x for x in r["history"]["removed"] if x["path"].endswith("/a")]) == 2
    # purge went through the Drive trash, never a permanent delete
    assert not any(ev[0] == "delete" for ev in e.fd.events)
    # even when the only version of a path is far older than keep_days it stays
    e.clock.advance(days=900)
    e.svc.daily()
    assert len(e.svc.handle("history-list", {"container": "g1", "path": "a"})["versions"]) == 1


def test_retention_max_gb_cap_purges_oldest_first():
    e = Env(name="cap", cfg={"history": {"keep_days": 3650.0, "max_gb": 0.0005}})   # ~0.5 MB
    e.start()
    e.add_collection("Games")
    c = e.make("Games", "g1", {"a": e.data(200_000)})
    for i in range(4):
        modify(e, c, "a", e.data(200_000))
        e.sync("g1")
        e.clock.advance(days=1)
    before = e.svc.handle("history-list", {"container": "g1", "path": "a"})["versions"]
    assert len(before) == 4
    e.svc.daily()
    after = e.svc.handle("history-list", {"container": "g1", "path": "a"})["versions"]
    assert 1 <= len(after) < 4
    assert max(v["ts"] for v in before) == max(v["ts"] for v in after), "the newest version must survive"


def test_auto_purge_off_only_warns():
    e = Env(name="nop", cfg={"history": {"keep_days": 1.0, "max_gb": 0.0004, "auto_purge": False}})
    e.start()
    e.add_collection("Games")
    c = e.make("Games", "g1", {"a": e.data(200_000)})
    for i in range(3):
        modify(e, c, "a", e.data(200_000))
        e.sync("g1")
        e.clock.advance(days=3)
    e.svc.daily()
    assert len(e.svc.handle("history-list", {"container": "g1", "path": "a"})["versions"]) == 3
    assert "history_usage" in str(e.svc.handle("notices", {}))


def test_history_disabled_falls_back_to_drive_trash_never_permanent_delete():
    """history.enabled = false: no .history layer, but the old copy still goes to the Drive trash (invariant 7)."""
    e = Env(name="off", cfg={"history": {"enabled": False}}, strict_drive=False)
    e.start()
    e.add_collection("Games")
    c = e.make("Games", "g1", {"a": b"x" * 5000})
    modify(e, c, "a", b"y" * 5000)
    e.sync("g1")
    assert e.fd.peek(drive_obj(e, c, "a")) == b"y" * 5000
    assert e.fd.find_in_trash(drive_obj(e, c, "a")), "the replaced copy must be recoverable from the Drive trash"
    assert e.svc.handle("history-list", {"container": "g1", "path": "a"})["versions"] == []


# ---- crash between the history move and the new upload (both points) ---------------------------------------------
@pytest.mark.parametrize("crash", ["history.after_op_planned#1", "history.after_move#1", "upload.after_transfer#1"])
def test_crash_between_move_and_upload_recovers(crash):
    e = Env(name="hcr")
    e.start()
    e.add_collection("Games")
    c = e.make("Games", "g1", {"a": b"OLD" * 1000})
    modify(e, c, "a", b"NEW" * 2000)
    e.clock.advance(minutes=15)
    e.svc.handle("scan", {})
    e.save_meta()
    r = child(e, "sync", "g1", crash=crash)
    assert r.returncode == -9, (crash, r.returncode, r.stderr[-400:])
    e.restart()
    e.svc.start()
    e.sync("g1")
    e.sync("g1")
    obj = drive_obj(e, c, "a")
    assert e.fd.peek(obj) == b"NEW" * 2000, "Drive must end up with the new content"
    vs = e.svc.handle("history-list", {"container": "g1", "path": "a"})["versions"]
    assert any(v["size"] == 3000 for v in vs), "the OLD copy must be in history"
    assert e.svc.db.scalar("SELECT COUNT(*) FROM remote_ops WHERE status IN ('PLANNED','MOVED')", (), 0) == 0
    assert e.files("g1")["a"] == "SYNCED"
    assert e.fd.violations == []
