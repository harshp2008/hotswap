"""B96, found in Stage 4 of run fix-b91-b94: a program that keeps a file open during `history-restore --replace-local`.

The program opened `save.dat` before the restore and keeps it open. The restore puts the older version at the name (a
rename: a new file). The program's next save goes into the file it still holds, which is no longer in the folder: that
save was lost, without a message.

Owner's choice (option B, D85): `history-restore` refuses while a program has the file open, and names the program, as an
offload does. It looks when the command is typed, again when its turn comes (before anything on Drive moves), and once more
right before the rename. If the program opened the file only while the older version was being fetched, the local file is
kept, as for a save in that time (B91).
"""
import os
import subprocess
import sys
import time

import pytest

from hotswap import safepath
from hotswap.errors import Refused
from hotswap.lock import Handle
from tests.test_fix_b91_b94 import left_over, local, outcome
from tests.test_history_restore_overlap import history_world, key, on_drive, restore
from tests.test_lock_writers import ticks, verified
from tests.test_sync_overlap import A, V0, Held, beside, worker_sync
from tests.harness.overlap import STUCK_S

V1 = b"version 1, the one Drive holds now " * 55
GAME = "Game.exe"
PY = sys.executable


def hold(e, path, *, kind="fd", pid=4242, name=GAME, ino=0, target=None):
    """What the daemon would see in /proc: `name` holds `path` (or `target`, a path of another mount namespace)."""
    h = Handle(pid, kind, target or os.path.realpath(path), name, ino)
    e.handles.items.append(h)
    return h


def snapshot(e):
    return (e.fd.all_objects(), e.svc.db.scalar("SELECT COUNT(*) FROM oplog", (), 0),
            [tuple(r) for r in e.svc.db.q("SELECT * FROM files ORDER BY id")],
            [tuple(r) for r in e.svc.db.q("SELECT id, generation, state, locked FROM containers ORDER BY id")])


def refused_in_use(out, *, kept=False):
    assert isinstance(out, Refused) and out.code == "in_use", out
    assert GAME in str(out) or "python" in str(out), f"the program is not named: {out}"
    if kept:
        assert "was kept" in str(out) and "nothing on this computer was replaced" in str(out), out
    else:
        assert "nothing was restored" in str(out).lower(), out
    assert "close" in str(out).lower(), f"the user is not told what to do: {out}"


# ---- refused when it is typed: nothing moves ------------------------------------------------------------------------------------
@pytest.mark.parametrize("kind", ["dir", "file"])
@pytest.mark.parametrize("how", ["fd", "map", "exe"])
def test_b96_refused_at_once_while_a_program_has_the_file_open(how, kind):
    e, cid, path, rel, ask = history_world(kind)
    hold(e, path, kind=how)
    before = snapshot(e)
    out = outcome(restore(e, ask))
    refused_in_use(out)
    assert "when it was typed" in str(out), out              # before the wait for its turn, not after it
    assert out.data["path"] == rel and out.data["handles"][0]["name"] == GAME, out.data
    assert snapshot(e) == before, "something moved on Drive or in the database"
    assert local(path) == A and left_over(e) == []
    e.handles.clear()                                        # the game is closed: asking again does it
    assert restore(e, ask)()["local_outcome"] == "placed" and local(path) == V0
    assert on_drive(e, V0, V1) == [] and e.fd.peek(key(e, cid, rel)) == V0     # A was never on Drive: confirmed away


def test_b96_a_program_seen_through_another_mount_namespace():
    """Flatpak or a container: /proc shows its own path for the file; the inode says it is ours (D47)."""
    e, cid, path, rel, ask = history_world("dir")
    e.handles.items.append(Handle(4242, "fd", "/run/flatpak/doc/1234/save.dat", GAME, os.lstat(path).st_ino))
    real = e.svc.ctx.handles_fn
    e.svc.ctx.handles_fn = lambda root: list(e.handles.items) if os.path.realpath(root).startswith(
        os.path.realpath(e.svc.ctx.row(cid)["path"])) else real(root)
    before = snapshot(e)
    refused_in_use(outcome(restore(e, ask)))
    assert snapshot(e) == before


