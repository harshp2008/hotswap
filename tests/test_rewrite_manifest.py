"""Q5 (D54): `hotswap resolve <container> --action rewrite_manifest`, for a manifest that is gone from Drive for a reason
the journal does not know (deleted in the Drive web page). Never automatic. Throwaway areas and the fake Drive only."""
import json
import os
import random

import pytest

from hotswap import golive
from hotswap.errors import Offline, Refused
from hotswap.lock import is_locked
from tests.harness import fidelity as F
from tests.harness.env import Env
from tests.test_random_ops import Run

ACTION = "rewrite_manifest"


def new_env(name="rm", **kw):
    e = Env(name=name, **kw)
    e.start()
    e.add_collection("Games")
    return e


def tree(root):
    rnd = random.Random(3)
    F._write(os.path.join(root, "a.bin"), rnd.randbytes(30_000), mtime_ns=F.PAST)
    F._write(os.path.join(root, "sub/b.bin"), rnd.randbytes(3000))
    F._write(os.path.join(root, "bin/run"), b"#!/bin/sh\n", 0o755)
    F._write(os.path.join(root, "empty"), b"")
    os.makedirs(os.path.join(root, "empty-dir"))
    os.symlink("sub/b.bin", os.path.join(root, "link"))
    os.setxattr(os.path.join(root, "a.bin"), "user.k", b"v")


def world(name="rm", **kw):
    e = new_env(name, **kw)
    root = os.path.join(e.area, "Games", "g1")
    tree(root)
    c = e.make("Games", "g1", {})
    return e, c, F.manifest(c["path"])


def key(e, c, rel=".hotswap-manifest.json"):
    return f"{e.svc.ctx.area_id}/{e.svc.ctx.row(c['id'])['drive_path']}/{rel}"


def has_manifest(e, c):
    return key(e, c) in e.fd.all_objects()


def lose_manifest(e, c):
    e.fd.delete_raw(key(e, c))
    with pytest.raises(Refused) as x:
        e.restore(c["id"])
    assert x.value.code == "manifest_missing"
    assert e.container(c["id"])["attention"] == "manifest_missing"


def rewrite(e, c):
    return e.svc.handle("resolve", {"container": c["id"], "action": ACTION})


def refused(e, c):
    with pytest.raises(Refused) as x:
        rewrite(e, c)
    return x.value


def test_a_manifest_deleted_by_hand_is_written_again_and_the_restore_is_exact():
    e, c, before = world()
    e.offload(c["id"])
    lose_manifest(e, c)
    assert not has_manifest(e, c), "restore never writes it on its own"
    rep = rewrite(e, c)
    assert rep["action"] == ACTION and rep["missing_on_drive"] == [] and rep["differs_on_drive"] == []
    assert rep["md5"] == e.fd.all_objects()[key(e, c)]
    d = e.container(c["id"])
    assert d["attention"] is None and d["state"] == "OFFLOADED" and is_locked(c["path"])
    assert not [n for n in e.svc.handle("notices", {})["notices"] if n["kind"] == "manifest_missing"]
    assert any("manifest" in x["summary"] for x in e.svc.handle("log", {})["entries"] if x["kind"] == "resolve")
    e.restore(c["id"])
    assert F.compare(before, F.manifest(c["path"])) == []
    assert e.fd.violations == []


def test_a_partial_container():
    e, c, before = world()
    e.svc.offload_engine.offload(c["id"], ["a.bin"], who="user", reason="t", rules="t")
    assert e.container(c["id"])["state"] == "PARTIAL"
    lose_manifest(e, c)
    rewrite(e, c)
    e.restore(c["id"])
    assert F.compare(before, F.manifest(c["path"])) == []


def test_a_data_file_deleted_as_well_is_lost_and_flagged_and_the_rest_is_restored():
    e, c, before = world()
    e.offload(c["id"])
    e.fd.delete_raw(key(e, c, "sub/b.bin"))
    lose_manifest(e, c)
    rep = rewrite(e, c)
    assert rep["missing_on_drive"] == ["sub/b.bin"]
    e.restore(c["id"])
    d = e.container(c["id"])
    assert d["attention"] == "lost_files" and e.files(c["id"])["sub/b.bin"] == "LOST"
    states = e.files(c["id"])
    assert all(s == "SYNCED" for r, s in states.items() if r != "sub/b.bin"), states
    after = F.manifest(c["path"]) if not is_locked(c["path"]) else None
    if after is None:
        from hotswap.lock import window
        with window(c["path"]):
            after = F.manifest(c["path"])
    diffs = F.compare(before, after)
    # the root differs only by the lock itself (it stays locked while a file is LOST)
    assert [d for d in diffs if d[0]] == [("sub/b.bin", "exists", True, False)], diffs


