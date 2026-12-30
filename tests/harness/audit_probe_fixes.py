"""Run fix-b91-b94, Stage 4: what the four fixes (B91 to B94) could have broken, or left open, beside the daemon.
Run fix-b96-docs added the last four cases (B96: a program that holds the file during `history-restore`).

As in audit_probe_small.py: one side is held at a step, the other runs, and what is there afterwards is printed. It judges
nothing and is not part of the suite (docs/reports/REPORT-fix-b91-b94.md).

usage:  python3 -m tests.harness.audit_probe_fixes [name...]
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tests.harness.audit_probe import problems, short, stop_before  # noqa: E402
from tests.harness.audit_probe_small import both, state, ticks  # noqa: E402

SAVE = b"the save of the game " * 40


def ask(what):
    """Call it and return its result, or the error it raised."""
    try:
        return what()
    except Exception as x:                                   # noqa: BLE001 - what the user would see
        return x


def holds(path):
    """Which of the known contents the file at `path` now has."""
    from tests.test_history_restore_overlap import V0
    data = open(path, "rb").read() if os.path.exists(path) else None
    return "nothing" if data is None else "the save" if data == SAVE else "the old version" if data == V0 else "something else"


def on_drive(e, data):
    """Is this content anywhere on the fake Drive?"""
    from hotswap.util import md5_bytes
    return md5_bytes(data) in set(e.fd.all_objects().values())


def save(path):
    """Write the pretend user's save."""
    with open(path, "wb") as fh:
        fh.write(SAVE)


# ---- B91 ---------------------------------------------------------------------------------------------------------------------
def case_save_between_look_and_rename(E):
    """The save lands after the last look at the file and before the rename (a few microseconds in reality)."""
    from hotswap import safepath
    from tests.test_history_restore_overlap import history_world, restore
    e, cid, path, _rel, args = history_world("dir")
    real = os.replace

    class Os:
        def __getattr__(self, n):
            return getattr(os, n)

        def replace(self, *a, **kw):
            save(path)
            return real(*a, **kw)
    safepath.os = Os()
    try:
        out = ask(restore(e, args))
    finally:
        safepath.os = os
    return True, f"restore {short(out)[:80]} | the disk holds {holds(path)}, the save is on Drive: {on_drive(e, SAVE)}"


def case_program_keeps_the_file_open(E):
    """A program opened the file before the restore, keeps it open, and writes only after the replacement."""
    from tests.test_history_restore_overlap import history_world, restore
    e, cid, path, _rel, args = history_world("dir")
    fh = open(path, "r+b")
    e.handles.open(path)                                     # what the daemon would see in /proc
    out = ask(restore(e, args))
    fh.write(SAVE)
    fh.truncate()
    fh.close()
    ticks(e)
    return True, f"restore {short(out)[:80]} | after the program wrote and closed: the disk holds {holds(path)}, the save is on Drive: {on_drive(e, SAVE)}"


# ---- B96 (run fix-b96-docs): the fix, forced from the sides it could still leak through ----------------------------------------
def case_program_opens_it_during_the_download(E):
    """A program opens the file only while the older version is being fetched, and writes after the restore has answered."""
    from tests.test_history_restore_overlap import history_world, restore
    e, cid, path, _rel, args = history_world("dir")
    real = e.svc.ctx.store.download
    fh = []

    def download(*a, **kw):
        out = real(*a, **kw)
        if not fh:
            fh.append(open(path, "r+b"))
            e.handles.open(path)
        return out
    e.svc.ctx.store.download = download
    out = ask(restore(e, args))
    e.svc.ctx.store.download = real
    fh[0].seek(0)
    fh[0].write(SAVE)
    fh[0].truncate()
    fh[0].close()
    e.handles.clear()
    ticks(e)
    return True, f"restore {short(out)[:110]} | after the program wrote and closed: the disk holds {holds(path)}, the save is on Drive: {on_drive(e, SAVE)}"


