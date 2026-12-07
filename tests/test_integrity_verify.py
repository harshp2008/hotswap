"""Integrity campaign, Stage 1: `hotswap verify` (read-only re-hash against the record, live Drive and the manifest).

Throwaway areas and the fake Drive only.
"""
import os

import pytest

from hotswap import cli
from hotswap.api import ApiServer
from hotswap.lock import is_locked, window
from tests.harness.env import Env
from tests.test_integrity_unverified import b47_state, rot

WRITE_OPS = ("upload", "write", "moveto", "copyto", "trash", "upload_many")


def new_env(name="vf"):
    e = Env(name=name)
    e.start()
    e.add_collection("Games")
    return e


def verify(e, ref=None):
    args = {"all": True} if ref is None else {"container": ref}
    r = e.svc.handle("verify", {**args, "wait": 60})
    assert r["state"] == "done", r
    return r["result"]


def statuses(rep):
    return {(f["path"], f["status"], f["where"].split("+")[0]) for c in rep["containers"] for f in c["files"]
            if f["status"] != "OK"}


def area_snapshot(root):
    """Every entry under the area: mode, size, mtime, inode, and the bytes of regular files. Locked folders are opened
    for the snapshot itself and closed again; their recorded mode is the real one (0000)."""
    out = {}
    locked = []
    stack = [root]
    while stack:
        d = stack.pop()
        if d != root and not os.path.islink(d) and is_locked(d):
            locked.append(d)
            os.chmod(d, 0o700)
        for name in sorted(os.listdir(d)):
            full = os.path.join(d, name)
            st = os.lstat(full)
            mode = st.st_mode & ~0o7777 if full in locked or (os.path.isdir(full) and not os.path.islink(full)
                                                               and is_locked(full)) else st.st_mode
            data = open(full, "rb").read() if os.path.isfile(full) and not os.path.islink(full) else None
            out[os.path.relpath(full, root)] = (mode, st.st_size, st.st_mtime_ns, st.st_ino, data)
            if os.path.isdir(full) and not os.path.islink(full):
                stack.append(full)
    for d in locked:
        os.chmod(d, 0)
    return out


def db_dump(e):
    return "\n".join(e.svc.db.conn.iterdump())


def test_a_clean_container_and_an_offloaded_one_verify_ok():
    e = new_env()
    e.make("Games", "g1", {"a.bin": 3000, "d/b.bin": 10, "empty": b"", "ln": ("link", "a.bin")})
    c2 = e.make("Games", "g2", {"x.bin": 5000, "y.bin": 1})
    e.offload(c2["id"])
    rep = verify(e)
    assert rep["ok"] and rep["problems"] == 0, statuses(rep)
    by = {c["container"]: c for c in rep["containers"]}
    assert by["g1"]["counts"] == {"OK": 5}                   # four entries and the .hotswap-id marker
    assert by["g2"]["counts"] == {"OK": 3}


def test_verify_finds_each_kind_of_problem():
    e = new_env()
    c = e.make("Games", "g1", {"rot.bin": 3000, "gone.bin": 100, "web.bin": 200, "webdel.bin": 300, "ok.bin": 5})
    dp = e.svc.ctx.row(c["id"])["drive_path"]
    rot(os.path.join(c["path"], "rot.bin"))                        # local bytes rotted
    os.unlink(os.path.join(c["path"], "gone.bin"))                 # SYNCED, not on disk (not scanned yet)
    e.fd.put_raw(f"{e.area_id}/{dp}/web.bin", b"edited on the web")   # Drive copy changed behind our back
    e.fd.delete_raw(f"{e.area_id}/{dp}/webdel.bin")                # Drive copy deleted on the web
    e.fd.put_raw(f"{e.area_id}/{dp}/stray.bin", b"only on Drive")
    with open(os.path.join(c["path"], "new.bin"), "wb") as fh:
        fh.write(b"not scanned yet")
    rep = verify(e, "g1")
    assert not rep["ok"]
    got = statuses(rep)
    assert ("rot.bin", "MISMATCH", "local") in got
    assert ("gone.bin", "MISSING", "local") in got
    assert ("web.bin", "MISMATCH", "drive") in got
    assert ("webdel.bin", "MISSING", "drive") in got
    assert ("stray.bin", "EXTRA", "drive") in got
    assert ("new.bin", "EXTRA", "local") in got
    assert not any(p == "ok.bin" for p, *_ in got)


def test_an_offloaded_file_whose_drive_copy_changed_is_a_mismatch():
    e = new_env()
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 3000})
    e.offload(c["id"])
    dp = e.svc.ctx.row(c["id"])["drive_path"]
    e.fd.put_raw(f"{e.area_id}/{dp}/a.bin", b"x" * 3000)
    assert ("a.bin", "MISMATCH", "drive") in statuses(verify(e, "g1"))


def test_verify_reports_a_flagged_unverified_file():
    e = new_env()
    c, p, good, rotten = b47_state(e)
    rep = verify(e, c["id"])
    assert not rep["ok"]
    f = [x for x in rep["containers"][0]["files"] if x["path"] == "z.bin"][0]
    assert f["status"] == "MISMATCH" and "UNVERIFIED" in f["detail"]


def test_verify_writes_nothing_and_leaves_a_locked_container_locked():
    e = new_env()
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 3001, "z.bin": 3002})
    e.svc.offload_engine.offload(c["id"], ["a.bin"], who="user", reason="t", rules="t")
    with window(c["path"]):
        rot(os.path.join(c["path"], "z.bin"))
    assert is_locked(c["path"])
    tree0, db0, drive0 = area_snapshot(e.area), db_dump(e), e.fd.all_objects()
    e.fd.events.clear()
    rep = verify(e)
    assert not rep["ok"]
    assert is_locked(c["path"])
    assert db_dump(e) == db0
    assert e.fd.all_objects() == drive0
    assert not [ev for ev in e.fd.events if ev[0] in WRITE_OPS]
    assert area_snapshot(e.area) == tree0


def test_verify_offline_still_checks_the_local_bytes():
    e = new_env()
    c = e.make("Games", "g1", {"a.bin": 3000})
    rot(os.path.join(c["path"], "a.bin"))
    e.fd.offline = True
    got = statuses(verify(e, "g1"))
    assert ("a.bin", "MISMATCH", "local") in got and ("", "UNREADABLE", "drive") in got


@pytest.fixture
def served():
    e = new_env("vc")
    e.make("Games", "g1", {"a.bin": 3000})
    srv = ApiServer(e.svc, e.paths.socket)
    srv.start()
    yield e
    srv.stop()


def test_cli_exit_code_is_nonzero_when_anything_is_wrong(served, capsys):
    e = served
    assert cli.main(["--socket", e.paths.socket, "verify", "g1"]) == 0
    assert "all verified" in capsys.readouterr().out
    rot(os.path.join(e.area, "Games", "g1", "a.bin"))
    assert cli.main(["--socket", e.paths.socket, "verify", "--all"]) == 4
    out = capsys.readouterr().out
    assert "MISMATCH" in out and "a.bin" in out and "PROBLEMS" in out
    assert cli.main(["--socket", e.paths.socket, "--json", "verify", "g1"]) == 4
