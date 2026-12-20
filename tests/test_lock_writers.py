"""The nine commands that change containers on the connection's thread (scan, rebuild, hook upload, keep, unkeep, undo, unregister,
resolve, register) never run beside the daemon's own jobs and ticks (B85 to B89), and a `history-restore` that waited for its turn
does not replace a file that was saved meanwhile (B90). They use the lock of D74, as `sync` and `history-restore` do.

Three layers: what went wrong in the audit of run b83-b84 (the same overlaps, forced by `tests/harness/audit_probe.py`); the turn itself,
the same for all nine; and that nobody who holds the turn can wait for somebody who needs it.
"""
import json
import os
import threading
import time

import pytest

from hotswap import cli, service
from hotswap.api import ApiServer
from hotswap.errors import AreaUnmounted, HotswapError, Refused
from tests.harness import audit_probe as probe
from tests.harness.env import Env
from tests.harness.overlap import STUCK_S, drive_like_google
from tests.test_history_restore_overlap import history_world, key, on_drive, restore
from tests.test_hooks import entry, hook, make_world, metro, write_script
from tests.test_sync_overlap import A, B, V0, Held, beside, put, worker_sync

PATIENCE = 0.7


def new(files=None):
    e = Env(name="lkw")
    e.start()
    e.add_collection("Games")
    return e, e.make("Games", "g1", files or {"a.bin": 3000, "b.bin": 2000, "save.dat": b"one " * 50})


def overlap(first, point, second):
    return probe.overlap(first, point, second, patience=PATIENCE)


def scan_held(e, first, second):
    """`first` held inside its scan, after it read the rows and before it writes (audit_probe, with less patience)."""
    real, probe.overlap = probe.overlap, overlap_fast
    try:
        return probe._scan_held(e, first, second)
    finally:
        probe.overlap = real


_slow_overlap = probe.overlap


def overlap_fast(first, point, second):
    return _slow_overlap(first, point, second, PATIENCE)


def tick(e):
    return lambda: e.svc.tick(force_scan=True)


def ticks(e, n=3):
    for _ in range(n):
        e.clock.advance(minutes=31)
        e.svc.tick(force_scan=True)
        e.svc.run_jobs()


def job(e, kind, cid, args):
    def run():
        j = e.svc._submit(kind, cid, "user", args)
        e.svc.run_jobs()
        return j
    return run


def verified(e, cid):
    rep = e.svc.handle("verify", {"container": cid, "wait": 60})["result"]
    assert rep["ok"], [f for c in rep["containers"] for f in c["files"] if f["status"] != "OK"]


# ---- what the audit saw, one overlap per command -----------------------------------------------------------------------------
def test_scan_beside_the_ticks_scan():
    """B85: that tick failed with an IntegrityError."""
    e, c = new()
    with open(os.path.join(c["path"], "new.dat"), "wb") as fh:
        fh.write(b"n" * 100)
    one, two, ran_beside = scan_held(e, tick(e), lambda: e.svc.handle("scan", {}))
    assert isinstance(one, dict) and isinstance(two, dict), (one, two)
    assert not ran_beside


def test_scan_beside_the_daemons_sync():
    """B85: the new file was uploaded and stayed out of the Drive manifest: `verify` said MISSING."""
    e, c = new()
    for n in ("a.bin", "b.bin"):
        put(e, os.path.join(c["path"], n), os.urandom(500))
    e.svc.handle("scan", {})
    with open(os.path.join(c["path"], "new.dat"), "wb") as fh:
        fh.write(b"n" * 100)
    _one, _two, ran_beside = scan_held(e, lambda: e.svc.handle("scan", {}), job(e, "sync", c["id"], {"force": True}))
    ticks(e)
    man = {m["path"] for m in e.svc.sync.live_manifest(e.svc.ctx.row(c["id"]))["files"]}
    assert "new.dat" in man, man
    verified(e, c["id"])
    assert not ran_beside


