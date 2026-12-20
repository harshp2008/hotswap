"""Four things that went wrong beside the daemon, found in Stage 4 of run lock-writers:

B91  a file saved while a confirmed `history-restore` is at work was replaced, and that save was nowhere else;
B92  `hotswap touch` and the start noted by `hotswap run` did not stop an automatic offload that was already planned;
B93  `notices --ack` marked notices as read that it had not shown;
B94  a command stopped with Ctrl-C while it waited for its turn ran all the same.
"""
import json
import os
import signal
import subprocess
import sys
import threading
import time

import pytest

from hotswap import safepath, service
from hotswap.api import ApiServer, Client
from hotswap.errors import Refused
from hotswap.launch import run_wrapper
from tests.harness import audit_probe as probe
from tests.harness.env import Env
from tests.harness.overlap import STUCK_S
from tests.test_history_restore_overlap import history_world, key, on_drive, restore
from tests.test_lock_writers import SAVES, new, ticks, verified
from tests.test_sync_overlap import A, B, V0, Held, beside, put, worker_sync

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
V1 = b"version 1, the one Drive holds now " * 55
PATIENCE = 0.7


# ---- B91: saved while the restore is at work ------------------------------------------------------------------------------------
def outcome(what):
    try:
        return what()
    except Exception as x:                                   # noqa: BLE001 - what the user would see
        return x


def local(path):
    return open(path, "rb").read() if os.path.exists(path) else None


def left_over(e):
    stage = e.svc.ctx.stage_dir
    return [os.path.join(d, f) for d, _s, fs in os.walk(stage) for f in fs]


def save_at(e, path, moment, save, monkeypatch):
    """`save()` once, at one moment of a history-restore that is at work."""
    done = []

    def once():
        if not done:
            done.append(1)
            save()
    if moment == "before the download":
        real = e.svc.ctx.store.download

        def download(*a, **kw):
            once()
            return real(*a, **kw)
        monkeypatch.setattr(e.svc.ctx.store, "download", download)
    elif moment == "during the download":
        real = e.svc.ctx.store.download

        def download(*a, **kw):                              # the bytes are here, it has not answered yet
            out = real(*a, **kw)
            once()
            return out
        monkeypatch.setattr(e.svc.ctx.store, "download", download)
    else:                                                    # the last thing before the rename is comparing the contents
        real = safepath.md5_at

        def md5_at(*a, **kw):
            out = real(*a, **kw)
            once()
            return out
        monkeypatch.setattr(safepath, "md5_at", md5_at)
    return done


MOMENTS = ["before the download", "during the download", "at the replace step"]


@pytest.mark.parametrize("kind", ["dir", "file"])
@pytest.mark.parametrize("how", SAVES)
@pytest.mark.parametrize("moment", MOMENTS)
def test_b91_a_save_while_the_restore_works_is_kept(moment, how, kind, monkeypatch):
    e, cid, path, rel, ask = history_world(kind)
    saved = []
    done = save_at(e, path, moment, lambda: (SAVES[how](path), saved.append(local(path))), monkeypatch)
    out = outcome(restore(e, ask))
    assert done, "nothing was saved: the test did not do what it says"
    assert local(path) == saved[0], "the save is gone"
    assert isinstance(out, Refused) and out.code == "file_changed", out
    assert "was kept" in str(out) and "nothing on this computer was replaced" in str(out), out
    assert left_over(e) == [], "a temp copy stayed behind"
    assert on_drive(e, V0, V1) == [], "a version that Drive held is gone"
    if how == "deleted":
        return
    e.svc.handle("sync", {"container": cid})                # an ordinary sync does the rest
    assert e.fd.peek(key(e, cid, rel)) == saved[0] and local(path) == saved[0]
    assert set(e.files(cid).values()) == {"SYNCED"}
    assert on_drive(e, V0, V1) == [] and e.fd.violations == [] and not e.fd.duplicates
    verified(e, cid)
    assert restore(e, ask)()["local_outcome"] == "placed" and local(path) == V0        # and asking again does it
    assert on_drive(e, saved[0]) == []


@pytest.mark.parametrize("moment", MOMENTS)
def test_b91_the_daemon_alone_uploads_the_save_afterwards(moment, monkeypatch):
    """Nobody types `sync`. The local file was in sync when the restore began, and the save keeps size and date."""
    e, cid, path, rel, ask = history_world("dir")
    e.svc.handle("sync", {"container": cid})
    done = save_at(e, path, moment, lambda: SAVES["same size and time"](path), monkeypatch)
    out = outcome(restore(e, ask))
    saved = local(path)
    assert done and isinstance(out, Refused) and out.code == "file_changed", out
    assert saved[:1] == b"X"
    ticks(e)
    assert local(path) == saved and e.fd.peek(key(e, cid, rel)) == saved
    assert on_drive(e, V0, V1, A) == []
    verified(e, cid)


