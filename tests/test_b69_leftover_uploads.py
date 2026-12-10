"""B69: an upload interrupted after the bytes reached Drive and before "this file is on Drive" was written down.

The file is then renamed or deleted on the laptop before the next scan: its never-synced row is dropped, and the object
stays on Drive with nothing naming it (`rewrite_manifest` refuses that container). Since D70 every upload is written
down BEFORE the transfer (table `uploads`: name, MD5, size), in the same database, and struck out in the commit that
records the file as SYNCED. Recovery moves an object to the Drive history only when an entry names it, no file row does,
and its MD5 and size are the ones written down; anything else is left alone.

Throwaway areas and the fake Drive only; every "killed" is a real SIGKILL in a child process.
"""
import hashlib
import json
import os

import pytest

from hotswap import faults
from tests.test_integrity_faults import _crash_child, new_env, tree

BYTES = b"half recorded " * 300
OTHER = b"another one " * 200
KEEP = {f"keep{i}.bin": 2000 for i in range(9)}        # enough that one vanished file is no mass delete


def md5(b: bytes) -> str:
    return hashlib.md5(b, usedforsecurity=False).hexdigest()


def dobj(e, c, rel):
    return f"{e.area_id}/{e.svc.ctx.row(c['id'])['drive_path']}/{rel}"


def uploads(e):
    return {r["rel"].split("/", 2)[-1]: r["md5"] for r in e.svc.db.q("SELECT * FROM uploads")}


def in_history(e, rel):
    return [k for k in e.fd.all_objects() if "/.history/" in k and k.endswith("/" + rel)]