def test_rebuild_beside_a_tick():
    """B86: the rebuild stopped half way and the container got a second Drive folder."""
    e, c = new()
    e.lose_database()
    e.start()
    probe.stop_before(e.svc.rebuilder, "_insert", "probe.inserting")
    one, two, ran_beside = overlap(lambda: e.svc.handle("rebuild", {}), "probe.inserting", tick(e))
    assert isinstance(one, dict) and isinstance(two, dict), (one, two)
    ticks(e, 2)
    assert [r["id"] for r in e.svc.db.q("SELECT id FROM containers")] == [c["id"]], "another identity"
    assert open(os.path.join(c["path"], ".hotswap-id")).read().strip() == c["id"]
    assert {k.split("/")[2] for k in e.fd.all_objects() if k.split("/")[1] == "Games"} == {f"g1--{c['id'][:8]}"}
    verified(e, c["id"])
    assert not ran_beside


@pytest.mark.parametrize("op", ["upload", "approve", "form", "reset"])
@pytest.mark.parametrize("fresh", [True, False])
def test_hook_upload_beside_the_ticks_upload(fresh, op):
    """B87: an overwrite without a history move, and two Drive objects of one name."""
    e, c = new()
    hk = e.svc.ctx.hooks
    form = {"desktop_entries": [{"name": "G", "exec": "run.sh"}]}

    def script(text):
        os.makedirs(hk.dir_for(c["id"]), exist_ok=True)
        with open(hk.script_path(c["id"], "onboard"), "w") as fh:
            fh.write(text)
        hk._set(c["id"], meta_dirty=1)
    if op == "reset":                                       # it reads form.json, which a first `form` wrote
        e.svc.handle("hook", {"op": "form", "container": c["id"], "form": form})
        if fresh:
            for k in [k for k in e.fd.all_objects() if "/.meta/" in k]:
                e.fd.delete_raw(k)
    script("#!/bin/sh\n# one\n")
    if not fresh:
        hk.upload_meta(c["id"])
        script("#!/bin/sh\n# two\n")
    drive_like_google(e.fd)
    one, two, ran_beside = overlap(lambda: e.svc.handle("hook", {"op": op, "container": c["id"], "form": form}),
                                   "drive.upload_started", tick(e))
    assert isinstance(one, dict) and "pending" not in one and isinstance(two, dict), (one, two)
    assert e.fd.violations == [] and not e.fd.duplicates, (e.fd.violations, e.fd.duplicates)
    assert not ran_beside


def test_keep_during_an_offload_says_what_the_container_is_now():
    """B88: it said "pinned" in the middle of an offload that went through all the same."""
    e, c = new()
    one, two, ran_beside = overlap(job(e, "offload", c["id"], {"manual": True, "force": True}), "evict.after_lock",
                                   lambda: e.svc.handle("keep", {"container": c["id"]}))
    assert one.state == "done" and e.svc.ctx.row(c["id"])["state"] == "OFFLOADED"
    assert not ran_beside, "keep answered while the offload was still deleting"
    assert two["pinned"] and two["state"] == "OFFLOADED" and "hotswap restore" in two["note"], two
    assert e.svc.ctx.row(c["id"])["pinned"] == 1
    e.svc.handle("restore", {"container": c["id"], "wait": 60})
    with pytest.raises(Refused) as x:
        e.offload(c["id"])
    assert x.value.code == "pinned"


def test_unkeep_beside_a_restore(monkeypatch):
    """B88: the restored folder was closed (mode 0) until a later tick opened it."""
    import hotswap.catalog as cat
    from hotswap import faults
    e, c = new()
    e.offload("g1")
    e.svc.db.update("containers", "id", c["id"], pinned=1, pin_source="api")
    exists = os.path.exists

    def exists_(p):
        if str(p).endswith(cat.KEEP_MARKER):
            faults.crashpoint("probe.window")
        return exists(p)
    monkeypatch.setattr(cat.os.path, "exists", exists_)
    one, two, ran_beside = overlap(lambda: e.svc.handle("unkeep", {"container": c["id"]}), "probe.window",
                                   job(e, "restore", c["id"], {}))
    monkeypatch.setattr(cat.os.path, "exists", exists)
    assert one["pinned"] is False and two.state == "done", (one, two)
    r = e.svc.ctx.row(c["id"])
    assert r["state"] == "LOCAL" and not r["locked"] and not r["pinned"]
    assert os.lstat(c["path"]).st_mode & 0o700 == 0o700, "a LOCAL folder is closed"
    assert not ran_beside