def test_b91_a_save_no_scan_can_see_is_uploaded_too(monkeypatch):
    """The older version, the current one and the save have one size, and the save keeps the date: only the mark that the
    restore leaves says that Drive does not have it."""
    e, c = new({"save.dat": b"a" * 500, "other.bin": 900})
    path = os.path.join(c["path"], "save.dat")
    put(e, path, b"b" * 500)
    e.svc.handle("sync", {"container": c["id"]})
    v = e.svc.handle("history-list", {"container": c["id"], "path": "save.dat"})["versions"][0]["version"]
    save_at(e, path, "during the download", lambda: SAVES["same size and time"](path), monkeypatch)
    out = outcome(lambda: e.svc.handle("history-restore", {"container": c["id"], "path": "save.dat", "version": v, "replace_local": True}))
    saved = local(path)
    assert isinstance(out, Refused) and out.code == "file_changed" and saved == b"X" + b"b" * 499
    ticks(e)
    assert local(path) == saved and e.fd.peek(key(e, c["id"], "save.dat")) == saved
    verified(e, c["id"])


def test_b91_drive_fails_right_after_the_save_was_kept(monkeypatch):
    """The user still reads that the file was kept, and the daemon finishes the rest."""
    from hotswap.errors import RemoteError
    e, cid, path, rel, ask = history_world("dir")
    save_at(e, path, "during the download", lambda: SAVES["written"](path), monkeypatch)

    def fails(*a, **kw):
        raise RemoteError("Drive is away")
    with monkeypatch.context() as m:
        m.setattr(e.svc.sync, "write_manifest", fails)
        out = outcome(restore(e, ask))
    assert isinstance(out, Refused) and out.code == "file_changed" and local(path) == B, out
    ticks(e)
    assert e.fd.peek(key(e, cid, rel)) == B and on_drive(e, V0, V1) == []
    verified(e, cid)


def test_b91_the_log_says_what_happened(monkeypatch):
    e, cid, path, _rel, ask = history_world("dir")
    save_at(e, path, "during the download", lambda: SAVES["written"](path), monkeypatch)
    outcome(restore(e, ask))
    last = e.svc.handle("log", {"kind": "history_restore"})["entries"][0]
    assert "was kept" in last["summary"] and last["after"]["kept_local"] is True, last


@pytest.mark.parametrize("kind", ["dir", "file"])
def test_b91_an_untouched_file_is_replaced(kind, monkeypatch):
    """Reading the file is no change, at any moment."""
    e, cid, path, _rel, ask = history_world(kind)
    save_at(e, path, "at the replace step", lambda: local(path), monkeypatch)
    assert restore(e, ask)()["local_outcome"] == "placed" and local(path) == V0 and left_over(e) == []


def test_b91_a_file_inside_a_locked_container_is_still_replaced():
    """PARTIAL: the folder is locked and one file is still there. Only the daemon can look at it, and it must."""
    e, c = new({"a.bin": 3000, "save.dat": V0})
    path = os.path.join(c["path"], "save.dat")
    put(e, path, V1)
    e.svc.handle("sync", {"container": c["id"]})
    v = e.svc.handle("history-list", {"container": c["id"], "path": "save.dat"})["versions"][0]["version"]
    e.clock.advance(days=40)
    e.svc.offload_engine.offload(c["id"], ["a.bin"], who="user", reason="t", rules="t")
    assert e.svc.ctx.row(c["id"])["state"] == "PARTIAL"
    res = e.svc.handle("history-restore", {"container": c["id"], "path": "save.dat", "version": v, "replace_local": True})
    assert res["local_outcome"] == "placed", res
    e.restore("g1")
    assert local(path) == V0


# ---- B92: used while an automatic offload is planned ------------------------------------------------------------------------------
def planned_world():
    e, c = new({"a.bin": 3000, "b.bin": 2000})
    c2 = e.make("Games", "g2", {"z.bin": 900})
    ticks(e, 1)
    e.clock.advance(days=40)
    return e, c, c2