def put(c, rel, data):
    p = os.path.join(c["path"], rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as fh:
        fh.write(data)


def unnamed(e, c):
    """Objects of the container's Drive folder that no database row names (what makes rewrite_manifest refuse)."""
    prefix = dobj(e, c, "")
    known = set(e.files(c["id"])) | {".hotswap-manifest.json"}
    return sorted(k[len(prefix):] for k in e.fd.all_objects() if k.startswith(prefix) and k[len(prefix):] not in known)


def world(new=(("new.bin", BYTES),), name="b69"):
    e = new_env(name)
    c = e.make("Games", "g1", KEEP)
    for rel, data in new:
        put(c, rel, data)
    return e, c


def killed_sync(e, c, point="upload.after_transfer#1"):
    """A sync of the container in a child killed at `point`; a new daemon is built but not started."""
    _crash_child(e, "sync", c["id"], point)
    e.restart()


def settle(e):
    """A new daemon, then long enough for the scans and the syncs of what they find (and past the recent-change rule)."""
    e.start()
    for _ in range(3):
        e.clock.advance(seconds=700)
        e.svc.tick(force_scan=True)
        e.svc.run_jobs()


def check_clean(e, c):
    assert unnamed(e, c) == []
    assert uploads(e) == {}
    assert e.fd.violations == []
    assert set(e.files(c["id"]).values()) == {"SYNCED"}, e.files(c["id"])


KILLS = ["upload.after_transfer#1", "sync.after_upload#1"]


# ---- the write-ahead entry ----------------------------------------------------------------------------------------------
def test_an_upload_is_written_down_before_the_transfer_and_struck_out_when_the_file_is_synced():
    e, c = world()
    seen = {}

    def during(local, path):
        seen["transfer"] = uploads(e)

    def hook(name):
        if name in ("upload.after_planned", "upload.after_transfer", "sync.after_upload"):
            seen.setdefault(name, uploads(e))
    e.fd.on_upload = during
    faults.set_hook(hook)
    try:
        e.sync(c["id"])
    finally:
        faults.set_hook(None)
    for when in ("upload.after_planned", "transfer", "upload.after_transfer", "sync.after_upload"):
        assert seen[when].get("new.bin") == md5(BYTES), (when, seen)
    assert e.files(c["id"])["new.bin"] == "SYNCED" and uploads(e) == {}


def test_a_single_file_container_is_written_down_too():
    e = new_env("b69f")
    d = e.add_collection("Files", mode="file")
    with open(os.path.join(d, "disk.img"), "wb") as fh:
        fh.write(BYTES)
    e.svc.handle("scan", {})
    seen = {}
    faults.set_hook(lambda n: seen.setdefault(n, uploads(e)))
    try:
        e.sync()
    finally:
        faults.set_hook(None)
    assert seen["upload.after_planned"] == {"disk.img": md5(BYTES)} == seen["upload.after_transfer"]
    assert uploads(e) == {}


def test_a_replaced_file_is_written_down_after_its_old_copy_went_to_history():
    e, c = world()
    e.sync(c["id"])
    put(c, "new.bin", OTHER)
    e.svc.handle("scan", {})
    seen = {}
    faults.set_hook(lambda n: seen.setdefault(n, uploads(e)))
    try:
        e.sync(c["id"])
    finally:
        faults.set_hook(None)
    assert seen["history.after_move"] == {} and seen["upload.after_planned"] == {"new.bin": md5(OTHER)}
    assert uploads(e) == {}


def test_a_database_from_before_the_table_gets_it():
    e, c = world()
    e.svc.db.exec("DROP TABLE uploads")
    e.restart()
    e.start()
    e.sync(c["id"])
    check_clean(e, c)
    assert e.svc.db.get_meta("schema_version") == "2"


# ---- killed, and the file is still there -----------------------------------------------------------------------------------
@pytest.mark.parametrize("point", ["upload.after_planned#1", *KILLS])
def test_killed_and_the_file_is_still_there_it_is_adopted(point):
    e, c = world()
    killed_sync(e, c, point)
    assert uploads(e) == {"new.bin": md5(BYTES)}
    there = dobj(e, c, "new.bin") in e.fd.all_objects()
    assert there == (point != "upload.after_planned#1")
    sent = []

    def count(local, path):
        sent.append(path)
        e.fd.on_upload = count                             # the fake forgets its hook at every call
    e.fd.on_upload = count
    settle(e)
    e.sync(c["id"])
    check_clean(e, c)
    assert e.fd.all_objects()[dobj(e, c, "new.bin")] == md5(BYTES) and in_history(e, "new.bin") == []
    assert [p for p in sent if p.endswith("/new.bin")] == ([] if there else [dobj(e, c, "new.bin")]), "sent again"


# ---- killed, then the file is renamed or deleted ---------------------------------------------------------------------------
@pytest.mark.parametrize("point", KILLS)
@pytest.mark.parametrize("what", ["renamed", "deleted"])
def test_killed_then_the_file_is_renamed_or_deleted(point, what):
    e, c = world()
    killed_sync(e, c, point)
    assert dobj(e, c, "new.bin") in e.fd.all_objects()
    p = os.path.join(c["path"], "new.bin")
    os.rename(p, os.path.join(c["path"], "renamed.bin")) if what == "renamed" else os.unlink(p)
    settle(e)
    check_clean(e, c)
    assert dobj(e, c, "new.bin") not in e.fd.all_objects()
    (kept,) = in_history(e, "new.bin")
    assert e.fd.peek(kept) == BYTES, "never removed for good: the bytes are in the Drive history"
    if what == "renamed":
        assert e.files(c["id"])["renamed.bin"] == "SYNCED"
        assert e.fd.all_objects()[dobj(e, c, "renamed.bin")] == md5(BYTES)
    else:
        assert "new.bin" not in e.files(c["id"])
    assert any("new.bin" in x["summary"] for x in e.svc.handle("log", {})["entries"]), "it is in the log"


def test_the_container_s_manifest_can_be_written_again_and_the_restore_is_exact():
    """What B69 broke: rewrite_manifest refused the container because of the leftover."""
    e, c = world()
    killed_sync(e, c)
    os.unlink(os.path.join(c["path"], "new.bin"))
    settle(e)
    want = tree(e, c)
    assert e.offload(c["id"])["state"] == "done"
    e.fd.delete_raw(dobj(e, c, ".hotswap-manifest.json"))
    with pytest.raises(Exception):
        e.restore(c["id"])
    rep = e.svc.handle("resolve", {"container": c["id"], "action": "rewrite_manifest"})
    assert rep["missing_on_drive"] == []
    assert e.restore(c["id"])["state"] == "done" and tree(e, c) == want


def test_two_leftovers_one_renamed_one_deleted():
    e, c = world((("one.bin", BYTES), ("deep/two.bin", OTHER)))
    killed_sync(e, c)
    assert set(uploads(e)) == {"one.bin", "deep/two.bin"}
    os.rename(os.path.join(c["path"], "one.bin"), os.path.join(c["path"], "uno.bin"))
    os.unlink(os.path.join(c["path"], "deep/two.bin"))
    e.svc.db.update("containers", "id", c["id"], attention=None)
    settle(e)
    check_clean(e, c)
    assert len(in_history(e, "one.bin")) == 1 and len(in_history(e, "deep/two.bin")) == 1


def test_a_file_edited_after_the_kill_and_killed_again_then_deleted():
    e, c = world()
    killed_sync(e, c)
    put(c, "new.bin", OTHER)
    e.start()
    killed_sync(e, c)                                      # the first object to history, the second one uploaded
    assert e.fd.all_objects()[dobj(e, c, "new.bin")] == md5(OTHER) and uploads(e) == {"new.bin": md5(OTHER)}
    os.unlink(os.path.join(c["path"], "new.bin"))
    settle(e)
    check_clean(e, c)
    assert {e.fd.peek(k) for k in in_history(e, "new.bin")} == {BYTES, OTHER}


# ---- what is not ours is never touched ---------------------------------------------------------------------------------------
def test_a_user_s_own_object_beside_the_leftover_is_left_alone():
    e, c = world()
    killed_sync(e, c)
    mine = {dobj(e, c, "mine.txt"): b"put here by the owner", dobj(e, c, "deep/new.bin"): BYTES}
    for k, v in mine.items():
        e.fd.put_raw(k, v)                                 # one even with the leftover's bytes, under another name
    os.unlink(os.path.join(c["path"], "new.bin"))
    settle(e)
    assert dobj(e, c, "new.bin") not in e.fd.all_objects() and len(in_history(e, "new.bin")) == 1
    for k, v in mine.items():
        assert e.fd.peek(k) == v
    assert unnamed(e, c) == ["deep/new.bin", "mine.txt"] and e.fd.violations == []


@pytest.mark.parametrize("how", ["other bytes", "same size"])
def test_an_object_at_the_written_down_name_with_other_bytes_is_left_alone(how):
    e, c = world()
    killed_sync(e, c)
    k = dobj(e, c, "new.bin")
    data = b"the owner's own file" if how == "other bytes" else bytes([BYTES[0] ^ 1]) + BYTES[1:]
    e.fd.put_raw(k, data)
    os.unlink(os.path.join(c["path"], "new.bin"))
    settle(e)
    assert e.fd.peek(k) == data and in_history(e, "new.bin") == [] and uploads(e) == {}


def test_a_name_a_file_row_still_has_is_left_to_that_row():
    """A file that was synced once and is being replaced is USER_DELETED when it vanishes: the delete grace owns it."""
    e, c = world()
    e.sync(c["id"])
    put(c, "new.bin", OTHER)
    e.svc.handle("scan", {})
    killed_sync(e, c)
    os.unlink(os.path.join(c["path"], "new.bin"))
    settle(e)
    assert e.files(c["id"])["new.bin"] == "USER_DELETED" and uploads(e) == {}
    assert e.fd.all_objects()[dobj(e, c, "new.bin")] == md5(OTHER)


def test_an_entry_whose_transfer_never_happened_is_struck_out():
    e, c = world()
    killed_sync(e, c, "upload.after_planned#1")
    os.unlink(os.path.join(c["path"], "new.bin"))
    settle(e)
    check_clean(e, c)
    assert in_history(e, "new.bin") == []


@pytest.mark.parametrize("why", ["busy", "unmanaged", "mass_delete", "root_missing"])
def test_nothing_is_moved_while_the_container_is(why):
    e, c = world()
    killed_sync(e, c)
    e.start()
    os.unlink(os.path.join(c["path"], "new.bin"))
    e.svc.db.exec("DELETE FROM files WHERE rel='new.bin'")                       # as the scan does
    if why == "busy":
        e.svc.ctx.busy[c["id"]] = "offload"
    elif why == "unmanaged":
        e.svc.db.update("containers", "id", c["id"], managed=0)
    else:
        e.svc.db.update("containers", "id", c["id"], attention=why)
    e.svc.recovery.recover_remote()
    assert dobj(e, c, "new.bin") in e.fd.all_objects() and uploads(e) == {"new.bin": md5(BYTES)}
    e.svc.ctx.busy.clear()
    e.svc.db.update("containers", "id", c["id"], managed=1, attention=None)
    e.svc.recovery.recover_remote()
    assert dobj(e, c, "new.bin") not in e.fd.all_objects() and uploads(e) == {}


# ---- Drive down, dry-run, and killed again ------------------------------------------------------------------------------------
def test_drive_down_at_recovery():
    e, c = world()
    killed_sync(e, c)
    os.unlink(os.path.join(c["path"], "new.bin"))
    e.fd.offline = True
    settle(e)
    assert uploads(e) == {"new.bin": md5(BYTES)}, "kept until Drive answers"
    e.fd.offline = False
    e.clock.advance(seconds=61)
    e.svc.tick(force_scan=True)
    e.svc.run_jobs()
    check_clean(e, c)
    assert len(in_history(e, "new.bin")) == 1


@pytest.mark.parametrize("op", ["lsjson", "moveto"])
def test_drive_fails_in_the_middle_of_the_clean_up(op):
    e, c = world()
    killed_sync(e, c)
    os.unlink(os.path.join(c["path"], "new.bin"))
    e.start()
    e.svc.db.exec("DELETE FROM files WHERE rel='new.bin'")
    e.fd.fail_next(op)
    e.svc.recovery.recover_remote()
    assert uploads(e) == {"new.bin": md5(BYTES)} and dobj(e, c, "new.bin") in e.fd.all_objects()
    e.svc.recovery.recover_remote()
    settle(e)
    check_clean(e, c)
    assert len(in_history(e, "new.bin")) == 1


@pytest.mark.parametrize("point", ["history.after_op_planned#1", "history.after_move#1", "leftover.after_history_move#1"])
def test_killed_again_during_the_clean_up(point):
    e, c = world()
    killed_sync(e, c)
    os.unlink(os.path.join(c["path"], "new.bin"))
    e.start()
    e.svc.db.exec("DELETE FROM files WHERE rel='new.bin'")
    e.clock.advance(seconds=61)
    _crash_child(e, "tick", c["id"], point)
    e.restart()
    settle(e)
    check_clean(e, c)
    assert len(in_history(e, "new.bin")) == 1
    assert e.svc.db.scalar("SELECT COUNT(*) FROM remote_ops WHERE status IN ('PLANNED','MOVED')", (), 0) == 0


def test_dry_run_moves_nothing_and_go_live_is_not_blocked():
    e, c = world()
    killed_sync(e, c)
    e.restart(e.cfg.with_changes(mode={"mode": "dry-run"}))
    os.unlink(os.path.join(c["path"], "new.bin"))
    settle(e)
    assert dobj(e, c, "new.bin") in e.fd.all_objects() and uploads(e) == {"new.bin": md5(BYTES)}
    checks = {x["name"]: x for x in e.svc.handle("go-live", {"check": True})["checks"]}
    assert checks["journal"]["ok"], checks["journal"]
    e.restart(e.cfg)
    settle(e)
    check_clean(e, c)
    assert len(in_history(e, "new.bin")) == 1


def test_the_entry_survives_a_failed_transfer_and_the_next_sync_finishes_it():
    e, c = world()
    e.fd.corrupt_next_upload = 1
    r = e.sync(c["id"])
    assert "new.bin" in json.dumps(r) and e.files(c["id"])["new.bin"] == "NEW"
    assert uploads(e) == {"new.bin": md5(BYTES)}
    e.svc.db.update("containers", "id", c["id"], next_retry_at=None)
    e.sync(c["id"])
    check_clean(e, c)


# ---- a database that lost commits (a disk that lied, a backup put back): an entry may be older than the truth --------------
def test_an_object_the_drive_manifest_names_is_never_a_leftover():
    """The upload WAS recorded and the file is offloaded; the database only remembers the entry. The object is the user's
    only copy. It stays where it is."""
    e, c = world()
    e.sync(c["id"])
    k = dobj(e, c, "new.bin")
    e.svc.db.exec("INSERT INTO uploads(rel,container_id,md5,size,created_at) VALUES(?,?,?,?,0)",
                  (k.split("/", 1)[1], c["id"], md5(BYTES), len(BYTES)))
    e.svc.db.exec("DELETE FROM files WHERE rel='new.bin'")
    os.unlink(os.path.join(c["path"], "new.bin"))
    e.svc.recovery.recover_remote()
    assert e.fd.peek(k) == BYTES and in_history(e, "new.bin") == [] and uploads(e) == {}


def test_without_a_manifest_to_ask_nothing_is_moved():
    e, c = world()
    killed_sync(e, c)
    e.start()
    os.unlink(os.path.join(c["path"], "new.bin"))
    e.svc.db.exec("DELETE FROM files WHERE rel='new.bin'")
    man = dobj(e, c, ".hotswap-manifest.json")
    data = e.fd.peek(man)
    e.fd.delete_raw(man)
    e.svc.recovery.recover_remote()
    assert dobj(e, c, "new.bin") in e.fd.all_objects() and uploads(e) == {"new.bin": md5(BYTES)}
    e.fd.put_raw(man, data)
    e.svc.recovery.recover_remote()
    assert dobj(e, c, "new.bin") not in e.fd.all_objects() and uploads(e) == {}


def test_a_file_that_is_there_again_is_left_to_the_next_scan():
    e, c = world()
    killed_sync(e, c)
    e.start()
    e.svc.db.exec("DELETE FROM files WHERE rel='new.bin'")                    # dropped by a scan, then put back by the user
    e.svc.recovery.recover_remote()
    assert dobj(e, c, "new.bin") in e.fd.all_objects() and uploads(e) == {"new.bin": md5(BYTES)}
    settle(e)
    check_clean(e, c)
    assert e.files(c["id"])["new.bin"] == "SYNCED" and in_history(e, "new.bin") == []


def test_the_database_backup_on_drive_carries_no_entries():
    import sqlite3
    e, c = world()
    killed_sync(e, c)
    assert uploads(e) == {"new.bin": md5(BYTES)}
    assert e.svc.backup_state()
    p = os.path.join(e.root, "backup-copy.db")
    with open(p, "wb") as fh:
        fh.write(e.fd.peek(f"{e.area_id}/_state/state.db"))
    d = sqlite3.connect(p)
    assert d.execute("SELECT COUNT(*) FROM uploads").fetchone() == (0,)
    assert d.execute("SELECT COUNT(*) FROM files").fetchone()[0] > 9
    d.close()
    assert uploads(e) == {"new.bin": md5(BYTES)}, "the live database keeps its own"