def test_undo_of_a_rename_beside_the_daemons_sync():
    """B89: the folder moved away under the upload; that sync failed and set a back-off."""
    e, c = new()
    there = c["path"] + "-renamed"
    os.rename(c["path"], there)
    e.svc.handle("scan", {})
    n = e.svc.db.one("SELECT id FROM oplog WHERE kind='rename' ORDER BY id DESC")["id"]
    put(e, os.path.join(there, "a.bin"), b"edited" * 50)
    e.svc.handle("scan", {})
    one, two, ran_beside = overlap(job(e, "sync", c["id"], {"force": True}), "upload.after_planned",
                                   lambda: e.svc.handle("undo", {"id": n}))
    assert one.state == "done" and one.result["errors"] == [], one.result
    assert two["undone"] == n and os.path.isdir(c["path"]) and not os.path.exists(there)
    assert e.svc.ctx.row(c["id"])["retry_count"] == 0
    verified(e, c["id"])
    assert not ran_beside


def test_unregister_beside_the_daemons_sync():
    e, c = new()
    put(e, os.path.join(c["path"], "a.bin"), os.urandom(500))
    e.svc.handle("scan", {})
    one, two, ran_beside = overlap(job(e, "sync", c["id"], {"force": True}), "manifest.after_tmp_written",
                                   lambda: e.svc.handle("unregister", {"container": c["id"], "delete_from_drive": True}))
    assert one.result["errors"] == [] and two["unmarked"] == "g1", (one.result, two)
    assert e.svc.ctx.row(c["id"])["managed"] == 0 and e.fd.violations == []
    assert not ran_beside


def test_resolve_rewrite_manifest_beside_a_tick():
    e, c = new()
    e.offload("g1")
    k = f"{e.svc.ctx.area_id}/{e.svc.ctx.row(c['id'])['drive_path']}/.hotswap-manifest.json"
    e.fd.delete_raw(k)
    try:
        e.restore("g1")
    except HotswapError:
        pass
    assert e.svc.ctx.row(c["id"])["attention"] == "manifest_missing"
    one, two, ran_beside = overlap(lambda: e.svc.handle("resolve", {"container": c["id"], "action": "rewrite_manifest"}),
                                   "manifest.after_tmp_written", tick(e))
    assert one["action"] == "rewrite_manifest" and isinstance(two, dict), (one, two)
    assert k in e.fd.all_objects() and e.fd.violations == []
    verified(e, c["id"])
    assert not ran_beside


def test_register_beside_the_ticks_scan():
    e, c = new()
    p = os.path.join(os.path.dirname(c["path"]), "g2")
    os.makedirs(p)
    with open(os.path.join(p, "x.bin"), "wb") as fh:
        fh.write(b"x" * 99)
    probe.stop_before(e.svc.catalog, "collection_for", "probe.registering")
    one, two, ran_beside = overlap(lambda: e.svc.handle("register", {"path": p}), "probe.registering", tick(e))
    assert isinstance(one, dict) and isinstance(two, dict), (one, two)       # it was "already a container" before
    rows = e.svc.db.q("SELECT id FROM containers WHERE path=?", (p,))
    assert [r["id"] for r in rows] == [one["container"]["id"]]
    assert open(os.path.join(p, ".hotswap-id")).read().strip() == rows[0]["id"]
    assert not ran_beside


# ---- the turn, the same for all nine -------------------------------------------------------------------------------------------
NINE = ["scan", "rebuild", "hook", "keep", "unkeep", "undo", "unregister", "resolve", "register"]