def cleaner(e, need=50_000_000):
    def run():
        j = e.svc._submit("cleaner", None, "auto", {"need": need, "reason": "test"})
        e.svc.run_jobs()
        return j
    return run


def quota(e):
    def run():
        e.svc.ctx.cfg = e.svc.cfg.with_changes(quotas={"Games": 0.000001})
        j = e.svc._submit("quota", None, "auto")
        e.svc.run_jobs()
        return j
    return run


def is_open(e, cid):
    r = e.svc.ctx.row(cid)
    return r["state"], r["locked"], set(e.files(cid).values())


OPEN = ("LOCAL", 0, {"SYNCED"})


@pytest.mark.parametrize("cmd", ["touch", "launch"])
def test_b92_a_planned_offload_is_dropped(cmd):
    e, c, c2 = planned_world()
    probe.stop_before(e.svc, "_execute_plan", "test.planned")
    j, res, ran_beside = probe.overlap(cleaner(e), "test.planned", lambda: e.svc.handle(cmd, {"container": c["id"]}), PATIENCE)
    assert ran_beside and res["container"] == "g1", res
    assert is_open(e, c["id"]) == OPEN, j.result
    assert e.svc.ctx.row(c2["id"])["state"] == "OFFLOADED", "the other one was planned too, and nobody used it"
    assert any("used since" in str(a.get("skipped")) for a in j.result["actions"]), j.result
    verified(e, c["id"])


@pytest.mark.parametrize("cmd", ["touch", "launch"])
@pytest.mark.parametrize("point", ["evict.plan_committed", "evict.after_lock", "evict.after_evicting_marks", "evict.after_verify_all"])
def test_b92_an_offload_that_began_but_deleted_nothing_is_dropped(point, cmd):
    e = Env(name="b92")
    e.start()
    e.add_collection("Games")
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 2000})
    ticks(e, 1)
    e.clock.advance(days=40)
    j, _res, ran_beside = probe.overlap(cleaner(e), point, lambda: e.svc.handle(cmd, {"container": c["id"]}), PATIENCE)
    assert ran_beside and is_open(e, c["id"]) == OPEN, j.result
    assert sorted(os.listdir(c["path"])) == [".hotswap-id", "a.bin", "b.bin"]
    assert not e.svc.ctx.journal.unfinished()
    verified(e, c["id"])


def test_b92_the_quota_pass_too():
    e, c, _c2 = planned_world()
    probe.stop_before(e.svc, "_execute_plan", "test.planned")
    j, _res, _b = probe.overlap(quota(e), "test.planned", lambda: e.svc.handle("touch", {"container": c["id"]}), PATIENCE)
    assert j.state == "done" and is_open(e, c["id"]) == OPEN, (j.error, j.result)


def test_b92_disposable_folders_of_a_container_in_use_stay():
    e = Env(name="b92d")
    e.start()
    e.add_collection("Projects")
    c = e.make("Projects", "p1", {"src.c": 500, "node_modules/m/i.js": 4000})
    ticks(e, 1)
    e.clock.advance(days=40)
    assert e.svc.ctx.row(c["id"])["disp_bytes"] >= 4000
    probe.stop_before(e.svc, "_execute_plan", "test.planned")
    probe.overlap(cleaner(e), "test.planned", lambda: e.svc.handle("launch", {"container": c["id"]}), PATIENCE)
    assert os.path.exists(os.path.join(c["path"], "node_modules", "m", "i.js"))


@pytest.mark.parametrize("cmd", ["touch", "launch"])
def test_b92_an_interrupted_offload_that_waits_to_go_on(cmd):
    e, c, _c2 = planned_world()
    j = e.svc._submit("offload", c["id"], "auto", {"files": ["a.bin", "b.bin"], "reason": "crash recovery", "internal": True})
    e.svc.handle(cmd, {"container": c["id"]})
    e.svc.run_jobs()
    assert j.state == "cancelled" and is_open(e, c["id"]) == OPEN


def test_b92_an_offload_the_user_asked_for_goes_on():
    e, c, _c2 = planned_world()
    j = e.svc._submit("offload", c["id"], "user", {"manual": True, "force": True})
    e.svc.handle("touch", {"container": c["id"]})
    e.svc.run_jobs()
    assert j.state == "done" and e.svc.ctx.row(c["id"])["state"] == "OFFLOADED"


def test_b92_used_before_the_plan_changes_nothing():
    """An old touch is not a new one: the container is idle again and goes."""
    e, c, c2 = planned_world()
    e.svc.handle("touch", {"container": c["id"]})
    e.clock.advance(days=40)
    j = cleaner(e)()
    assert {e.svc.ctx.row(x["id"])["state"] for x in (c, c2)} == {"OFFLOADED"}, j.result


