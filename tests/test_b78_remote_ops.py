"""B78 and its class: an open Drive operation (`remote_ops` PLANNED or MOVED) that recovery replays against a state that
moved on, on a PARTIAL (locked) container.

The journal states involved in B78 (campaign seed 1706):
  remote_ops  kind REPLACE, status MOVED: the old copy went to history, the new upload FAILED (no crash; put_file and
              put_batch leave the op open when the transfer or its verify fails)
  files       the same file uploaded and verified by a later sync: SYNCED, drive_md5 == the live Drive object
  containers  then partly offloaded: PARTIAL, locked 0000
Recovery (at the next tick, or at the next start) took the open op for "a crash between the move and the new upload" and
marked the SYNCED file DIRTY without looking at Drive. A DIRTY file in a locked container is never synced: the record
said "not on Drive" for a file that was, and the I2 invariant failed.

Recovery now reconciles an open file op against the actual state (D67): live Drive object vs the record, the history
copy vs the record, and the local bytes vs the record. Every case here ends with recovery on a PARTIAL locked container
and checks: no NEW / DIRTY row in a locked container, every SYNCED / EVICTED row has its recorded MD5 live on Drive, no
open op left, a restore gives back exactly the expected tree, and Drive saw no overwrite without a history move.
"""
import hashlib
import os

import pytest

from hotswap.lock import is_locked, window
from tests.test_integrity_faults import _crash_child, new_env, tree


def md5(b: bytes) -> str:
    return hashlib.md5(b, usedforsecurity=False).hexdigest()


def open_ops(e):
    return [dict(o) for o in e.svc.db.q("SELECT * FROM remote_ops WHERE status IN ('PLANNED','MOVED')")]


def dobj(e, c, rel):
    return f"{e.area_id}/{e.svc.ctx.row(c['id'])['drive_path']}/{rel}"


def write(c, rel, data: bytes):
    p = os.path.join(c["path"], rel)
    with window(c["path"]) if is_locked(c["path"]) else _Null():
        with open(p, "wb") as fh:
            fh.write(data)


class _Null:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def check_records(e, c):
    """I2 / I6 on one container, as the campaign checks them."""
    d = e.container(c["id"])
    objs = e.fd.all_objects()
    rows = e.svc.db.q("SELECT * FROM files WHERE container_id=?", (c["id"],))
    if is_locked(c["path"]):
        bad = [(r["rel"], r["state"]) for r in rows if r["state"] in ("NEW", "DIRTY")]
        assert not bad, f"I2: a locked {d['state']} container holds rows that are never synced: {bad}"
    for r in rows:
        if r["type"] != "file" or r["rel"] in (".hotswap-id", ".hotswap-keep"):
            continue
        if r["state"] in ("SYNCED", "EVICTED"):
            assert objs.get(dobj(e, c, r["rel"])) == r["drive_md5"], \
                f"I6 {r['rel']} {r['state']}: Drive {objs.get(dobj(e, c, r['rel']))} != recorded {r['drive_md5']}"
    assert e.fd.violations == [], f"I1 {e.fd.violations}"


def recover(e, how):
    if how == "restart":
        e.restart()
        e.start()
    e.clock.advance(seconds=61)
    e.svc.tick()
    e.svc.run_jobs()


def finish(e, c, want):
    assert open_ops(e) == [], open_ops(e)
    r = e.restore(c["id"])
    assert r.get("state") in ("done", None) or "already" in str(r), r
    assert e.container(c["id"])["state"] == "LOCAL", e.container(c["id"])
    assert tree(e, c) == want
    e.sync(c["id"])
    assert all(s in ("SYNCED",) for rel, s in e.files(c["id"]).items()), e.files(c["id"])
    check_records(e, c)