def scene(what):
    """g0 has a save to upload (the daemon's work); returns (e, id of g0, the command, has it been done?, where to hold it)."""
    e, c = new()
    g0 = e.make("Games", "g0", {"save.dat": V0})
    put(e, os.path.join(g0["path"], "save.dat"), A)
    e.svc.handle("scan", {})
    cid, svc, db = c["id"], e.svc, e.svc.db
    games = os.path.dirname(c["path"])

    def row():
        return db.one("SELECT * FROM containers WHERE id=?", (cid,))
    if what == "scan":
        with open(os.path.join(c["path"], "new.dat"), "wb") as fh:
            fh.write(b"n" * 100)
        ask, done, inside = ("scan", {}), lambda: "new.dat" in e.files(cid), (svc.catalog, "detect_moves")
    elif what == "rebuild":
        db.exec("DELETE FROM files WHERE container_id=?", (cid,))
        db.exec("DELETE FROM containers WHERE id=?", (cid,))
        ask, done, inside = ("rebuild", {}), lambda: row() is not None, (svc.rebuilder, "_insert")
    elif what == "hook":
        hk = svc.ctx.hooks
        os.makedirs(hk.dir_for(cid), exist_ok=True)
        with open(hk.script_path(cid, "onboard"), "w") as fh:
            fh.write("#!/bin/sh\n")
        ask = ("hook", {"op": "upload", "container": cid})
        done, inside = lambda: any("/.meta/" in k for k in e.fd.all_objects()), (hk, "upload_meta")
    elif what == "keep":
        ask, done, inside = ("keep", {"container": "g1"}), lambda: row()["pinned"] == 1, (svc.catalog, "reconcile_pin")
    elif what == "unkeep":
        svc.handle("keep", {"container": "g1"})
        ask, done, inside = ("unkeep", {"container": "g1"}), lambda: row()["pinned"] == 0, (svc.ctx, "state_changed")
    elif what == "undo":
        os.rename(c["path"], c["path"] + "-x")
        svc.catalog.detect_moves()
        n = db.one("SELECT id FROM oplog WHERE kind='rename' ORDER BY id DESC")["id"]
        ask, done, inside = ("undo", {"id": n}), lambda: os.path.isdir(c["path"]), (svc.catalog, "move_back")
    elif what == "unregister":
        ask, done = ("unregister", {"container": "g1"}), lambda: row()["managed"] == 0
        inside = (svc.ctx.hooks, "on_unregister")
    elif what == "resolve":
        db.update("containers", "id", cid, attention="mass_delete")
        ask = ("resolve", {"container": "g1", "action": "clear"})
        done, inside = lambda: row()["attention"] is None, (svc.ctx.oplog, "record")
    else:
        p = os.path.join(games, "g2")
        os.makedirs(p)
        ask = ("register", {"path": p})
        done = lambda: db.one("SELECT 1 FROM containers WHERE path=?", (p,)) is not None          # noqa: E731
        inside = (svc.catalog, "collection_for")
    return e, g0["id"], lambda: svc.handle(*ask), done, inside


def print_of(e):
    """Everything a command could have changed: the records, the log, Drive, the folders and their markers."""
    tree = sorted((dp, tuple(sorted(dn)), tuple(sorted(fs))) for dp, dn, fs in os.walk(e.area))
    return ([tuple(r) for r in e.svc.db.q("SELECT * FROM containers ORDER BY id")],
            [tuple(r) for r in e.svc.db.q("SELECT * FROM files ORDER BY id")],
            e.svc.db.scalar("SELECT COUNT(*) FROM oplog", (), 0), e.fd.all_objects(), tree)


@pytest.mark.parametrize("what", NINE)
def test_it_waits_for_the_daemons_job(what):
    """It changes nothing while it waits, `status` still answers, and it does its work when the job is done."""
    e, g0, ask, done, _inside = scene(what)
    with Held(worker_sync(e, g0), "upload.after_transfer") as h:
        before = print_of(e)
        t, out = beside(ask)
        assert t.is_alive() and out == [], f"it did not wait: {out}"
        assert print_of(e) == before and not done(), "it changed something while it waited"
        began = time.time()
        assert e.svc.handle("status", {}) and e.svc.handle("jobs", {}) and e.svc.handle("list", {})
        assert time.time() - began < 2
        assert h.release() == 1
        t.join(STUCK_S)
    assert isinstance(out[0], dict) and done(), out
    assert e.files(g0)["save.dat"] == "SYNCED"


@pytest.mark.parametrize("what", NINE)
def test_the_daemon_waits_for_it(what):
    e, g0, ask, done, (obj, name) = scene(what)
    probe.stop_before(obj, name, "probe.inside")
    with Held(ask, "probe.inside") as h:
        t, out = beside(tick(e))
        assert t.is_alive() and out == [], f"the tick ran beside it: {out}"
        t2, out2 = beside(worker_sync(e, g0))
        assert t2.is_alive() and out2 == [], f"a job ran beside it: {out2}"
        assert isinstance(h.release(), dict), h.out
        t.join(STUCK_S)
        t2.join(STUCK_S)
    assert isinstance(out[0], dict) and out2, (out, out2)
    assert done()