def test_b92_hotswap_run_waits_until_the_container_is_open_again():
    """`hotswap run` finds the container local, and the cleaner locks it before the program starts."""
    e, c, _c2 = planned_world()
    started, t = [], []

    class Direct:
        def request(self, cmd, args=None):
            if cmd == "launch" and not t:                    # the cleaner got in between the look and the start
                held.__enter__()
                t.append(threading.Timer(0.3, held.release))
                t[0].start()
            try:
                return {"ok": True, "result": e.svc.handle(cmd, args or {})}
            except Refused as x:
                return {"ok": False, "error": x.to_dict()}
    held = Held(cleaner(e), "evict.after_lock")
    stop = threading.Event()
    rc = []
    loop = threading.Thread(target=e.svc.serve_jobs, args=(stop, 3600), daemon=True)

    def go():
        rc.append(run_wrapper(Direct(), "g1", ["game"], poll=0.1, out=open(os.devnull, "w"),
                              exec_fn=lambda f, a: started.append((os.access(c["path"], os.X_OK), sorted(os.listdir(c["path"]))))))
    try:
        loop.start()
        w = threading.Thread(target=go, daemon=True)
        w.start()
        w.join(STUCK_S)
    finally:
        stop.set()
        loop.join(STUCK_S)
        held.__exit__()
    assert rc == [0] and started == [(True, [".hotswap-id", "a.bin", "b.bin"])], (rc, started)


# ---- B93: marked as read without being shown ---------------------------------------------------------------------------------------
def unread(e):
    return [n["message"] for n in e.svc.handle("notices", {})["notices"]]


def arrives(e, what):
    """`what()` between the list and the mark of the next `notices --ack`."""
    real, done = e.svc.db.q, []

    def q(sql, args=()):
        out = real(sql, args)
        if "FROM notices WHERE delivered=0" in sql and not done:
            done.append(1)
            what()
        return out
    e.svc.db.q = q
    return done


def test_b93_a_notice_that_arrives_in_between_stays_unread():
    e, _c = new()
    e.svc.handle("notices", {"ack": True})
    e.svc.ctx.notice("first", "info", "an old notice")
    done = arrives(e, lambda: e.svc.ctx.notice("area_changed", "urgent", "an urgent one"))
    assert [n["message"] for n in e.svc.handle("notices", {"ack": True})["notices"]] == ["an old notice"] and done
    assert unread(e) == ["an urgent one"]
    e.svc.handle("notices", {"ack": True})
    assert unread(e) == []


def test_b93_a_notice_that_says_something_new_in_between_stays_unread():
    """The same kind for the same container is refreshed in place: the id stays, the text is new."""
    e, _c = new()
    e.svc.handle("notices", {"ack": True})
    e.svc.ctx.notice("drive_missing", "urgent", "one file is missing")
    arrives(e, lambda: e.svc.ctx.notice("drive_missing", "urgent", "two files are missing"))
    assert [n["message"] for n in e.svc.handle("notices", {"ack": True})["notices"]] == ["one file is missing"]
    assert unread(e) == ["two files are missing"]


def test_b93_the_command_line_has_ack():
    from hotswap import cli
    a = cli._parser().parse_args(["notices", "--ack"])
    assert cli._args_for(a) == {"ack": True}
    assert not cli._args_for(cli._parser().parse_args(["notices"])).get("ack")


# ---- B94: the one who asked went away ----------------------------------------------------------------------------------------------
@pytest.fixture
def served():
    made = []

    def serve(e):
        srv = ApiServer(e.svc, e.paths.socket)
        srv.start()
        made.append(srv)
        return e.paths.socket
    yield serve
    for srv in made:
        srv.stop()


def ask_and_leave(sock, cmd, args, while_waiting=0.4):
    cl = Client(sock, timeout=5)
    cl.f.write((json.dumps({"id": 1, "cmd": cmd, "args": args}) + "\n").encode())
    time.sleep(while_waiting)
    return cl


def everything(e):
    return ([tuple(r) for t in ("containers", "files", "oplog", "collections") for r in e.svc.db.q(f"SELECT * FROM {t} ORDER BY 1")],
            e.fd.all_objects(), e.snapshot_tree(e.area))


def waiting(e):
    """Threads of the API that wait for their turn (or are at work)."""
    return [t for t in threading.enumerate() if t.name == "api-conn"]