def test_b96_refused_in_dry_run_too(monkeypatch):
    """What would be refused is said in dry-run as well, before the dry-run answer."""
    e, cid, path, rel, ask = history_world("dir")
    hold(e, path)
    monkeypatch.setattr(type(e.svc.ctx), "dry_run", property(lambda self: True))
    refused_in_use(outcome(restore(e, ask)))
    e.handles.clear()
    assert restore(e, ask)()["dry_run"] is True


# ---- only that file counts ------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("what", ["another file open", "working folder in the container", "another file mapped"])
def test_b96_a_program_using_the_container_otherwise_does_not_stop_it(what):
    e, cid, path, rel, ask = history_world("dir")
    other = os.path.join(os.path.dirname(path), "other.bin")
    if what == "another file open":
        hold(e, other)
    elif what == "working folder in the container":
        hold(e, os.path.dirname(path), kind="cwd")
    else:
        hold(e, other, kind="map")
    assert restore(e, ask)()["local_outcome"] == "placed" and local(path) == V0


def test_b96_no_local_file_means_nothing_to_protect():
    """The file is not on the disk (deleted by the user): nothing can be lost, a stale handle on the name does not stop it."""
    e, cid, path, rel, ask = history_world("dir")
    e.svc.handle("sync", {"container": cid})
    os.unlink(path)
    e.svc.handle("scan", {})
    hold(e, path)                                            # a program still holds the deleted file
    out = restore(e, {k: v for k, v in ask.items() if k != "replace_local"})()
    assert out["local_outcome"] == "placed" and local(path) == V0


def test_b96_a_locked_container_with_the_file_still_open():
    """PARTIAL: the container is locked (0000), the file is still local, and a program holds it from before the lock."""
    e, cid, path, rel, ask = history_world("dir")
    e.svc.handle("sync", {"container": cid})
    e.clock.advance(minutes=31)
    e.svc.offload_engine.offload(cid, ["other.bin"], who="test", reason="one file", rules="test")
    assert e.svc.ctx.row(cid)["locked"] and e.files(cid)[rel] == "SYNCED"
    hold(e, path)
    before = snapshot(e)
    refused_in_use(outcome(restore(e, ask)))
    assert snapshot(e) == before
    e.handles.clear()
    assert restore(e, ask)()["local_outcome"] == "placed"


# ---- the program opens it while the restore waits for its turn ------------------------------------------------------------------
@pytest.mark.parametrize("kind", ["dir", "file"])
def test_b96_opened_while_it_waits_for_its_turn(kind):
    e, cid, path, rel, ask = history_world(kind)
    with Held(worker_sync(e, cid), "upload.after_transfer") as h:
        t, out = beside(restore(e, ask))
        assert t.is_alive() and out == [], out
        hold(e, path)
        h.release()
        before = snapshot(e)
        t.join(STUCK_S)
    refused_in_use(out[0])
    assert snapshot(e) == before, "something moved on Drive after the turn came"
    assert local(path) == A and left_over(e) == []


# ---- the program opens it while the older version is being fetched -------------------------------------------------------------
MOMENTS = ["before the download", "during the download", "at the replace step"]


def open_at(e, path, moment, monkeypatch):
    done = []

    def once():
        if not done:
            done.append(hold(e, path))
    if moment in ("before the download", "during the download"):
        real = e.svc.ctx.store.download

        def download(*a, **kw):
            if moment == "before the download":
                once()
            out = real(*a, **kw)
            once()
            return out
        monkeypatch.setattr(e.svc.ctx.store, "download", download)
    else:                                                    # after comparing the contents, right before the last look
        real = safepath.md5_at

        def md5_at(*a, **kw):
            out = real(*a, **kw)
            once()
            return out
        monkeypatch.setattr(safepath, "md5_at", md5_at)
    return done