def test_dry_run_and_observe_refuse():
    e, c, _ = world()
    e.offload(c["id"])
    lose_manifest(e, c)
    for mode, code in (("dry-run", "dry_run"), ("observe", "observe_mode")):
        e.restart(e.cfg.with_changes(mode={"mode": mode}))
        assert refused(e, c).code == code
        assert not has_manifest(e, c) and e.container(c["id"])["attention"] == "manifest_missing"


@pytest.mark.expects_dry_run
def test_the_go_live_gate_is_unchanged():
    e, c, _ = world()
    e.offload(c["id"])
    lose_manifest(e, c)
    e.svc.db.set_meta(golive.RECORD_KEY, None)                # no record: mode = live is not enough
    assert refused(e, c).code == "dry_run" and not has_manifest(e, c)
    e.restart()                                               # the harness goes live again (record + config)
    rec = e.svc.db.get_meta(golive.RECORD_KEY)
    rewrite(e, c)
    assert e.svc.db.get_meta(golive.RECORD_KEY) == rec and e.svc.cfg.mode.mode == "live"


def test_a_local_container_is_refused():
    e, c, _ = world()
    assert refused(e, c).code == "bad_state"
    e.svc.db.update("containers", "id", c["id"], attention="manifest_missing")
    assert refused(e, c).code == "bad_state"


def test_only_the_manifest_missing_reason():
    e, c, _ = world()
    e.offload(c["id"])
    assert refused(e, c).code == "bad_state"                  # nothing to resolve
    e.svc.db.update("containers", "id", c["id"], attention="drive_changed")
    assert refused(e, c).code == "bad_request"


def test_a_container_in_use_is_refused():
    e, c, _ = world()
    e.offload(c["id"])
    lose_manifest(e, c)
    e.handles.open(c["path"], kind="cwd")
    assert refused(e, c).code == "in_use" and not has_manifest(e, c)


def test_offline_is_refused():
    e, c, _ = world()
    e.offload(c["id"])
    lose_manifest(e, c)
    e.fd.offline = True
    with pytest.raises(Offline):
        rewrite(e, c)


def _drive_json(e, c, data):
    e.fd.put_raw(key(e, c), json.dumps(data).encode())


@pytest.mark.parametrize("case", ["unknown_object", "everything_gone", "everything_differs", "other_container",
                                  "newer_manifest", "no_rows"])
def test_a_listing_the_database_does_not_cover_is_refused_with_the_reason(case):
    e, c, _ = world()
    e.offload(c["id"])
    old = json.loads(e.fd.peek(key(e, c)))
    lose_manifest(e, c)
    data = [r["rel"] for r in e.svc.ctx.file_rows(c["id"]) if r["type"] == "file" and r["state"] == "EVICTED"]
    word = ""
    if case == "unknown_object":
        e.fd.put_raw(key(e, c, "who-put-this.bin"), b"?")
        word = "who-put-this.bin"
    elif case == "everything_gone":
        for rel in data:
            e.fd.delete_raw(key(e, c, rel))
        word = "none of"
    elif case == "everything_differs":
        for rel in data:
            e.fd.put_raw(key(e, c, rel), b"something else entirely")
        word = "none of"
    elif case == "other_container":
        _drive_json(e, c, {**old, "container_id": "00000000-0000-0000-0000-000000000000"})
        word = "another container"
    elif case == "newer_manifest":
        _drive_json(e, c, {**old, "generation": old["generation"] + 50})
        word = "newer"
    else:
        e.svc.db.exec("DELETE FROM files WHERE container_id=?", (c["id"],))
        word = "database"
    before = e.fd.all_objects()
    x = refused(e, c)
    assert x.code == "listing_mismatch" and word in x.message, x.message
    assert e.fd.all_objects() == before and e.container(c["id"])["attention"] == "manifest_missing"