def scene_for(cmd):
    """(e, container, arguments): a command that would change something."""
    if cmd == "history-restore":
        e, cid, _path, _rel, ask = history_world("dir")
        return e, ask
    e, c = new()
    args = {"container": c["id"]}
    if cmd == "unkeep":
        e.svc.handle("keep", args)
    elif cmd in ("scan", "sync"):
        put(e, os.path.join(c["path"], "fresh.bin"), b"fresh")
        args = {} if cmd == "scan" else args
    elif cmd == "undo":
        e.svc.handle("keep", args)
        args = {"id": e.svc.db.one("SELECT id FROM oplog WHERE kind='pin' ORDER BY id DESC")["id"]}
    elif cmd == "register":
        q = os.path.join(e.area, "Games", "g9")
        os.makedirs(q)
        args = {"path": q}
    elif cmd == "resolve":
        e.svc.db.update("containers", "id", c["id"], attention="mass_delete")
        args["action"] = "clear"
    elif cmd == "hook":
        hk = e.svc.ctx.hooks
        os.makedirs(hk.dir_for(c["id"]), exist_ok=True)
        with open(hk.script_path(c["id"], "onboard"), "w") as fh:
            fh.write("#!/bin/sh\n")
        args["op"] = "upload"
    elif cmd == "rebuild":
        args = {}
    return e, args


WAITERS = ["sync", "scan", "rebuild", "hook", "keep", "unkeep", "undo", "unregister", "resolve", "register", "history-restore"]


@pytest.mark.parametrize("cmd", WAITERS)
def test_b94_a_command_whose_client_went_away_does_nothing(cmd, served):
    e, args = scene_for(cmd)
    ran = []
    inner = {"sync": (e.svc.sync, "sync_container"), "scan": (e.svc, "scan_all"), "rebuild": (e.svc.rebuilder, "rebuild")}.get(cmd)
    if inner:                                                # what these three do may leave no trace
        real = getattr(*inner)
        setattr(inner[0], inner[1], lambda *a, **kw: (ran.append(1), real(*a, **kw))[1])
    sock = served(e)
    with e.svc._work:                                        # this thread is the worker, busy with an upload
        before = everything(e)
        ask_and_leave(sock, cmd, args).close()
    end = time.time() + 5
    while waiting(e) and time.time() < end:
        time.sleep(0.05)
    assert not waiting(e), "its thread still waits"
    assert everything(e) == before and not ran, f"{cmd} ran although nobody waits for it"


def test_b94_the_request_is_withdrawn_while_the_daemon_is_still_busy(served):
    e, args = scene_for("keep")
    sock = served(e)
    with e.svc._work:
        ask_and_leave(sock, "keep", args).close()
        end = time.time() + 3
        while waiting(e) and time.time() < end:
            time.sleep(0.05)
        assert not waiting(e), "it goes on waiting for nobody"


def test_b94_who_left_in_the_last_moment_counts_too(served, monkeypatch):
    """Between two looks at the connection: it must be asked once more when the turn comes."""
    if hasattr(service, "CLIENT_LOOK_S"):
        monkeypatch.setattr(service, "CLIENT_LOOK_S", 30)
    e, args = scene_for("unregister")
    sock = served(e)
    with e.svc._work:
        ask_and_leave(sock, "unregister", args).close()
    time.sleep(0.5)
    assert e.svc.ctx.row(args["container"])["managed"] == 1


@pytest.mark.parametrize("how", ["stays", "only finished sending"])
def test_b94_who_still_listens_gets_the_answer(how, served):
    import socket
    e, args = scene_for("keep")
    sock = served(e)
    with e.svc._work:
        cl = ask_and_leave(sock, "keep", args, while_waiting=0.1)
        if how != "stays":                                   # as `nc -N` does
            cl.s.shutdown(socket.SHUT_WR)
        time.sleep(1.2)
    r = json.loads(cl.f.readline())
    cl.close()
    assert r["ok"] and r["result"]["pinned"] is True and e.svc.ctx.row(args["container"])["pinned"] == 1


