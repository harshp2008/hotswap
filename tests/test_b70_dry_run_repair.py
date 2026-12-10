"""B70: a daemon killed in the middle of replacing a container's manifest, then started in dry-run.

Drive holds no manifest, only hotswap's scratch object `.hotswap-manifest.json.hotswap-tmp`. Dry-run refused to write
the manifest again (writing over an object counts as an overwrite) and `go-live` refused the open journal entry: no way
out but by hand. Dry-run may now overwrite exactly one thing (D71): that scratch object, in the container's own folder,
while the journal shows an open manifest replace for that container and no manifest is live.

Throwaway areas and the fake Drive only. The state itself comes from a real SIGKILL (test_integrity_faults.py).
"""
import json

import pytest

from hotswap.errors import Refused
from hotswap.rclone import SCRATCH_SUFFIX
from hotswap.sync import MANIFEST
from tests.test_integrity_faults import _crash_child, _killed_manifest_replace_then_dry_run, new_env, tree


def drel(e, c, rel=MANIFEST):
    return f"{e.svc.ctx.row(c['id'])['drive_path']}/{rel}"


def key(e, c, rel=MANIFEST):
    return f"{e.area_id}/{drel(e, c, rel)}"


def open_ops(e):
    return [dict(o) for o in e.svc.db.q("SELECT * FROM remote_ops WHERE status IN ('PLANNED','MOVED')")]


def journal_check(e):
    return next(x for x in e.svc.handle("go-live", {"check": True})["checks"] if x["name"] == "journal")


def tick(e):
    e.clock.advance(seconds=61)
    e.svc.tick()
    e.svc.run_jobs()


def killed(drive_down=False):
    """The state right after the kill: the daemon is in dry-run and has not started yet when Drive is down."""
    e = new_env("b70")
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 3000, "c.bin": 3000})
    want = tree(e, c)
    e.svc.offload_engine.offload(c["id"], ["a.bin"], who="user", reason="t", rules="t")
    e.svc.db.update("containers", "id", c["id"], generation=e.svc.ctx.row(c["id"])["generation"] + 1)
    _crash_child(e, "offload", c["id"], "manifest.after_history_move#1")
    e.restart(e.cfg.with_changes(mode={"mode": "dry-run"}))
    e.fd.offline = drive_down
    if drive_down:
        e.start()
    return e, c, want


# ---- repaired, and go-live lets you through ------------------------------------------------------------------------------------
def test_the_daemon_repairs_it_at_its_start_in_dry_run():
    e, c, _ = _killed_manifest_replace_then_dry_run()
    objs = e.fd.all_objects()
    assert key(e, c) in objs and key(e, c) + SCRATCH_SUFFIX not in objs
    assert open_ops(e) == [] and journal_check(e)["ok"] and e.svc.ctx.dry_run
    assert e.svc.handle("verify", {"container": c["id"]})["result"]["ok"]
    assert e.fd.violations == []


def test_go_live_refuses_it_only_while_the_repair_is_open():
    e, c, _ = killed(drive_down=True)
    assert not journal_check(e)["ok"] and "unfinished Drive operation" in journal_check(e)["detail"]
    e.fd.offline = False
    tick(e)
    assert journal_check(e)["ok"] and key(e, c) in e.fd.all_objects()


def test_live_and_dry_run_are_the_same_after_the_repair():
    out = []
    for mode in ("dry-run", "live"):
        e, c, want = killed()
        if mode == "live":
            e.restart(e.cfg)
        e.start()
        man = json.loads(e.fd.peek(key(e, c)))
        out.append((sorted((f["path"], f["md5"], f["size"]) for f in man["files"] if f["path"] != ".hotswap-id"),
                    key(e, c) + SCRATCH_SUFFIX in e.fd.all_objects(),
                    open_ops(e), e.files(c["id"]), e.svc.handle("verify", {"container": c["id"]})["result"]["counts"]))
        e.restart(e.cfg.with_changes(mode={"mode": "dry-run"}))          # the check is for a daemon that is not live
        assert journal_check(e)["ok"]
        e.restart(e.cfg)
        e.start()
        assert e.restore(c["id"])["state"] == "done" and tree(e, c) == want and e.fd.violations == []
    assert out[0] == out[1] and out[0][1] is False and out[0][2] == []


