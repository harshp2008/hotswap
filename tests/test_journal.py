"""Phase 1: schema, state machine (every transition), container state rule, write-ahead journal."""
import itertools
import json
import os
import sqlite3

import pytest

from hotswap.db import Database
from hotswap.errors import IllegalTransition
from hotswap.journal import (ALLOWED, FILE_STATES, Journal, check_transition, container_state)
from hotswap.util import FakeClock


@pytest.fixture
def jr(tmp_path):
    db = Database(str(tmp_path / "state.db"))
    db.exec("INSERT INTO collections(id,name,path,mode,created_at) VALUES(1,'Games','/x/Games','dir',0)")
    db.exec("INSERT INTO containers(id,collection_id,name,path,drive_path,registered_at) VALUES('c1',1,'g','/x/Games/g','a/Games/g--c1',0)")
    return Journal(db, FakeClock(), str(tmp_path / "plans"))


def add_file(jr, rel, state="SYNCED"):
    return jr.db.exec("INSERT INTO files(container_id,rel,state) VALUES('c1',?,?)", (rel, state)).lastrowid


def test_db_uses_wal_and_synchronous_full(tmp_path):
    db = Database(str(tmp_path / "s.db"))
    assert db.scalar("PRAGMA journal_mode") == "wal"
    assert db.scalar("PRAGMA synchronous") == 2          # FULL
    assert db.scalar("PRAGMA foreign_keys") == 1


@pytest.mark.parametrize("old,new", [(o, n) for o in FILE_STATES for n in FILE_STATES])
def test_every_state_pair(jr, old, new):
    """All 64 pairs: allowed ones succeed, everything else raises, self transitions are no-ops."""
    fid = add_file(jr, "f", old)
    if old == new or new in ALLOWED[old]:
        jr.set_file_state(fid, new)
        assert jr.db.scalar("SELECT state FROM files WHERE id=?", (fid,)) == new
    else:
        with pytest.raises(IllegalTransition):
            jr.set_file_state(fid, new)
        assert jr.db.scalar("SELECT state FROM files WHERE id=?", (fid,)) == old


def test_documented_main_path_and_exits_are_allowed():
    path = ["NEW", "SYNCED", "EVICTING", "EVICTED", "RESTORING", "SYNCED"]
    for a, b in zip(path, path[1:]):
        check_transition(a, b)
    check_transition("SYNCED", "DIRTY")
    check_transition("DIRTY", "SYNCED")
    check_transition("SYNCED", "USER_DELETED")          # lower row: a user delete
    check_transition("EVICTED", "LOST")                 # lower row: a lost file
    check_transition("EVICTING", "SYNCED")              # cancelled plan row
    check_transition("EVICTING", "DIRTY")               # changed after the plan


def test_eviction_cannot_skip_the_journalled_state():
    with pytest.raises(IllegalTransition):
        check_transition("SYNCED", "EVICTED")
    with pytest.raises(IllegalTransition):
        check_transition("NEW", "EVICTING")
    with pytest.raises(IllegalTransition):
        check_transition("DIRTY", "EVICTING")           # unverified files never enter eviction


@pytest.mark.parametrize("counts,restoring,expect", [
    ({}, False, "LOCAL"),
    ({"SYNCED": 5}, False, "LOCAL"),
    ({"SYNCED": 3, "NEW": 1, "DIRTY": 1}, False, "LOCAL"),
    ({"SYNCED": 3, "EVICTED": 2}, False, "PARTIAL"),
    ({"EVICTED": 5}, False, "OFFLOADED"),
    ({"EVICTED": 5, "SYNCED": 0}, False, "OFFLOADED"),
    ({"EVICTED": 2, "RESTORING": 3}, False, "OFFLOADED"),
    ({"EVICTED": 2, "RESTORING": 1, "SYNCED": 2}, False, "PARTIAL"),
    ({"EVICTED": 2}, True, "RESTORING"),
    ({"SYNCED": 5}, True, "RESTORING"),
    ({"USER_DELETED": 2, "SYNCED": 1}, False, "LOCAL"),
    ({"LOST": 1, "SYNCED": 1}, False, "LOCAL"),
])
def test_container_state_rule(counts, restoring, expect):
    assert container_state(counts, restoring=restoring) == expect