def test_b94_a_command_that_had_started_runs_to_its_end_and_the_log_shows_it(served):
    e, args = scene_for("unregister")
    sock, cls = served(e), []
    probe.stop_before(e.svc.catalog, "unregister", "test.at_work")
    from hotswap import faults
    at, go = threading.Event(), threading.Event()
    faults.set_hook(lambda name: (at.set(), go.wait(STUCK_S)) if name == "test.at_work" else None)
    try:
        cls.append(ask_and_leave(sock, "unregister", args, while_waiting=0))
        assert at.wait(5)
        cls[0].close()
        time.sleep(0.2)
        go.set()
        end = time.time() + 5
        while waiting(e) and time.time() < end:
            time.sleep(0.05)
    finally:
        go.set()
        faults.set_hook(None)
    assert e.svc.ctx.row(args["container"])["managed"] == 0
    last = e.svc.handle("log", {"kind": "unheard"})["entries"]
    assert len(last) == 1 and "unregister" in last[0]["summary"] and "done" in last[0]["summary"], last


def test_b94_a_sync_of_all_that_had_started_does_all(served):
    e, c = new()
    c2 = e.make("Games", "g2", {"z.bin": 900})
    for x in (c, c2):
        put(e, os.path.join(x["path"], "fresh.bin"), b"fresh " * 9)
    sock = served(e)
    real, seen = e.svc.sync.sync_container, []

    def sync_container(cid, **kw):
        seen.append(cid)
        if len(seen) == 1:
            cl.close()
            time.sleep(0.2)
        return real(cid, **kw)
    e.svc.sync.sync_container = sync_container
    with e.svc._work:
        cl = ask_and_leave(sock, "sync", {})
    end = time.time() + 10
    while waiting(e) and time.time() < end:
        time.sleep(0.05)
    assert sorted(seen) == sorted([c["id"], c2["id"]])
    assert all(set(e.files(x["id"]).values()) == {"SYNCED"} for x in (c, c2))


def test_b94_the_hour_of_waiting_is_still_an_hour(served, monkeypatch):
    """Looking at the connection must not start the wait again."""
    monkeypatch.setattr(service, "SYNC_WAIT_S", 1.3)
    e, args = scene_for("keep")
    with e.svc._work:
        began = time.time()
        t, out = beside(lambda: e.svc.handle("keep", args))
        t.join(STUCK_S)
        took = time.time() - began
    assert isinstance(out[0], Refused) and out[0].code == "busy" and 1.2 < took < 3, (out, took)


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGHUP, signal.SIGKILL])
def test_b94_the_real_command_line_stopped_while_it_waits(sig, served):
    """Ctrl-C, a closed terminal, a kill."""
    e, args = scene_for("unregister")
    sock = served(e)
    with e.svc._work:
        p = subprocess.Popen([sys.executable, "-m", "hotswap.cli", "--socket", sock, "unregister", "g1"], cwd=ROOT,
                             env=dict(os.environ, PYTHONPATH=ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             # a suite started with `&` ignores Ctrl-C and passes that on; a terminal does not
                             preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
        end = time.time() + 10
        while not waiting(e) and time.time() < end:
            time.sleep(0.05)
        assert waiting(e), "the command never reached the daemon"
        time.sleep(0.3)
        p.send_signal(sig)
        _out, err = p.communicate(timeout=10)
    time.sleep(1.0)
    assert e.svc.ctx.row(args["container"])["managed"] == 1, "unregistered all the same"
    if sig == signal.SIGINT:
        assert p.returncode == 130 and "nothing is done" in err and "Traceback" not in err, err


def test_b94_nobody_waits_for_ever_with_the_real_worker(served):
    """The worker runs jobs, clients come and go: everyone who stays gets an answer, nobody who left has an effect."""
    e, c = new()
    ids = [e.make("Games", f"q{i}", {"s.bin": 100})["id"] for i in range(6)]
    put(e, os.path.join(c["path"], "fresh.bin"), b"work for the daemon")
    e.svc.handle("scan", {})
    sock, stop = served(e), threading.Event()
    with Held(worker_sync(e, c["id"]), "manifest.after_rename") as h:
        stay = [beside(lambda i=i: Client(sock, timeout=STUCK_S).call("keep", {"container": i})) for i in ids[:3]]
        for i in ids[3:]:
            ask_and_leave(sock, "keep", {"container": i}, while_waiting=0.1).close()
        h.release()
    loop = threading.Thread(target=e.svc.serve_jobs, args=(stop, 0.05), daemon=True)
    loop.start()
    for t, _out in stay:
        t.join(STUCK_S)
    stop.set()
    loop.join(STUCK_S)
    assert not loop.is_alive() and all(isinstance(o[0], dict) for _t, o in stay), stay
    assert [e.svc.ctx.row(i)["pinned"] for i in ids] == [1, 1, 1, 0, 0, 0]