@pytest.mark.parametrize("kind", ["dir", "file"])
@pytest.mark.parametrize("moment", MOMENTS)
def test_b96_opened_while_the_restore_works_keeps_the_file(moment, kind, monkeypatch):
    e, cid, path, rel, ask = history_world(kind)
    done = open_at(e, path, moment, monkeypatch)
    out = outcome(restore(e, ask))
    assert done, "nothing was opened: the test did not do what it says"
    refused_in_use(out, kept=True)
    assert local(path) == A, "the file the program holds was replaced"
    assert e.svc.db.scalar("SELECT COUNT(*) FROM notices WHERE kind='restore_conflict'", (), 0) == 0, \
        "a notice says something else than what happened"
    assert left_over(e) == [], "a temp copy stayed behind"
    assert on_drive(e, V0, V1) == [], "a version that Drive held is gone"
    log = e.svc.handle("log", {})["entries"]
    assert any(x["kind"] == "history_restore" and "kept" in x["summary"] and GAME in x["summary"] for x in log), log[:3]
    e.handles.clear()                                        # the game is closed; an ordinary sync does the rest
    e.svc.handle("sync", {"container": cid})
    assert e.fd.peek(key(e, cid, rel)) == A and local(path) == A
    assert set(e.files(cid).values()) == {"SYNCED"}
    assert on_drive(e, V0, V1, A) == [] and e.fd.violations == [] and not e.fd.duplicates
    verified(e, cid)
    assert restore(e, ask)()["local_outcome"] == "placed" and local(path) == V0       # and asking again does it


def test_b96_the_daemon_alone_uploads_the_kept_file(monkeypatch):
    """Nobody types `sync`: the ticks put the kept file back on Drive once the program has closed it."""
    e, cid, path, rel, ask = history_world("dir")
    e.svc.handle("sync", {"container": cid})
    open_at(e, path, "during the download", monkeypatch)
    refused_in_use(outcome(restore(e, ask)), kept=True)
    e.handles.clear()
    monkeypatch.undo()
    ticks(e)
    assert e.fd.peek(key(e, cid, rel)) == A and local(path) == A
    assert on_drive(e, V0, V1, A) == []
    verified(e, cid)


def test_b96_the_last_look_comes_after_the_contents_are_compared(monkeypatch):
    """The /proc look and the sign look are the last two steps before the rename, in that order."""
    e, cid, path, rel, ask = history_world("dir")
    steps = []
    real_md5, real_sign = safepath.md5_at, safepath._sign_at
    monkeypatch.setattr(safepath, "md5_at", lambda *a, **kw: (steps.append("md5"), real_md5(*a, **kw))[1])
    monkeypatch.setattr(safepath, "_sign_at", lambda *a, **kw: (steps.append("sign"), real_sign(*a, **kw))[1])
    real_fn = e.svc.ctx.handles_fn
    e.svc.ctx.handles_fn = lambda root: (steps.append("proc"), real_fn(root))[1]
    assert restore(e, ask)()["local_outcome"] == "placed"
    last = len(steps) - 1 - steps[::-1].index("sign")
    assert steps[last - 2:last + 1] == ["md5", "proc", "sign"], steps


# ---- a real program -------------------------------------------------------------------------------------------------------------
def spawn_holder(path, ready):
    code = ("import os,sys,time\n"
            f"fh=open({path!r},'r+b')\n"
            f"open({ready!r},'w').close()\n"
            "sys.stdin.readline()\n"
            "fh.seek(0); fh.write(b'the save of the game' * 40); fh.truncate(); fh.close()\n")
    p = subprocess.Popen([PY, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(200):
        if os.path.exists(ready):
            return p
        time.sleep(0.02)
    p.kill()
    raise AssertionError("the holder never started")


@pytest.mark.parametrize("kind", ["dir", "file"])
def test_b96_a_real_program_that_keeps_the_file_open(kind, tmp_path):
    """The case of Stage 4, with a real process and the real /proc scan: its later save is no longer lost."""
    e, cid, path, rel, ask = history_world(kind)
    e.svc.ctx.handles_fn = e.svc.ctx.proc_handles
    p = spawn_holder(path, str(tmp_path / "ready"))
    try:
        out = outcome(restore(e, ask))
        assert isinstance(out, Refused) and out.code == "in_use", out
        assert f"pid {p.pid}" in str(out), out
        p.stdin.write(b"go\n")
        p.stdin.flush()
        assert p.wait(10) == 0
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()
    assert local(path) == b"the save of the game" * 40, "the program's save is not in the folder"
    e.svc.handle("scan", {})
    e.svc.handle("sync", {"container": cid})
    assert on_drive(e, b"the save of the game" * 40, V0, V1) == []
    assert restore(e, ask)()["local_outcome"] == "placed" and local(path) == V0      # closed: now it works