def case_real_program_and_the_real_proc_scan(E):
    """A real child process keeps the file open; the daemon looks in the real /proc."""
    import subprocess
    from tests.test_history_restore_overlap import history_world, restore
    e, cid, path, _rel, args = history_world("dir")
    e.svc.ctx.handles_fn = e.svc.ctx.proc_handles
    ready = path + ".ready"
    code = (f"import sys\nfh=open({path!r},'r+b')\nopen({ready!r},'w').close()\nsys.stdin.readline()\n"
            f"fh.seek(0); fh.write({SAVE!r}); fh.truncate(); fh.close()\n")
    p = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE)
    for _ in range(200):
        if os.path.exists(ready):
            break
        time.sleep(0.02)
    os.unlink(ready)
    out = ask(restore(e, args))
    p.communicate(b"go\n", timeout=10)
    ticks(e)
    return True, f"restore {short(out)[:110]} | after the program wrote and closed: the disk holds {holds(path)}, the save is on Drive: {on_drive(e, SAVE)}"


def case_program_only_in_the_folder(E):
    """A shell sits in the container folder and a launcher holds another file: the restore goes ahead."""
    from tests.test_history_restore_overlap import history_world, restore
    e, cid, path, _rel, args = history_world("dir")
    e.handles.open(os.path.dirname(path), kind="cwd")
    e.handles.open(os.path.join(os.path.dirname(path), "other.bin"))
    out = ask(restore(e, args))
    return True, f"restore {short(out)[:110]} | the disk holds {holds(path)}"


def case_locked_container_with_the_file_open(E):
    """The container is PARTIAL (locked, the file still local) and a program still holds the file from before the lock."""
    from tests.test_history_restore_overlap import history_world, restore
    e, cid, path, rel, args = history_world("dir")
    e.svc.handle("sync", {"container": cid})
    e.clock.advance(minutes=31)
    e.svc.offload_engine.offload(cid, ["other.bin"], who="probe", reason="probe: one file", rules="probe")
    e.handles.open(path)
    st = e.svc.ctx.row(cid)
    out = ask(restore(e, args))
    e.handles.clear()
    again = ask(restore(e, args))
    return True, f"container {st['state']} locked={st['locked']} | restore while held: {short(out)[:110]} | after the program closed: {short(again)[:90]}"


def case_killed_before_the_save_is_marked(E):
    """The daemon dies after it kept the save and before it writes that down."""
    from hotswap.service import Service
    from tests.test_fix_b91_b94 import save_at
    from tests.test_history_restore_overlap import history_world
    import pytest

    class Killed(BaseException):
        pass
    out = []
    for how in ("written", "same size and time"):
        e, cid, path, rel, args = history_world("dir")
        e.svc.handle("sync", {"container": cid})
        mp = pytest.MonkeyPatch()
        from tests.test_lock_writers import SAVES
        save_at(e, path, "during the download", lambda p=path, h=how: SAVES[h](p), mp)

        def die(*a, **kw):
            raise Killed
        mp.setattr(Service, "_kept_the_save", die)
        try:
            e.svc.handle("history-restore", args)
        except Killed:
            pass
        mp.undo()
        kept = open(path, "rb").read()
        e.restart()
        e.start()
        ticks(e, 3)
        out.append(f"{how}: kept on the disk {open(path, 'rb').read() == kept}, on Drive {on_drive(e, kept)}, files {set(e.files(cid).values())}, "
                   f"{problems(e, cid)}")
    return True, " || ".join(out)


