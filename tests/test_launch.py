"""Phase 5: the lock against a pretend game (a real process), and `hotswap run` (the launch wrapper).

Real processes and the real /proc scan are used for the game; the area, the Drive and the daemon are the usual throwaway
ones. Nothing here can reach /mnt/hotswap.
"""
import os
import subprocess
import sys
import threading
import time

import pytest

from hotswap.api import ApiServer, Client
from hotswap.errors import HotswapError
from hotswap.launch import (EXIT_ATTENTION, EXIT_FULL, EXIT_NOT_FOUND, EXIT_NO_COMMAND, EXIT_OFFLINE, EXIT_OTHER,
                            EXIT_TIMEOUT, run_wrapper)
from hotswap.lock import open_handles, window
from tests.harness.env import MB, Env
from tests.test_daemon_process import ROOT, daemon  # noqa: F401  (the real-daemon fixture)

GAME = """import os, sys, time
root = sys.argv[1]
f = open(os.path.join(root, "data.bin"), "rb")
data = f.read()
print("started", len(data), flush=True)
if len(sys.argv) > 2 and sys.argv[2] == "hold":
    time.sleep(60)            # the game keeps its file open, like a real one
"""


@pytest.fixture
def world():
    e = Env(name="launch", capacity_mb=64)
    e.start()
    e.add_collection("Games")
    e.svc.ctx.handles_fn = open_handles                  # the REAL /proc scan, not the fake handles
    game = os.path.join(e.root, "game.py")
    open(game, "w").write(GAME)
    e.game = game
    return e


def mk(e, name="g1", size=1 * MB):
    c = e.make("Games", name, {"data.bin": size, "sub/extra.bin": 4096})
    return c


def start_game(e, path, *extra):
    p = subprocess.Popen([sys.executable, e.game, path, *extra], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    return p


def wait_for(pred, secs=5.0):
    end = time.time() + secs
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.05)
    return False


def code(fn, *a, **k):
    try:
        fn(*a, **k)
    except HotswapError as x:
        return x.code
    return None


@pytest.fixture
def served(world):
    srv = ApiServer(world.svc, world.paths.socket)
    srv.start()
    yield world, srv
    srv.stop()


# ---- the lock against a pretend game ---------------------------------------------------------------------------------
def test_running_game_blocks_offload_and_nothing_is_locked(world):
    c = mk(world)
    p = start_game(world, c["path"], "hold")
    try:
        assert p.stdout.readline().startswith("started")
        assert wait_for(lambda: any(h.pid == p.pid for h in open_handles(c["path"])))
        assert code(world.offload, "g1") == "in_use"
        assert (os.stat(c["path"]).st_mode & 0o777) != 0, "a refused offload must not leave the folder locked"
        assert world.container("g1")["state"] == "LOCAL"
        assert os.path.exists(os.path.join(c["path"], "data.bin"))
    finally:
        p.kill()
        p.wait()


def test_game_with_only_its_cwd_inside_blocks_offload(world):
    c = mk(world)
    p = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(60)"], cwd=c["path"])
    try:
        assert wait_for(lambda: any(h.pid == p.pid and h.kind == "cwd" for h in open_handles(c["path"])))
        assert code(world.offload, "g1") == "in_use"
        assert world.container("g1")["state"] == "LOCAL"
    finally:
        p.kill()
        p.wait()


def test_cleaner_and_make_room_never_take_a_running_game(world):
    c = mk(world, size=8 * MB)
    mk(world, "g2", size=1 * MB)
    p = start_game(world, c["path"], "hold")
    try:
        assert p.stdout.readline().startswith("started")
        world.clock.advance(days=60)
        r = world.svc.handle("make-room", {"gb": 0.0625 - 0.0001, "wait": 60})   # ask for nearly the whole fake partition
        assert world.container("g2")["state"] == "OFFLOADED", "the idle neighbour was the one evicted"
        assert world.container("g1")["state"] == "LOCAL", "the container with a running game is never evicted"
        assert os.path.exists(os.path.join(c["path"], "data.bin"))
    finally:
        p.kill()
        p.wait()