@pytest.mark.parametrize("what", NINE)
def test_it_gives_up_with_busy_and_changes_nothing(what, monkeypatch):
    monkeypatch.setattr(service, "SYNC_WAIT_S", 0.2)
    e, g0, ask, done, _inside = scene(what)
    with Held(worker_sync(e, g0), "upload.after_planned") as h:
        before = print_of(e)
        t, out = beside(ask)
        t.join(STUCK_S)
        assert isinstance(out[0], Refused) and out[0].code == "busy", out
        assert "the daemon has been busy with something else for" in str(out[0]) and "hotswap jobs" in str(out[0]), out
        assert print_of(e) == before and not done()
        h.release()
    assert isinstance(ask(), dict) and done()


@pytest.mark.parametrize("what", ["scan", "undo", "unregister", "resolve", "register", "rebuild"])
def test_the_area_is_checked_again_after_the_wait(what):
    """Unmounted during the wait: nothing is written into the empty mount point, and no record changes."""
    e, g0, ask, done, _inside = scene(what)
    marker = os.path.join(e.svc.ctx.mount, ".hotswap-area-id")
    with Held(worker_sync(e, g0), "manifest.after_rename") as h:
        t, out = beside(ask)
        assert t.is_alive() and out == [], out
        os.rename(marker, marker + ".away")
        h.release()
        t.join(STUCK_S)
    was_done = done()
    os.rename(marker + ".away", marker)
    assert isinstance(out[0], AreaUnmounted) and not was_done, out


@pytest.mark.parametrize("what", ["keep", "unkeep", "hook"])
def test_what_never_needed_the_area_still_does_not(what):
    """A pin is a record first (its marker follows later), the scripts are outside the area."""
    e, _g0, ask, done, _inside = scene(what)
    marker = os.path.join(e.svc.ctx.mount, ".hotswap-area-id")
    os.rename(marker, marker + ".away")
    out = ask()
    os.rename(marker + ".away", marker)
    assert isinstance(out, dict) and done()


BAD = [("keep", {"container": "nope"}, "not_found"), ("unkeep", {"container": "nope"}, "not_found"),
       ("unregister", {"container": "nope"}, "not_found"), ("resolve", {"container": "nope", "action": "clear"}, "not_found"),
       ("resolve", {"container": "g1", "action": "clear"}, "bad_state"), ("resolve", {"action": "clear"}, "bad_request"),
       ("resolve", {"action": "clock-ok"}, "bad_state"), ("undo", {"id": 99999}, "not_found"),
       ("register", {}, "bad_request"), ("hook", {"op": "upload", "container": "nope"}, "not_found"),
       ("hook", {"op": "upload"}, "bad_request")]


@pytest.mark.parametrize("cmd,args,code", BAD, ids=[f"{c}-{k}" for c, _a, k in BAD])
def test_what_is_refused_is_refused_at_once(cmd, args, code):
    e, g0, _ask, _done, _inside = scene("scan")
    with Held(worker_sync(e, g0), "upload.after_transfer") as h:
        t, out = beside(lambda: e.svc.handle(cmd, args))
        assert not t.is_alive() and isinstance(out[0], Refused) and out[0].code == code, out
        h.release()


@pytest.mark.parametrize("cmd,args", [("rebuild", {"dry": True}), ("keep", {"container": "g1"})])
def test_what_changes_nothing_does_not_wait(cmd, args):
    e, g0, _ask, _done, _inside = scene("scan")
    if cmd == "keep":
        e.svc.handle("keep", args)                           # it is pinned already
    with Held(worker_sync(e, g0), "upload.after_transfer") as h:
        before = print_of(e)
        t, out = beside(lambda: e.svc.handle(cmd, args))
        assert not t.is_alive() and isinstance(out[0], dict), out
        assert print_of(e) == before
        h.release()


def test_two_scans_typed_at_once():
    e, c = new()
    with open(os.path.join(c["path"], "new.dat"), "wb") as fh:
        fh.write(b"n" * 100)
    one, two, ran_beside = scan_held(e, lambda: e.svc.handle("scan", {}), lambda: e.svc.handle("scan", {}))
    assert isinstance(one, dict) and isinstance(two, dict) and not ran_beside, (one, two)


