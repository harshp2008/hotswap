"""D24: the container state comes from the database rows of the user's files, never from which files are on disk.
Our own root markers (.hotswap-id, .hotswap-keep) stay local in every state and never count."""
import os

from hotswap.offload import MARKERS
from tests.harness.env import Env


def setup():
    e = Env(name="d24")
    e.add_collection("Games")
    return e


def marker_rows(e, cid):
    return {r["rel"]: r["state"] for r in e.svc.db.q("SELECT rel, state FROM files WHERE container_id=? AND rel IN (?,?)",
                                                     (cid, *MARKERS))}


def test_full_offload_is_offloaded_with_marker_local_and_restore_is_local():
    e = setup()
    c = e.make("Games", "G", {"a.bin": 3000, "sub/b.bin": 2000})
    e.offload(c["id"])
    assert e.container(c["id"])["state"] == "OFFLOADED"
    assert all(s != "EVICTED" for s in marker_rows(e, c["id"]).values())     # the marker was never offloaded
    assert {r: s for r, s in e.files(c["id"]).items() if r not in MARKERS} == {"a.bin": "EVICTED", "sub/b.bin": "EVICTED"}
    e.restore(c["id"])
    assert e.container(c["id"])["state"] == "LOCAL"
    assert os.path.isfile(os.path.join(c["path"], ".hotswap-id"))
    e.svc.close()


def test_partial_offload_is_partial():
    e = setup()
    c = e.make("Games", "G", {"a.bin": 3000, "b.bin": 2000})
    e.svc.offload_engine.offload(c["id"], ["a.bin"], who="test", reason="test", rules="test")
    assert e.files(c["id"])["a.bin"] == "EVICTED"
    assert e.container(c["id"])["state"] == "PARTIAL"
    e.svc.close()


def test_marker_row_never_decides_the_state():
    """Only the marker is local and every user file is EVICTED -> OFFLOADED, not PARTIAL; a marker row in any
    state on a fully local container -> LOCAL."""
    e = setup()
    c = e.make("Games", "G", {"a.bin": 3000, "b.bin": 2000})
    j = e.svc.ctx.journal
    db = e.svc.db
    db.exec("UPDATE files SET state='EVICTED' WHERE container_id=? AND rel NOT IN (?,?)", (c["id"], *MARKERS))
    db.exec("UPDATE files SET state='SYNCED' WHERE container_id=? AND rel IN (?,?)", (c["id"], *MARKERS))
    assert j.recompute_container_state(c["id"]) == "OFFLOADED"
    db.exec("UPDATE files SET state='SYNCED' WHERE container_id=?", (c["id"],))
    for st in ("EVICTED", "NEW", "DIRTY", "USER_DELETED"):
        db.exec("UPDATE files SET state=? WHERE container_id=? AND rel=?", (st, c["id"], ".hotswap-id"))
        assert j.recompute_container_state(c["id"]) == "LOCAL", st
    db.exec("UPDATE files SET state='EVICTED' WHERE container_id=? AND rel='a.bin'", (c["id"],))
    assert j.recompute_container_state(c["id"]) == "PARTIAL"            # the database says so: PARTIAL
    e.svc.close()


def test_deleted_marker_on_a_local_container_does_not_make_it_partial():
    e = setup()
    c = e.make("Games", "G", {"a.bin": 3000})
    os.unlink(os.path.join(c["path"], ".hotswap-id"))
    e.svc.tick(force_scan=True)
    e.svc.run_jobs()
    row = dict(e.svc.db.one("SELECT state, attention FROM containers WHERE id=?", (c["id"],)))
    notes = [dict(n) for n in e.svc.db.q("SELECT kind, message FROM notices")]
    assert row["state"] == "LOCAL", (row, notes, marker_rows(e, c["id"]))
    e.svc.close()


def test_cleaner_never_plans_a_marker():
    e = setup()
    for i in range(3):
        e.make("Games", f"G{i}", {"a.bin": 6 << 20, "b.bin": 4 << 20})
    for i in range(3):
        e.svc.handle("keep", {"container": f"G{i}"}) if i == 0 else None
    e.svc.handle("make-room", {"gb": 0.06, "wait": 60})
    e.svc.run_jobs()
    rels = [r["rel"] for r in e.svc.db.q("SELECT rel FROM plan")]
    assert rels, "the cleaner planned nothing: the test did not exercise it"
    assert not any(os.path.basename(r) in MARKERS for r in rels), rels
    assert e.fd.violations == []
    e.svc.close()