def test_launching_a_locked_container_directly_fails_cleanly_and_reads_nothing(world):
    c = mk(world)
    with window(c["path"]):
        before = sorted(os.listdir(c["path"]))
    world.offload("g1")
    assert (os.stat(c["path"]).st_mode & 0o777) == 0
    r = subprocess.run([sys.executable, world.game, c["path"]], capture_output=True, text=True)
    assert r.returncode != 0 and "PermissionError" in r.stderr and "started" not in r.stdout
    with window(c["path"]):
        after = sorted(os.listdir(c["path"]))
    assert after == [".hotswap-id"] and set(after) <= set(before), "nothing was created inside the locked container"
    assert (os.stat(c["path"]).st_mode & 0o777) == 0, "the failed launch left the lock closed"


def test_lock_is_put_back_after_someone_opens_it_by_hand(world):
    c = mk(world)
    world.offload("g1")
    os.chmod(c["path"], 0o755)                                   # an accident (or a file manager)
    world.svc.handle("scan", {})
    assert (os.stat(c["path"]).st_mode & 0o777) == 0, "the next scan puts the lock back"


def test_rename_of_a_locked_container_is_followed(world):
    c = mk(world)
    world.offload("g1")
    new = os.path.join(world.area, "Games", "renamed")
    os.rename(c["path"], new)
    world.svc.handle("scan", {})
    d = world.container("renamed")
    assert d["state"] == "OFFLOADED" and d["locked"]
    world.restore("renamed")
    assert world.container("renamed")["state"] == "LOCAL"
    assert open(os.path.join(new, "data.bin"), "rb").read(10)


# ---- hotswap run --------------------------------------------------------------------------------------------------------
def runner(world, srv, ref, argv, **kw):
    ran = []

    def fake_exec(f, a):
        ran.append(list(a))
        r = subprocess.run(a, capture_output=True, text=True)
        ran.append((r.returncode, r.stdout, r.stderr))

    notes = []
    with Client(world.paths.socket) as cl:
        rc = run_wrapper(cl, ref, argv, exec_fn=fake_exec, notify=lambda s, b, k: notes.append((s, b)),
                         out=kw.pop("out", open(os.devnull, "w")), **kw)
    return rc, ran, notes


def test_run_restores_an_offloaded_container_then_starts_the_game(served):
    world, srv = served
    c = mk(world)
    world.offload("g1")
    assert world.container("g1")["state"] == "OFFLOADED"
    rc, ran, notes = runner(world, srv, "g1", [sys.executable, world.game, c["path"]], poll=0.2)
    assert rc == 0, ran
    assert world.container("g1")["state"] == "LOCAL" and (os.stat(c["path"]).st_mode & 0o777) != 0
    assert ran[1][0] == 0 and ran[1][1].startswith("started 1048576"), ran
    assert world.svc.db.one("SELECT last_launch FROM containers WHERE name='g1'")["last_launch"] is not None
    assert any("Ready" in s or "ready" in s for s, _b in notes) or notes


def test_run_starts_a_local_container_even_with_no_network(served):
    world, srv = served
    c = mk(world)
    world.fd.offline = True
    rc, ran, _ = runner(world, srv, "g1", [sys.executable, world.game, c["path"]])
    assert rc == 0 and ran[1][1].startswith("started"), (rc, ran)


def test_run_offline_with_missing_files_exits_at_once_and_changes_nothing(served):
    world, srv = served
    c = mk(world)
    world.offload("g1")
    world.fd.offline = True
    t0 = time.time()
    rc, ran, _ = runner(world, srv, "g1", [sys.executable, world.game, c["path"]])
    assert rc == EXIT_OFFLINE and ran == [] and time.time() - t0 < 10
    assert world.container("g1")["state"] == "OFFLOADED" and (os.stat(c["path"]).st_mode & 0o777) == 0


def test_run_says_no_room_with_numbers_and_does_not_start(served):
    world, srv = served
    mk(world, "big", size=2 * MB)
    world.offload("big")
    world.space.extra = 63 * MB                                    # an installer ate the disk
    out = open(os.path.join(world.root, "run.out"), "w+")
    rc, ran, _ = runner(world, srv, "big", ["true"], out=out)
    out.seek(0)
    assert rc == EXIT_FULL and ran == []
    assert "area full" in out.read()