def test_a_container_renamed_or_offloaded_during_the_wait_is_seen_as_it_is_now():
    e, c = new()
    with e.svc._work:                                        # this thread is the worker
        t, out = beside(lambda: e.svc.handle("unregister", {"container": "g1"}))
        assert t.is_alive() and out == [], out
        job(e, "offload", c["id"], {"manual": True, "force": True})()
        assert e.svc.ctx.row(c["id"])["state"] == "OFFLOADED"
    t.join(STUCK_S)
    assert isinstance(out[0], Refused) and out[0].code == "not_local_synced", out
    assert e.svc.ctx.row(c["id"])["managed"] == 1
    e.restore("g1")
    with e.svc._work:
        t, out = beside(lambda: e.svc.handle("keep", {"container": "g1"}))
        assert t.is_alive() and out == [], out
        os.rename(c["path"], c["path"] + "-new")
        e.svc.tick(force_scan=True)
    t.join(STUCK_S)
    assert out[0] == {"pinned": True, "container": "g1-new"} and e.svc.ctx.row(c["id"])["pinned"], out


@pytest.mark.parametrize("what", ["unregister", "resolve", "undo"])
def test_an_offload_queued_during_the_wait_refuses_it(what):
    """B10 asked again: what changes the container must not slip in between an offload that was asked for and its run."""
    e, g0, ask, done, _inside = scene(what)
    cid = e.svc.db.one("SELECT id FROM containers WHERE id<>?", (g0,))["id"]
    with Held(worker_sync(e, g0), "upload.after_transfer") as h:
        t, out = beside(ask)
        assert t.is_alive() and out == [], out
        j = e.svc._submit("offload", cid, "user", {"manual": True, "force": True})
        j.state, j.wake_at = "waiting_network", e.clock.now() + 3600       # the held worker must not simply run it
        h.release()
        t.join(STUCK_S)
    assert isinstance(out[0], Refused) and out[0].code == "busy" and not done(), out


@pytest.mark.parametrize("what", ["undo", "keep"])
def test_the_same_undo_typed_twice_happens_once(what):
    e, g0, ask, done, _inside = scene(what)
    if what == "keep":                                       # the undo of a pin: nothing on the disk stops a second one
        ask()
        n = e.svc.db.one("SELECT id FROM oplog WHERE kind='pin' ORDER BY id DESC")["id"]
        ask = lambda: e.svc.handle("undo", {"id": n})        # noqa: E731
    with Held(worker_sync(e, g0), "upload.after_transfer") as h:
        (t1, out1), (t2, out2) = beside(ask), beside(ask)
        assert t1.is_alive() and t2.is_alive(), (out1, out2)
        h.release()
        t1.join(STUCK_S)
        t2.join(STUCK_S)
    ok, no = sorted((out1[0], out2[0]), key=lambda r: isinstance(r, Exception))
    assert isinstance(ok, dict) and isinstance(no, Refused) and no.code == "already_undone", (ok, no)
    assert e.svc.db.scalar("SELECT COUNT(*) FROM oplog WHERE kind='undo'", (), 0) == 1


# ---- nobody who holds the turn waits for somebody who needs it -------------------------------------------------------------------
@pytest.fixture
def loop():
    """The daemon's own worker loop on a thread, ticking all the time. Returns start(e)."""
    stops = []

    def start(e):
        stop = threading.Event()
        t = threading.Thread(target=e.svc.serve_jobs, args=(stop, 0.05), daemon=True)
        t.start()
        while not getattr(e.svc, "_worker_alive", False):
            time.sleep(0.01)
        stops.append((stop, t))
    yield start
    for stop, t in stops:
        stop.set()
        t.join(STUCK_S)
        assert not t.is_alive(), "the worker is stuck"


@pytest.mark.parametrize("what", NINE)
def test_the_real_worker_loop_and_each_command(what, loop):
    e, g0, ask, done, _inside = scene(what)
    loop(e)
    e.svc._submit("sync", g0, "auto", {"force": True})
    t, out = beside(ask)
    t.join(STUCK_S)
    assert not t.is_alive(), "stuck"
    if what in ("register", "rebuild") and e.svc.db.scalar("SELECT COUNT(*) FROM containers", (), 0) == (3 if what == "register" else 2):
        assert isinstance(out[0], dict) or out[0].code == "already_registered", out      # a tick came first and registered it
        return
    assert isinstance(out[0], dict), out
    assert done()


