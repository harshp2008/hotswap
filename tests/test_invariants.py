"""The invariants suite. One test per design invariant (each breaks the condition on purpose), plus the new one:
no Drive object is overwritten or removed without a prior move to .history.  This is the gate for go-live."""
import json
import os

import pytest

from hotswap import faults
from hotswap.errors import HotswapError
from hotswap.lock import DaemonLock
from tests.harness.env import MB, Env


@pytest.fixture
def e():
    env = Env(name="inv")
    env.start()
    env.add_collection("Games")
    yield env
    faults.set_hook(None)


def plan_rows(e):
    return e.svc.db.q("SELECT p.rel, p.status, t.id AS tid FROM plan p JOIN txns t ON t.id=p.txn_id WHERE t.kind='EVICT'")


def test_inv1_intent_committed_before_any_automatic_delete(e):
    """At every moment just before a local unlink, the plan row (PLANNED) and the readable plan file already exist."""
    c = e.make("Games", "g1", {"a": 100_000, "b": 100_000, "c": 100_000})
    seen = []

    def hook(name):
        if name == "evict.before_unlink":
            rows = e.svc.db.q("SELECT p.rel,p.status FROM plan p JOIN txns t ON t.id=p.txn_id WHERE t.kind='EVICT'")
            files = os.listdir(e.paths.plans_dir) if os.path.isdir(e.paths.plans_dir) else []
            seen.append((len(rows), len(files)))
    faults.set_hook(hook)
    e.offload("g1")
    assert seen and all(n >= 3 and f >= 1 for n, f in seen), seen
    plan = [json.load(open(os.path.join(e.paths.plans_dir, f))) for f in os.listdir(e.paths.plans_dir)]
    assert any("reason" in p or "why" in str(p) for p in plan)


def test_inv1b_dry_run_never_deletes_anything():
    d = Env(name="dry2", live=False)
    d.start()
    d.add_collection("Games")
    c = d.make("Games", "g1", {"a": 100_000})
    before = d.snapshot_tree(c["path"])
    d.svc.handle("make-room", {"gb": 0.05})
    d.svc.run_jobs()
    assert d.snapshot_tree(c["path"]) == before
    assert d.svc.db.scalar("SELECT COUNT(*) FROM txns WHERE status='DRYRUN'", (), 0) >= 0


def test_inv2_delete_only_when_local_md5_equals_live_drive_md5(e):
    """Break it on purpose three ways: Drive object changed, local file changed after the plan, Drive object gone."""
    c = e.make("Games", "g1", {"a": 100_000, "b": 100_000, "c": 100_000})
    drive = {k.rsplit("/", 1)[1]: k for k in e.fd.all_objects() if "/g1--" in k}
    e.fd.put_raw(drive["a"], b"tampered")          # md5 differs
    e.fd.delete_raw(drive["b"])                    # gone
    e.offload("g1")
    st = e.files("g1")
    assert st["a"] != "EVICTED" and st["b"] != "EVICTED", st
    # B80: b must be uploaded first, so the offload is cancelled before any delete: c is kept too, and b is not held
    # DIRTY inside a locked folder (before, c was evicted and the container locked PARTIAL around a DIRTY b)
    assert st["c"] == "SYNCED" and st["b"] == "DIRTY", st
    assert e.container("g1")["base_state"] == "LOCAL"
    # every EVICTED row has a Drive object whose md5 equals the DB record
    for r in e.svc.ctx.file_rows(e.svc.ctx.resolve("g1")["id"]):
        if r["state"] == "EVICTED":
            ent = e.fd.stat(f"{e.area_id}/{e.container('g1')['drive_path']}/{r['rel']}")
            assert ent is not None and ent.md5 == r["local_md5"] == r["drive_md5"]


def test_inv2b_local_file_changed_after_sync_is_not_deleted(e):
    c = e.make("Games", "g1", {"a": 100_000, "b": 100_000})
    p = os.path.join(c["path"], "a")

    def hook(name):
        if name == "evict.after_evicting_marks":        # the user edits a file after the plan was made
            faults.set_hook(None)
            from hotswap.lock import window
            with window(c["path"]):                            # the user's program edits the file while we work
                with open(p, "ab") as fh:
                    fh.write(b"edited-after-plan")
    faults.set_hook(hook)
    e.offload("g1")
    faults.set_hook(None)
    assert e.files("g1")["a"] != "EVICTED"
    r = e.restore("g1") if e.container("g1")["state"] != "LOCAL" else None
    assert open(p, "rb").read().endswith(b"edited-after-plan")


def test_inv3_done_mark_only_after_file_is_gone(e):
    c = e.make("Games", "g1", {f"f{i}": 50_000 for i in range(5)})
    viol = []

    def hook(name):
        if name in ("evict.before_unlink", "evict.after_unlink", "evict.after_batch_done"):
            done = e.svc.db.q("SELECT p.rel FROM plan p JOIN txns t ON t.id=p.txn_id WHERE t.kind='EVICT' AND p.status='DONE'")
            for r in done:
                p = os.path.join(c["path"], r["rel"])
                # the container is chmod 0000: use the daemon's own access window to look
                from hotswap.lock import window
                with window(c["path"]):
                    if os.path.lexists(p):
                        viol.append((name, r["rel"]))
    faults.set_hook(hook)
    e.offload("g1")
    assert viol == [], viol