def test_run_unknown_container_and_missing_command(served):
    world, srv = served
    mk(world)
    assert runner(world, srv, "nope", ["true"])[0] == EXIT_NOT_FOUND
    assert runner(world, srv, "g1", [])[0] == EXIT_OTHER
    with Client(world.paths.socket) as cl:
        rc = run_wrapper(cl, "g1", ["/definitely/not/a/command"], out=open(os.devnull, "w"))
    assert rc == EXIT_NO_COMMAND


def test_run_accepts_a_path_inside_the_container(served):
    world, srv = served
    c = mk(world)
    world.offload("g1")
    rc, ran, _ = runner(world, srv, os.path.join(c["path"], "sub", "extra.bin"), [sys.executable, world.game, c["path"]], poll=0.2)
    assert rc == 0 and world.container("g1")["state"] == "LOCAL"


def test_two_launches_queue_and_never_overlap(world):
    a, b = mk(world, "g1", 3 * MB), mk(world, "g2", 3 * MB)
    world.offload("g1")
    world.offload("g2")
    srv = ApiServer(world.svc, world.paths.socket)
    srv.start()
    stop = threading.Event()
    w = threading.Thread(target=world.svc.serve_jobs, args=(stop, 3600), daemon=True)
    w.start()
    results = {}

    def go(name, path):
        with Client(world.paths.socket) as cl:
            results[name] = run_wrapper(cl, name, ["true"], exec_fn=lambda f, a: None, poll=0.2, out=open(os.devnull, "w"))

    try:
        ts = [threading.Thread(target=go, args=(n, p["path"])) for n, p in (("g1", a), ("g2", b))]
        for t in ts:
            t.start()
        for t in ts:
            t.join(60)
        assert results == {"g1": 0, "g2": 0}, results
        js = sorted((j for j in world.svc.jobs if j.kind == "restore"), key=lambda j: j.started)
        assert len(js) == 2 and js[0].finished <= js[1].started + 1e-3, [(j.started, j.finished) for j in js]
    finally:
        stop.set()
        w.join(5)
        srv.stop()


# ---- the wait loop with a scripted daemon -------------------------------------------------------------------------------
class Script:
    """A stand-in client: answers from a dict of lists (the last answer repeats)."""

    def __init__(self, **answers):
        self.answers = answers
        self.calls = []

    def request(self, cmd, args=None):
        self.calls.append((cmd, args))
        a = self.answers[cmd]
        r = a.pop(0) if isinstance(a, list) and len(a) > 1 else (a[0] if isinstance(a, list) else a)
        return r


def ok(result):
    return {"ok": True, "result": result}


def err(code, message="m", data=None):
    return {"ok": False, "error": {"code": code, "message": message, "data": data or {}}}


def detail(state="OFFLOADED", locked=True, local=0, size=5 * 1024 ** 3, attention=None):
    return ok({"container": {"id": "cid", "name": "game", "state": state, "locked": locked, "attention": attention,
                             "files": {"EVICTED": 3} if state != "LOCAL" else {"SYNCED": 3}, "local_bytes": local,
                             "size_bytes": size}})


def test_wait_loop_updates_progress_and_times_out():
    ticks = iter(range(0, 10_000, 30))
    notes = []
    cl = Script(detail=[detail(), detail(local=1024 ** 3), detail(local=2 * 1024 ** 3)], restore=ok({"job": 7}),
                job=ok({"job": {"state": "running"}}))
    rc = run_wrapper(cl, "game", ["true"], wait_minutes=1, poll=5, notify=lambda s, b, k: notes.append(b), out=open(os.devnull, "w"),
                     now=lambda: next(ticks), sleep=lambda s: None, exec_fn=lambda f, a: pytest.fail("must not start"))
    assert rc == EXIT_TIMEOUT
    assert notes and "left" in notes[0]