def case_drive_fails_while_the_save_is_kept(E):
    """The save was kept, and Drive fails when the list of files is written. What does the user read, what is there later?"""
    from hotswap.errors import RemoteError
    from tests.test_fix_b91_b94 import save_at
    from tests.test_history_restore_overlap import history_world, restore
    import pytest
    e, cid, path, _rel, args = history_world("dir")
    mp = pytest.MonkeyPatch()
    save_at(e, path, "during the download", lambda: save(path), mp)
    real = e.svc.sync.write_manifest

    def fails(*a, **kw):
        raise RemoteError("Drive is away")
    e.svc.sync.write_manifest = fails
    out = ask(restore(e, args))
    e.svc.sync.write_manifest = real
    mp.undo()
    disk = holds(path)
    ticks(e, 3)
    log = e.svc.handle("log", {"kind": "history_restore"})["entries"][0]["summary"]
    return True, f"the user reads {short(out)[:120]} | the disk holds {disk} | after the ticks on Drive: {on_drive(e, SAVE)}, {problems(e, cid)} | log: {log[:110]}"


# ---- B92 ---------------------------------------------------------------------------------------------------------------------
def case_touch_after_the_first_delete(E):
    """The touch comes when the offload has already removed one batch."""
    e, c = E()
    e.svc.offload_engine.batch_files = 1
    ticks(e, 1)
    e.clock.advance(days=40)
    j = e.svc._submit("cleaner", None, "auto", {"need": 50_000_000, "reason": "probe"})
    _one, two, beside = both(e.svc.run_jobs, "evict.after_batch_done", lambda: e.svc.handle("touch", {"container": c["id"]}))
    now = f"{state(e, c['id'])}, files {sorted(e.files(c['id']).items())}"
    v = problems(e, c["id"])
    ticks(e, 1)
    e.restore("g1")
    return beside, f"touch {short(two)} | cleaner {j.state} {short(j.result)[:150]} | {now} | {v} | after a restore {state(e, c['id'])}, {problems(e, c['id'])}"


def case_room_for_a_restore(E):
    """A restore needs room; the container that would make it is started meanwhile."""
    from tests.harness.env import Env
    e = Env(name="prb", capacity_mb=8)
    e.start()
    e.add_collection("Games")
    mb = 1 << 20
    a = e.make("Games", "big", {"a.bin": 4 * mb - 9000})
    e.offload("big")
    b = e.make("Games", "idle", {"b.bin": 4 * mb + 300_000})
    e.clock.advance(days=40)
    e.svc.tick(force_scan=True)
    stop_before(e.svc, "_execute_plan", "probe.planned")
    one, _two, beside = both(lambda: ask(lambda: e.restore("big")), "probe.planned", lambda: e.svc.handle("launch", {"container": b["id"]}))
    return beside, f"restore {short(one)} | idle: {state(e, b['id'])} | big: {state(e, a['id'])}, {problems(e, b['id'])}"


# ---- B94 ---------------------------------------------------------------------------------------------------------------------
def case_client_gone_while_at_work(E):
    """The client of a history-restore goes away after it started: during the copy on Drive."""
    from hotswap.api import ApiServer, Client
    from hotswap import faults
    from tests.test_history_restore_overlap import V0, history_world
    e, cid, path, _rel, args = history_world("dir")
    srv = ApiServer(e.svc, e.paths.socket)
    srv.start()
    at, go = threading.Event(), threading.Event()
    faults.set_hook(lambda n: (at.set(), go.wait(20)) if n == "history_restore.after_move" else None)
    cl = Client(e.paths.socket, timeout=5)
    cl.f.write((json.dumps({"id": 1, "cmd": "history-restore", "args": args}) + "\n").encode())
    at.wait(5)
    cl.close()
    go.set()
    time.sleep(1.0)
    faults.set_hook(None)
    log = [x["summary"][:130] for x in e.svc.handle("log", {})["entries"][:2]]
    srv.stop()
    return True, f"the disk holds {'the old version' if open(path, 'rb').read() == V0 else 'something else'}, {problems(e, cid)} | log {log}"