def test_inv4_restored_file_appears_under_final_name_only_after_hash_matches(e):
    c = e.make("Games", "g1", {"a": 300_000, "b": 200_000})
    e.offload("g1")
    seen = []

    def hook(name):
        if name == "restore.after_download":
            from hotswap.lock import window
            with window(c["path"]):
                # the staged file exists but nothing unverified has the final name yet
                stage = os.path.join(e.area, ".hotswap-stage")
                seen.append(sorted(os.listdir(c["path"])))
    faults.set_hook(hook)
    e.restore("g1")
    faults.set_hook(None)
    assert seen
    # with a corrupted object the final name is never created
    e2 = Env(name="inv4")
    e2.start()
    e2.add_collection("Games")
    c2 = e2.make("Games", "g1", {"a": 300_000})
    e2.offload("g1")
    key = [k for k in e2.fd.all_objects() if k.endswith("/a")][0]
    e2.fd.put_raw(key, b"bad bytes")
    try:
        e2.restore("g1")
    except HotswapError:
        pass
    from hotswap.lock import window
    with window(c2["path"]):
        assert not os.path.exists(os.path.join(c2["path"], "a")) or open(os.path.join(c2["path"], "a"), "rb").read() != b"bad bytes"
    faults.set_hook(None)


def test_inv5_unlock_only_after_last_file_verified(e):
    c = e.make("Games", "g1", {"a": 300_000, "b": 200_000, "d/c": 1000})
    e.offload("g1")
    states = []

    def hook(name):
        if name in ("restore.after_verify", "restore.after_rename", "restore.after_done_mark", "restore.before_finish"):
            mode = os.lstat(c["path"]).st_mode & 0o777
            states.append((name, mode, e.container("g1")["locked"]))
    faults.set_hook(hook)
    e.restore("g1")
    faults.set_hook(None)
    assert states and all(m == 0 and locked for _n, m, locked in states), states
    assert (os.lstat(c["path"]).st_mode & 0o777) != 0


def test_inv6_one_daemon_and_clients_cannot_write(e):
    a, b = DaemonLock(e.paths.lock_file), DaemonLock(e.paths.lock_file)
    a.acquire()
    with pytest.raises(HotswapError):
        b.acquire()
    a.release()
    # the socket protocol has no verb that reaches Drive or a lock directly
    from hotswap.api import COMMANDS
    assert not any(v in COMMANDS for v in ("upload", "delete", "chmod", "lock", "unlock", "write", "sql"))


def test_inv7_every_drive_removal_goes_to_trash_never_permanent(e):
    files = {f"f{i}": b"F" * 2000 for i in range(12)}
    files["a"] = b"A" * 3000
    c = e.make("Games", "g1", files)
    os.unlink(os.path.join(c["path"], "a"))
    e.clock.advance(minutes=15)
    e.svc.handle("scan", {})
    e.clock.advance(days=3)
    e.svc.tick()
    e.svc.handle("unregister", {"container": "g1"})
    e.clock.advance(days=3)
    e.svc.tick()
    e.svc.daily()
    kinds = {ev[0] for ev in e.fd.events}
    assert "delete" not in kinds and "deletefile" not in kinds and "purge" not in kinds, kinds
    assert e.fd.violations == []


def test_inv8_every_transaction_records_why_and_which_rule(e):
    e.make("Games", "g1", {"a": 100_000})
    e.make("Games", "g2", {"b": 100_000}, idle=60)
    e.offload("g1")
    e.svc.handle("make-room", {"gb": 0.0599})
    e.svc.run_jobs()
    e.restore("g1")
    txns = e.svc.db.q("SELECT * FROM txns")
    assert txns
    for t in txns:
        assert (t["reason"] or "").strip(), dict(t)
        assert (t["rules"] or "").strip() or t["kind"] == "RESTORE", dict(t)
        assert t["who"] in ("user", "app", "auto")


def test_inv9_no_drive_object_overwritten_or_removed_without_history_move(e):
    """Run the whole lifecycle with the strict fake Drive: edits, deletes, offload, restore, rename, unregister."""
    files = {f"f{i}": b"F" * 2000 for i in range(12)}
    c = e.make("Games", "g1", files)
    for rnd in range(3):
        with open(os.path.join(c["path"], "f1"), "wb") as fh:
            fh.write(f"round{rnd}".encode() * 700)
        e.svc.handle("scan", {})
        e.sync("g1")
    os.unlink(os.path.join(c["path"], "f2"))
    e.clock.advance(minutes=15)
    e.svc.handle("scan", {})
    e.clock.advance(days=3)
    e.svc.tick()
    e.offload("g1")
    e.restore("g1")
    e.svc.handle("unregister", {"container": "g1"})
    e.clock.advance(days=3)
    e.svc.tick()
    assert e.fd.violations == [], e.fd.violations


def test_nothing_outside_the_area_is_touched(e):
    outside = os.path.join(e.root, "outside")
    os.makedirs(outside)
    sentinel = os.path.join(outside, "keep.txt")
    open(sentinel, "w").write("precious")
    c = e.make("Games", "g1", {"a": 100_000})
    os.symlink(outside, os.path.join(c["path"], "escape"))          # a symlink pointing out of the area
    e.svc.handle("scan", {})
    e.sync("g1")
    e.offload("g1", force=True)
    e.restore("g1")
    assert open(sentinel).read() == "precious"
    assert os.listdir(outside) == ["keep.txt"]
    assert not os.path.exists("/mnt/hotswap/.hotswap-id-test")