def test_wait_loop_keeps_waiting_through_waiting_network_then_starts():
    started = []
    cl = Script(detail=[detail(), detail(), detail(state="LOCAL", locked=False, local=5 * 1024 ** 3)], restore=ok({"job": 7}),
                job=[ok({"job": {"state": "waiting_network"}}), ok({"job": {"state": "done", "result": {}}})], launch=ok({}))
    rc = run_wrapper(cl, "game", ["true"], poll=0, out=open(os.devnull, "w"), sleep=lambda s: None,
                     exec_fn=lambda f, a: started.append(a))
    assert rc == 0 and started == [["true"]]
    assert ("launch", {"container": "cid"}) in cl.calls


def test_failed_job_attention_and_refusals():
    q = dict(out=open(os.devnull, "w"), sleep=lambda s: None, exec_fn=lambda f, a: pytest.fail("must not start"))
    cl = Script(detail=detail(), restore=ok({"job": 1}), job=ok({"job": {"state": "failed", "error": {"message": "boom"}}}))
    assert run_wrapper(cl, "g", ["true"], poll=0, **q) == EXIT_OTHER
    assert run_wrapper(Script(detail=detail(attention="drive_changed")), "g", ["true"], **q) == EXIT_ATTENTION
    assert run_wrapper(Script(detail=detail(), restore=err("area_full")), "g", ["true"], **q) == EXIT_FULL
    assert run_wrapper(Script(detail=detail(), restore=err("offline")), "g", ["true"], **q) == EXIT_OFFLINE
    assert run_wrapper(Script(detail=err("not_found")), "g", ["true"], **q) == EXIT_NOT_FOUND


def test_restore_that_finishes_but_leaves_the_container_closed_does_not_start():
    cl = Script(detail=[detail(), detail(state="PARTIAL", locked=True)], restore=ok({"job": 1}),
                job=ok({"job": {"state": "done", "result": {}}}))
    rc = run_wrapper(cl, "g", ["true"], poll=0, out=open(os.devnull, "w"), exec_fn=lambda f, a: pytest.fail("must not start"))
    assert rc == EXIT_OTHER


# ---- the real daemon process and the real CLI ----------------------------------------------------------------------------------
def test_cli_run_with_a_real_daemon_starts_a_local_container(daemon):          # noqa: F811
    s, area = daemon["sock"], daemon["area"]
    col = os.path.join(area, "Games")
    c1 = os.path.join(col, "g1")
    os.makedirs(c1)
    open(os.path.join(c1, "a.bin"), "wb").write(os.urandom(2000))
    subprocess.run([sys.executable, "-m", "hotswap.cli", "--socket", s, "register", "--collection", col], cwd=ROOT,
                   env=daemon["env"], check=True, capture_output=True)
    r = subprocess.run([sys.executable, "-m", "hotswap.cli", "--socket", s, "run", "g1", "--", "echo", "hello game"],
                       cwd=ROOT, env=daemon["env"], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and r.stdout.strip() == "hello game", (r.stdout, r.stderr)
    d = subprocess.run([sys.executable, "-m", "hotswap.cli", "--socket", s, "--json", "detail", "g1"], cwd=ROOT,
                       env=daemon["env"], capture_output=True, text=True)
    assert d.returncode == 0
    r2 = subprocess.run([sys.executable, "-m", "hotswap.cli", "--socket", s, "run", "nope", "--", "true"], cwd=ROOT,
                        env=daemon["env"], capture_output=True, text=True, timeout=60)
    assert r2.returncode == EXIT_NOT_FOUND and "no container matches" in r2.stderr


def test_a_restore_that_ends_while_an_offload_won_the_race_is_asked_again():
    started = []
    cl = Script(detail=[detail(), detail(state="OFFLOADED"), detail(state="LOCAL", locked=False, local=5 * 1024 ** 3)],
                restore=[err("already_queued", data={"job": 3}), ok({"job": 4})],
                job=ok({"job": {"state": "done", "result": {}}}), launch=ok({}))
    rc = run_wrapper(cl, "game", ["true"], poll=0, out=open(os.devnull, "w"), sleep=lambda s: None,
                     exec_fn=lambda f, a: started.append(a))
    assert rc == 0 and started == [["true"]]
    assert [c for c, _ in cl.calls].count("restore") == 2