@pytest.mark.parametrize("what", ["resolve", "undo"])
def test_a_command_that_waits_for_its_own_job_does_not_hold_the_turn(what, loop):
    """`resolve --action restore` and the undo of an offload queue a job and may wait for it: the worker needs the turn."""
    e, c = new()
    e.offload("g1")
    if what == "resolve":
        e.svc.db.update("containers", "id", c["id"], attention="lost_files")
        ask = ("resolve", {"container": "g1", "action": "restore", "wait": 20})
    else:
        n = e.svc.db.one("SELECT id FROM oplog WHERE kind='offload' ORDER BY id DESC")["id"]
        ask = ("undo", {"id": n, "wait": 20})
    loop(e)
    began = time.time()
    r = e.svc.handle(*ask)
    assert r["state"] == "done" and time.time() - began < 10, r
    assert e.svc.ctx.row(c["id"])["state"] == "LOCAL"


def test_hook_scripts_can_make_their_launchers_while_the_turn_is_held():
    """register and unregister run the container's script inside their turn, and a tick inside its own. The script's `hotswap hook
    desktop-entry` comes in on another connection: it must not need the turn."""
    w = make_world()
    try:
        c = metro(w)
        assert not os.path.exists(entry(w, c))
        began = time.time()
        w.e.svc.tick(force_scan=True)                        # reconcile runs onboard.sh
        assert os.path.exists(entry(w, c))
        w.e.sync(c["id"])
        w.e.svc.handle("unregister", {"container": "metro"})  # offboard.sh
        assert not os.path.exists(entry(w, c))
        w.e.svc.handle("register", {"path": c["path"]})       # onboard.sh
        assert os.path.exists(entry(w, c))
        assert time.time() - began < 15, "a script ran into its time limit"
        assert [r["timed_out"] for r in w.e.svc.db.q("SELECT timed_out FROM hook_runs")].count(1) == 0
    finally:
        w.srv.stop()


def test_a_hook_script_that_types_one_of_the_nine_is_stopped_by_its_time_limit():
    """The limit of D74, now for nine more commands: the script waits for the very tick that runs it. The daemon goes on, the
    container is as before. The limit ends the script's command while it waits, so it is taken back and does nothing (B94; before
    that it ran when the tick was over)."""
    w = make_world(hooks_cfg={"timeout_s": 2})
    try:
        c = metro(w, form=False)
        write_script(w, c, "onboard", "#!/bin/sh\nexec hotswap keep metro\n")
        hook(w, c, "approve")
        began = time.time()
        w.e.svc.tick(force_scan=True)
        assert time.time() - began < 15
        assert w.e.svc.db.one("SELECT timed_out FROM hook_runs ORDER BY id DESC")["timed_out"] == 1
        end = time.time() + 10
        while any(t.name == "api-conn" for t in threading.enumerate()) and time.time() < end:
            time.sleep(0.05)
        assert not w.e.svc.ctx.row(c["id"])["pinned"] and w.e.svc.ctx.row(c["id"])["state"] == "LOCAL"
        assert isinstance(w.e.svc.tick(force_scan=True), dict)
        assert w.e.svc.handle("keep", {"container": "metro"})["pinned"] is True      # the turn is free
    finally:
        w.srv.stop()


ARGV = {"scan": ["scan"], "rebuild": ["rebuild"], "hook": ["hook", "upload", "g1"], "keep": ["keep", "g1"], "unkeep": ["unkeep", "g1"],
        "undo": ["undo", "1"], "unregister": ["unregister", "g1"], "resolve": ["resolve", "g1", "--action", "clear"],
        "register": ["register", "/tmp/nowhere"]}


@pytest.mark.parametrize("what", NINE)
def test_the_command_line_waits_longer_than_the_turn_can_take(what, monkeypatch, capsys):
    """Else it would say "timed out" while the daemon still keeps its place in the queue, and runs it later."""
    seen = []

    class Client:
        def __init__(self, _path, timeout=120.0):
            seen.append(timeout)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def request(self, cmd, args, who):
            seen.append(cmd)
            return {"ok": True, "result": {}}
    monkeypatch.setattr(cli, "Client", Client)
    assert cli.main(["--socket", "/nowhere", *ARGV[what]]) == 0
    assert seen[1] == what and seen[0] >= service.SYNC_WAIT_S + 1800, seen