def test_recompute_container_state_from_rows(jr):
    add_file(jr, "a", "SYNCED")
    add_file(jr, "b", "EVICTED")
    assert jr.recompute_container_state("c1") == "PARTIAL"
    jr.db.exec("UPDATE files SET state='EVICTED'")
    assert jr.recompute_container_state("c1") == "OFFLOADED"
    jr.db.exec("UPDATE files SET state='SYNCED'")
    assert jr.recompute_container_state("c1") == "LOCAL"


def test_begin_txn_is_one_commit_with_all_rows_and_a_readable_plan_file(jr, tmp_path):
    rows = [("a/b.bin", 100, "md5a"), ("c.bin", 50, "md5c")]
    tid = jr.begin_txn("EVICT", "c1", who="auto", reason="free space 3.1 GB, need 8 GB", rules="rule3:biggest", rows=rows)
    t = jr.db.one("SELECT * FROM txns WHERE id=?", (tid,))
    assert (t["status"], t["planned_bytes"], t["who"], t["reason"], t["rules"]) == (
        "PLANNED", 150, "auto", "free space 3.1 GB, need 8 GB", "rule3:biggest")        # invariant 8: why + which rule
    assert [(r["rel"], r["status"]) for r in jr.pending_rows(tid)] == [("a/b.bin", "PLANNED"), ("c.bin", "PLANNED")]
    doc = json.loads(open(os.path.join(jr.plans_dir, f"{tid}.json")).read())
    assert [f["path"] for f in doc["files"]] == ["a/b.bin", "c.bin"] and doc["reason"].startswith("free space")


def test_begin_txn_rolls_back_atomically(jr):
    class Boom(Exception):
        pass
    with pytest.raises(Boom):
        with jr.db.tx():
            jr.begin_txn("EVICT", "c1", who="auto", reason="r", rules="x", rows=[("a", 1, "m")])
            raise Boom()
    assert jr.db.scalar("SELECT COUNT(*) FROM txns") == 0 and jr.db.scalar("SELECT COUNT(*) FROM plan") == 0


def test_mark_done_cancel_finish(jr):
    tid = jr.begin_txn("EVICT", "c1", who="user", reason="r", rules="x", rows=[("a", 1, "m"), ("b", 2, "m"), ("c", 3, "m")])
    jr.mark_done(tid, ["a"])
    jr.cancel_rows(tid, ["b"], "changed")
    assert [r["rel"] for r in jr.pending_rows(tid)] == ["c"]
    assert jr.db.scalar("SELECT note FROM plan WHERE rel='b'") == "changed"
    assert jr.unfinished()[0]["id"] == tid
    jr.finish(tid, "DONE", "ok")
    assert jr.unfinished() == []
    assert jr.db.scalar("SELECT status FROM txns WHERE id=?", (tid,)) == "DONE"


def test_dry_run_txn_is_not_unfinished(jr):
    tid = jr.begin_txn("EVICT", "c1", who="auto", reason="r", rules="x", rows=[("a", 1, "m")], dry_run=True)
    assert jr.db.scalar("SELECT status FROM txns WHERE id=?", (tid,)) == "DRYRUN"
    assert jr.unfinished() == []


def test_reservations_sum_and_clear_on_finish(jr):
    t1 = jr.begin_txn("RESTORE", "c1", who="user", reason="r", rules="", rows=[])
    t2 = jr.begin_txn("RESTORE", "c1", who="user", reason="r", rules="", rows=[])
    jr.reserve(t1, 100)
    jr.reserve(t2, 50)
    assert jr.reserved_bytes() == 150
    jr.finish(t1, "DONE", "")
    assert jr.reserved_bytes() == 50


def test_committed_plan_survives_process_death(tmp_path):
    """synchronous=FULL + WAL: reopen the file without any clean close and the plan is there."""
    path = str(tmp_path / "d.db")
    db = Database(path)
    db.exec("INSERT INTO collections(id,name,path,mode,created_at) VALUES(1,'G','/g','dir',0)")
    db.exec("INSERT INTO containers(id,collection_id,name,path,drive_path,registered_at) VALUES('c',1,'g','/g/g','p',0)")
    j = Journal(db, FakeClock(), str(tmp_path / "plans"))
    tid = j.begin_txn("EVICT", "c", who="auto", reason="r", rules="x", rows=[("a", 1, "m")])
    # do not close db: open a second connection exactly like a restarted process
    db2 = sqlite3.connect(path)
    assert db2.execute("SELECT COUNT(*) FROM plan WHERE txn_id=?", (tid,)).fetchone()[0] == 1