@pytest.mark.parametrize("point", ["manifest.after_tmp_written#1", "manifest.after_history_move#1", "manifest.after_rename#1"])
def test_killed_again_during_the_repair(point):
    e, c, want = killed()
    e._kw["live"] = False                                  # the child, too, is in dry-run
    _crash_child(e, "tick", c["id"], point)
    e.restart(e.cfg.with_changes(mode={"mode": "dry-run"}))
    e.start()
    tick(e)
    assert open_ops(e) == [] and key(e, c) in e.fd.all_objects()
    assert key(e, c) + SCRATCH_SUFFIX not in e.fd.all_objects() and e.fd.violations == []
    e.restart(e.cfg)
    e.start()
    assert e.restore(c["id"])["state"] == "done" and tree(e, c) == want


# ---- exactly one thing, and nothing else ---------------------------------------------------------------------------------------
def refused(e, rel, cid):
    before = e.fd.all_objects()
    with pytest.raises(Refused) as x:
        e.svc.ctx.store.put_bytes(rel, b"{}", container_id=cid)
    assert x.value.code in ("dry_run", "observe_mode")
    assert e.fd.all_objects() == before and e.fd.violations == []


@pytest.mark.parametrize("case", ["another file", "a manifest in a sub-folder", "a manifest one folder up", "no container",
                                  "another container's", "a longer name"])
def test_a_wrong_name_is_still_refused(case):
    e, c, _ = killed()
    other = e.svc.db.one("SELECT id FROM containers WHERE id<>?", (c["id"],))
    assert other is None
    e.svc.db.exec("INSERT INTO containers(id,name,path,drive_path,registered_at) VALUES('other','o','/nowhere/o','Games/o--1',1)")
    cid, rel = c["id"], drel(e, c)
    if case == "another file":
        rel = drel(e, c, "notes.json")
    elif case == "a manifest in a sub-folder":
        rel = drel(e, c, f"deep/{MANIFEST}")
    elif case == "a manifest one folder up":
        rel = f"Games/{MANIFEST}"
    elif case == "no container":
        cid = None
    elif case == "another container's":
        cid = "other"
    else:
        rel = drel(e, c, f"x{MANIFEST}")
    e.fd.put_raw(f"{e.area_id}/{rel}{SCRATCH_SUFFIX}", b"somebody's")
    # an open entry for that very name does not help either: the name is not the container's manifest
    e.svc.db.exec("INSERT INTO remote_ops(kind,container_id,rel,status,created_at) VALUES('REPLACE',?,?,'MOVED',1)", (cid, rel))
    if case in ("no container", "another container's"):
        e.svc.db.exec("UPDATE remote_ops SET status='DONE' WHERE container_id=?", (c["id"],))
    refused(e, rel, cid)


@pytest.mark.parametrize("case", ["closed", "cancelled", "none", "not a replace", "for another name"])
def test_a_scratch_object_with_no_open_journal_entry_is_still_refused(case):
    e, c, _ = killed()
    (op,) = open_ops(e)
    if case == "none":
        e.svc.db.exec("DELETE FROM remote_ops")
    else:
        cols = {"closed": dict(status="DONE"), "cancelled": dict(status="CANCELLED"), "not a replace": dict(kind="REMOVE"),
                "for another name": dict(rel=drel(e, c, "a.bin"))}[case]
        e.svc.db.update("remote_ops", "id", op["id"], **cols)
    refused(e, drel(e, c), c["id"])
    e.start()                                              # nor does the daemon's own start write it
    tick(e)
    if case != "for another name":
        assert key(e, c) not in e.fd.all_objects() and key(e, c) + SCRATCH_SUFFIX in e.fd.all_objects()


def test_a_live_manifest_is_never_replaced_in_dry_run_whatever_the_journal_says():
    e, c, _ = killed()
    e.fd.put_raw(key(e, c), b'{"put back": "by hand"}')
    refused(e, drel(e, c), c["id"])
    assert e.fd.peek(key(e, c)) == b'{"put back": "by hand"}'


def test_observe_writes_nothing():
    e, c, _ = killed()
    e.restart(e.cfg.with_changes(mode={"mode": "observe"}))
    refused(e, drel(e, c), c["id"])
    e.start()
    assert key(e, c) not in e.fd.all_objects()