# ---- B78 itself: the op left open by a failed upload ------------------------------------------------------------------
@pytest.mark.parametrize("how", ["tick", "restart"])
def test_b78_a_replace_left_open_by_a_failed_upload_leaves_the_verified_file_synced(how):
    e = new_env("b78")
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 3000, "c.bin": 3000})
    write(c, "a.bin", b"N" * 2468)
    e.svc.handle("scan", {})
    e.fd.fail_next("upload")
    e.sync(c["id"])                                            # the old copy goes to history, the upload fails
    assert e.files(c["id"])["a.bin"] == "DIRTY"
    assert [o["status"] for o in open_ops(e)] == ["MOVED"]
    e.sync(c["id"])                                            # uploaded and verified; the op is still open
    assert e.files(c["id"])["a.bin"] == "SYNCED"
    want = tree(e, c)
    e.svc.offload_engine.offload(c["id"], ["b.bin"], who="user", reason="t", rules="t")
    assert e.container(c["id"])["state"] == "PARTIAL" and is_locked(c["path"])
    recover(e, how)
    assert e.files(c["id"])["a.bin"] == "SYNCED", dict(e.svc.db.one("SELECT * FROM files WHERE rel='a.bin'"))
    check_records(e, c)
    finish(e, c, want)


def test_b78_an_open_op_whose_file_really_changed_still_makes_it_dirty_in_an_open_container():
    """The other side: the local bytes differ from the record. Then the file is DIRTY and synced, as before."""
    e = new_env("b78d")
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 3000})
    write(c, "a.bin", b"N" * 2468)
    e.svc.handle("scan", {})
    e.fd.fail_next("upload")
    e.sync(c["id"])
    assert [o["status"] for o in open_ops(e)] == ["MOVED"]
    # Drive lost the new copy again (by hand) while the record says SYNCED with an old stat: only a re-upload helps
    e.sync(c["id"])
    e.fd.delete_raw(dobj(e, c, "a.bin"))
    write(c, "a.bin", b"M" * 2468)                             # and the local bytes changed since
    e.svc.tick()
    e.svc.run_jobs()
    e.sync(c["id"])
    assert e.files(c["id"])["a.bin"] == "SYNCED"
    assert e.fd.peek(dobj(e, c, "a.bin")) == b"M" * 2468
    assert open_ops(e) == []
    check_records(e, c)


def test_b78_a_synced_file_whose_drive_copy_is_gone_in_a_locked_container_gets_it_back_from_history():
    """An open REPLACE whose new upload never arrived, the file SYNCED with the bytes that went to history, in a
    locked container: the history copy equals the record, so it is copied back server side. No DIRTY row inside the
    lock, nothing read from the locked folder."""
    e = new_env("b78h")
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 3000, "c.bin": 3000})
    want = tree(e, c)
    e.svc.offload_engine.offload(c["id"], ["b.bin"], who="user", reason="t", rules="t")
    # the state a lost commit leaves: the move done and journaled, the row still SYNCED with the old bytes
    e.svc.ctx.store.preserve(f"{e.svc.ctx.row(c['id'])['drive_path']}/a.bin", kind="REPLACE", container_id=c["id"])
    assert [o["status"] for o in open_ops(e)] == ["MOVED"] and e.fd.all_objects().get(dobj(e, c, "a.bin")) is None
    recover(e, "tick")
    assert e.files(c["id"])["a.bin"] == "SYNCED"
    check_records(e, c)
    finish(e, c, want)


def test_b78_a_synced_file_with_no_copy_on_drive_in_a_locked_container_waits_and_is_uploaded_once_open():
    """Neither the live object nor the history copy holds the recorded bytes, the file SYNCED inside a locked
    container. DIRTY there would never be synced (B78's lie); nothing is read from the lock either. The op waits with a
    notice; once a restore has opened the container, the next tick marks it DIRTY and the sync uploads it."""
    e = new_env("b78w")
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 3000, "c.bin": 3000})
    want = tree(e, c)
    e.svc.offload_engine.offload(c["id"], ["b.bin"], who="user", reason="t", rules="t")
    _op, hrel = e.svc.ctx.store.preserve(f"{e.svc.ctx.row(c['id'])['drive_path']}/a.bin", kind="REPLACE",
                                         container_id=c["id"])
    e.fd.delete_raw(f"{e.area_id}/{hrel}")                     # and the history copy is gone too (by hand)
    for how in ("tick", "restart"):
        recover(e, how)
        assert e.files(c["id"])["a.bin"] == "SYNCED"
        assert [o["status"] for o in open_ops(e)] == ["MOVED"]
        assert any(n["kind"] == "drive_op_waiting" for n in e.svc.handle("notices", {})["notices"])
    assert e.restore(c["id"])["state"] == "done" and e.container(c["id"])["state"] == "LOCAL"
    recover(e, "tick")
    e.sync(c["id"])
    assert e.files(c["id"])["a.bin"] == "SYNCED" and open_ops(e) == []
    assert e.fd.all_objects()[dobj(e, c, "a.bin")] == md5(want["a.bin"])
    finish(e, c, want)