def case_client_of_a_job_gone(E):
    """The client of `offload`, `restore`, `make-room` goes away while the job is still in the queue (they queue a job, they do not wait
    for a turn)."""
    from hotswap.api import ApiServer, Client
    out = []
    for cmd, args in (("offload", {"container": "g1", "force": True, "wait": 60}), ("restore", {"container": "g1", "wait": 60}),
                      ("make-room", {"gb": 1, "wait": 60})):
        e, c = E()
        ticks(e, 1)
        e.clock.advance(days=40)
        if cmd == "restore":
            e.offload("g1")
        e.svc._worker_alive = True                           # somebody else drives the queue, as the daemon's worker does
        srv = ApiServer(e.svc, e.paths.socket)
        srv.start()
        cl = Client(e.paths.socket, timeout=5)
        cl.f.write((json.dumps({"id": 1, "cmd": cmd, "args": args}) + "\n").encode())
        time.sleep(0.4)
        cl.close()
        time.sleep(0.8)
        was = state(e, c["id"])
        e.svc.run_jobs()
        out.append(f"{cmd}: before {was}, the client is gone, then {state(e, c['id'])}")
        srv.stop()
    return True, " || ".join(out)


def case_client_gone_between_two_turns(E):
    """`resolve --action restore` has its turn, then waits for its own job; the client goes away in that wait."""
    from hotswap.api import ApiServer, Client
    e, c = E()
    e.offload("g1")
    e.svc.db.update("containers", "id", c["id"], attention="lost_files")
    e.svc._worker_alive = True
    srv = ApiServer(e.svc, e.paths.socket)
    srv.start()
    cl = Client(e.paths.socket, timeout=5)
    cl.f.write((json.dumps({"id": 1, "cmd": "resolve", "args": {"container": "g1", "action": "restore", "wait": 3}}) + "\n").encode())
    time.sleep(0.4)
    cl.close()
    e.svc.run_jobs()
    time.sleep(3.5)
    e.svc._worker_alive = False
    log = [x["summary"][:140] for x in e.svc.handle("log", {"kind": "unheard"})["entries"]]
    srv.stop()
    return True, f"{state(e, c['id'])}, {problems(e, c['id'])} | log {log}"


def case_many_waiting_clients_leave(E):
    """40 commands wait, all clients go away at once, the daemon is still busy: does a thread or a lock stay behind?"""
    from hotswap.api import ApiServer, Client
    e, c = E()
    srv = ApiServer(e.svc, e.paths.socket)
    srv.start()
    with e.svc._work:
        cls = []
        for _ in range(40):
            cls.append(Client(e.paths.socket, timeout=5))
            time.sleep(0.02)                                 # the socket keeps 16 callers that are not answered yet
        for i, cl in enumerate(cls):
            cl.f.write((json.dumps({"id": 1, "cmd": "keep" if i % 2 else "scan", "args": {"container": "g1"}}) + "\n").encode())
        time.sleep(0.5)
        n = sum(t.name == "api-conn" for t in threading.enumerate())
        for cl in cls:
            cl.close()
        time.sleep(1.5)
        left = sum(t.name == "api-conn" for t in threading.enumerate())
    t0 = time.time()
    e.svc.handle("scan", {})
    srv.stop()
    return True, f"waiting {n}, after they left {left}, the next command took {time.time() - t0:.2f} s, {state(e, c['id'])}"


CASES = [case_save_between_look_and_rename, case_program_keeps_the_file_open, case_killed_before_the_save_is_marked,
         case_drive_fails_while_the_save_is_kept, case_touch_after_the_first_delete, case_room_for_a_restore,
         case_client_gone_while_at_work, case_client_of_a_job_gone, case_client_gone_between_two_turns,
         case_many_waiting_clients_leave,
         case_program_opens_it_during_the_download, case_real_program_and_the_real_proc_scan, case_program_only_in_the_folder,
         case_locked_container_with_the_file_open]


def main() -> int:
    """Run the named probes (all by default) and print what each saw."""
    from tests.harness import audit_probe
    only = sys.argv[1:]
    audit_probe.CASES = [c for c in CASES if not only or c.__name__[5:] in only]
    return audit_probe.main()


if __name__ == "__main__":
    sys.exit(main())