def test_a_leftover_upload_is_named_with_the_way_out():
    """Seed 683 of the campaign: a sync killed after the transfer, the file renamed before the next scan. The object has
    no row: refused (as it could as well be a file the database forgot), saying where it is and what to do."""
    e, c, before = world()
    e.offload(c["id"])
    lose_manifest(e, c)
    e.fd.put_raw(key(e, c, "deep/old-name.bin"), b"left behind")
    x = refused(e, c)
    folder = f"{e.svc.ctx.area_id}/{e.svc.ctx.row(c['id'])['drive_path']}"
    assert "deep/old-name.bin" in x.message and folder in x.message and "move" in x.message, x.message
    e.fd.delete_raw(key(e, c, "deep/old-name.bin"))          # the user takes it out of the folder
    rewrite(e, c)
    e.restore(c["id"])
    assert F.compare(before, F.manifest(c["path"])) == []


def test_a_file_mode_container():
    e = new_env()
    d = e.add_collection("Files", mode="file")
    p = os.path.join(d, "disk.img")
    F._write(p, random.Random(5).randbytes(40_000), mtime_ns=F.PAST)
    e.svc.handle("scan", {})
    cid = e.svc.db.one("SELECT id FROM containers WHERE path=?", (p,))["id"]
    c = {"id": cid, "path": p}
    e.settle() if hasattr(e, "settle") else e.clock.advance(days=40)
    e.offload(cid)
    assert e.container(cid)["state"] == "OFFLOADED"
    lose_manifest(e, c)
    rewrite(e, c)
    e.restore(cid)
    with open(p, "rb") as fh:
        assert fh.read() == random.Random(5).randbytes(40_000)
    assert os.stat(p).st_mtime_ns == F.PAST


def test_a_write_that_does_not_verify_leaves_the_flag(monkeypatch):
    e, c, _ = world()
    e.offload(c["id"])
    lose_manifest(e, c)
    real = e.fd.write_bytes
    monkeypatch.setattr(e.fd, "write_bytes", lambda path, data: real(path, data[:-7]))
    with pytest.raises(Exception) as x:
        rewrite(e, c)
    assert getattr(x.value, "code", "") == "verify_mismatch", x.value
    assert e.container(c["id"])["attention"] == "manifest_missing"
    monkeypatch.undo()
    rewrite(e, c)
    assert e.container(c["id"])["attention"] is None


def test_an_unverified_file_behind_the_flag_stays_flagged():
    """B63's lesson: only one reason is shown; clearing it must not hide the next one."""
    e, c, _ = world()
    e.svc.offload_engine.offload(c["id"], ["a.bin"], who="user", reason="t", rules="t")
    lose_manifest(e, c)
    r = e.svc.db.one("SELECT id FROM files WHERE container_id=? AND rel='sub/b.bin'", (c["id"],))
    e.svc.ctx.journal.set_file_state(r["id"], "UNVERIFIED")
    rewrite(e, c)
    assert e.container(c["id"])["attention"] == "unverified_files"


def test_a_lost_file_behind_the_flag_stays_flagged():
    e, c, _ = world()
    e.offload(c["id"])
    r = e.svc.db.one("SELECT id FROM files WHERE container_id=? AND rel='sub/b.bin'", (c["id"],))
    e.svc.ctx.journal.set_file_state(r["id"], "LOST")        # an earlier restore did not find it
    lose_manifest(e, c)                                      # ... and the newer reason took the flag over
    rewrite(e, c)
    assert e.container(c["id"])["attention"] == "lost_files"
    assert [n for n in e.svc.handle("notices", {})["notices"] if n["kind"] == "lost_files"]


@pytest.mark.parametrize("point", ["manifest.after_tmp_written", "manifest.after_history_move", "manifest.after_rename"])
def test_killed_in_the_middle_of_the_rewrite(point):
    run = Run.__new__(Run)                                    # only its crash-child helper
    e, c, before = world("rmk")
    run.e = e
    e.offload(c["id"])
    lose_manifest(e, c)
    rc, _out = run.child("cmd", c["id"], {"_cmd": "resolve", "container": c["id"], "action": ACTION}, point)
    assert rc == -9
    e.restart()
    e.start()
    e.svc.run_jobs()
    if e.container(c["id"])["attention"] == "manifest_missing":
        rewrite(e, c)
    e.restore(c["id"])
    assert F.compare(before, F.manifest(c["path"])) == [] and e.fd.violations == []