# ---- the class sweep: a crash at every Drive journal step, recovered on a PARTIAL locked container -------------------
MANIFEST_POINTS = ["manifest.after_tmp_written#1", "manifest.after_history_move#1", "manifest.after_rename#1"]


@pytest.mark.parametrize("point", MANIFEST_POINTS)
def test_class_a_manifest_write_killed_on_a_partial_container(point):
    """Manifest write (put_bytes: scratch object, history move, rename) killed inside an offload of a PARTIAL
    container. B64 covers the middle point with a restore; here every point, and the records after recovery."""
    e = new_env("cmf")
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 3000, "c.bin": 3000})
    want = tree(e, c)
    e.svc.offload_engine.offload(c["id"], ["a.bin"], who="user", reason="t", rules="t")
    g = e.svc.ctx.row(c["id"])["generation"]
    e.svc.db.update("containers", "id", c["id"], generation=g + 1)
    _crash_child(e, "offload", c["id"], point)
    recover(e, "restart")
    assert e.container(c["id"])["state"] in ("PARTIAL", "OFFLOADED") and is_locked(c["path"])
    check_records(e, c)
    finish(e, c, want)


DELETE_POINTS = ["history.after_op_planned#1", "history.after_move#1", "remote_delete.after_history_move#1"]


@pytest.mark.parametrize("point", DELETE_POINTS)
def test_class_a_user_delete_propagation_killed_on_a_partial_container(point):
    """A file you deleted while the container was open; the container is then partly offloaded, and the grace ends:
    the Drive copy is moved to history (REMOVE op) by a tick killed at each step."""
    e = new_env("cdel")
    c = e.make("Games", "g1", {f"{n}.bin": 3000 for n in "abcdefgh"})      # one of eight: not a mass delete
    os.unlink(os.path.join(c["path"], "c.bin"))
    e.svc.handle("scan", {})
    assert e.files(c["id"])["c.bin"] == "USER_DELETED"
    want = tree(e, c)
    e.svc.offload_engine.offload(c["id"], ["a.bin"], who="user", reason="t", rules="t")
    assert e.container(c["id"])["state"] == "PARTIAL"
    e.clock.advance(seconds=(e.cfg.sync.delete_grace_hours + 2) * 3600)
    _crash_child(e, "tick", c["id"], point)
    recover(e, "restart")
    assert dobj(e, c, "c.bin") not in e.fd.all_objects()
    check_records(e, c)
    finish(e, c, want)


HISTORY_RESTORE_POINTS = ["history.after_op_planned#1", "history.after_move#1", "history_restore.after_move#1"]