def test_the_command_line_shows_busy(monkeypatch, capsys):
    monkeypatch.setattr(service, "SYNC_WAIT_S", 1)
    e, g0, _ask, _done, _inside = scene("keep")
    srv = ApiServer(e.svc, e.paths.socket)
    srv.start()
    try:
        with Held(worker_sync(e, g0), "upload.after_planned") as h:
            assert cli.main(["--socket", e.paths.socket, "keep", "g1"]) == 1
            assert "busy" in capsys.readouterr().err
            h.release()
        assert cli.main(["--socket", e.paths.socket, "--json", "keep", "g1"]) == 0
        assert json.loads(capsys.readouterr().out)["result"]["pinned"] is True
    finally:
        srv.stop()


# ---- B90: saved while a history-restore waits ------------------------------------------------------------------------------------
def same_size_same_time(path):
    """A save that size and modification time do not show."""
    st = os.lstat(path)
    with open(path, "r+b") as fh:
        fh.write(b"X")
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))


def replaced(path):
    """Many programs save so: a new file, renamed over the old one."""
    with open(path + ".new", "wb") as fh:
        fh.write(B)
    os.replace(path + ".new", path)


SAVES = {"written": lambda p: open(p, "wb").write(B), "replaced": replaced, "same size and time": same_size_same_time, "deleted": os.unlink}


@pytest.mark.parametrize("kind", ["dir", "file"])
@pytest.mark.parametrize("how", SAVES)
def test_b90_a_save_while_the_restore_waits_stops_it(how, kind):
    e, cid, path, rel, ask = history_world(kind)
    with Held(worker_sync(e, cid), "upload.after_transfer") as h:
        t, out = beside(restore(e, ask))
        assert t.is_alive() and out == [], out
        SAVES[how](path)
        h.release()
        saved = open(path, "rb").read() if os.path.exists(path) else None
        drive, log = e.fd.all_objects(), e.svc.db.scalar("SELECT COUNT(*) FROM oplog", (), 0)
        rows = [tuple(r) for r in e.svc.db.q("SELECT * FROM files ORDER BY id")]
        t.join(STUCK_S)
    assert (open(path, "rb").read() if os.path.exists(path) else None) == saved, "the save is gone"
    assert isinstance(out[0], Refused) and out[0].code == "file_changed", out
    assert "changed meanwhile" in str(out[0]) and "ask again" in str(out[0]).lower(), out
    assert e.svc.db.scalar("SELECT COUNT(*) FROM oplog", (), 0) == log
    assert [tuple(r) for r in e.svc.db.q("SELECT * FROM files ORDER BY id")] == rows
    if how == "deleted":
        return
    assert e.fd.all_objects() == drive, "something moved on Drive"
    if how == "same size and time":                          # no scan sees such a save (it goes by size and time)
        return
    e.svc.handle("sync", {"container": cid})                # the save reaches Drive, and asking again does it
    assert on_drive(e, saved) == []
    assert restore(e, ask)()["local_outcome"] == "placed" and open(path, "rb").read() == V0
    assert on_drive(e, saved, A) == [] and e.fd.peek(key(e, cid, rel)) == V0


def test_b90_a_file_that_appears_while_it_waits():
    """No local file when it was typed, so nothing was confirmed; the game writes it during the wait."""
    e, cid, path, _rel, ask = history_world("dir")
    e.svc.handle("sync", {"container": cid})
    os.unlink(path)
    e.svc.handle("scan", {})
    put(e, os.path.join(os.path.dirname(path), "other.bin"), b"work for the daemon")
    with Held(worker_sync(e, cid), "manifest.after_tmp_written") as h:
        t, out = beside(restore(e, {k: v for k, v in ask.items() if k != "replace_local"}))
        assert t.is_alive() and out == [], out
        put(e, path, B)
        h.release()
        drive = e.fd.all_objects()
        t.join(STUCK_S)
    assert isinstance(out[0], Refused) and out[0].code == "file_changed", out
    assert open(path, "rb").read() == B and e.fd.all_objects() == drive


def test_b90_an_untouched_file_is_replaced_after_the_wait():
    """The daemon's own upload reads the file; that is not a change."""
    e, cid, path, _rel, ask = history_world("dir")
    with Held(worker_sync(e, cid), "sync.before_upload") as h:
        t, out = beside(restore(e, ask))
        assert t.is_alive() and out == [], out
        open(path, "rb").read()
        h.release()
        t.join(STUCK_S)
    assert out[0]["local_outcome"] == "placed" and open(path, "rb").read() == V0 and on_drive(e, A) == []