@pytest.mark.parametrize("point", HISTORY_RESTORE_POINTS)
@pytest.mark.parametrize("which", ["evicted", "local"])
def test_class_a_history_restore_killed_on_a_partial_container(point, which):
    """`history-restore` of a file of a PARTIAL container, killed after the current copy went to history and before
    the chosen version was copied back. Before the fix an EVICTED file was left with no live Drive copy (the next
    restore marked it LOST), and a local one was marked DIRTY inside the lock."""
    e = new_env("chr")
    c = e.make("Games", "g1", {"a.bin": b"A1" * 1500, "b.bin": b"B1" * 1500, "c.bin": 3000})
    for rel in ("a.bin", "b.bin"):
        write(c, rel, rel[0].encode() * 3000)
    e.svc.handle("scan", {})
    e.sync(c["id"])                                            # one older version of each in history
    want = tree(e, c)
    e.svc.offload_engine.offload(c["id"], ["b.bin"], who="user", reason="t", rules="t")
    rel = "b.bin" if which == "evicted" else "a.bin"
    _crash_child(e, "cmd", c["id"], point, {"_cmd": "history-restore", "container": c["id"], "path": rel,
                                                    **({"replace_local": True} if which == "local" else {})})
    recover(e, "restart")
    assert e.container(c["id"])["state"] == "PARTIAL" and is_locked(c["path"])
    check_records(e, c)
    finish(e, c, want)


@pytest.mark.parametrize("point", ["history.after_op_planned#1", "history.after_move#1", "upload.after_transfer#1"])
def test_class_an_upload_killed_then_the_container_partly_offloaded_before_the_next_start(point):
    """Upload (REPLACE) killed at each step; a second daemon start (recovery while LOCAL) and the next sync finish it,
    then the container is partly offloaded and the daemon started again: nothing stale is replayed inside the lock."""
    e = new_env("cup")
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 3000, "c.bin": 3000})
    write(c, "a.bin", b"N" * 2468)
    e.svc.handle("scan", {})
    _crash_child(e, "sync", c["id"], point)
    recover(e, "restart")
    e.sync(c["id"])
    assert e.files(c["id"])["a.bin"] == "SYNCED"
    want = tree(e, c)
    e.svc.offload_engine.offload(c["id"], ["b.bin"], who="user", reason="t", rules="t")
    recover(e, "restart")
    assert e.files(c["id"])["a.bin"] == "SYNCED"
    check_records(e, c)
    finish(e, c, want)


def test_an_open_op_of_a_container_with_a_running_job_is_left_to_that_job():
    """The tick retries open ops while a job may be running on the same container; that job's own op is in flight,
    not stale. It is looked at once the container is no longer busy."""
    e = new_env("b78b")
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 3000})
    e.svc.ctx.store.preserve(f"{e.svc.ctx.row(c['id'])['drive_path']}/a.bin", kind="REPLACE", container_id=c["id"])
    e.svc.ctx.busy[c["id"]] = "offload"
    rep = e.svc.recovery.recover_remote()
    assert rep["deferred"] == 1 and [o["status"] for o in open_ops(e)] == ["MOVED"]
    assert dobj(e, c, "a.bin") not in e.fd.all_objects()
    del e.svc.ctx.busy[c["id"]]
    assert e.svc.recovery.recover_remote()["put_back"] == 1 and open_ops(e) == []
    check_records(e, c)


# ---- B80: the offload's own verify made a file DIRTY, then locked the container PARTIAL --------------------------------
def test_b80_a_file_missing_on_drive_cancels_the_offload_before_the_lock_holds_it_dirty():
    """Before: a SYNCED file whose Drive copy is missing failed the verify ("missing on Drive: will be uploaded
    again") and became DIRTY; the other files were deleted and the container locked PARTIAL, where nothing is ever
    synced. Its only copy was local, and the record said it would be uploaded, until someone restored the container."""
    e = new_env("b80")
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 3000, "c.bin": 3000})
    want = tree(e, c)
    e.fd.delete_raw(dobj(e, c, "a.bin"))
    r = e.offload(c["id"])
    d = e.container(c["id"])
    assert d["state"] == "LOCAL" and not is_locked(c["path"]), (r, d)
    assert e.files(c["id"])["a.bin"] == "DIRTY" and e.files(c["id"])["b.bin"] == "SYNCED"
    check_records(e, c)
    recover(e, "tick")                                         # the tick syncs the open container
    assert e.files(c["id"])["a.bin"] == "SYNCED"
    assert e.offload(c["id"])["state"] == "done" and e.container(c["id"])["state"] == "OFFLOADED"
    check_records(e, c)
    finish(e, c, want)
