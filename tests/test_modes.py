"""D8: the three modes, through the real entry points (Service.handle / tick / run_jobs / restart).

observe  - fully read-only: no Drive write of any kind, nothing in the area changes (contents, modes, mtimes,
           inodes), refused commands answer code "observe_mode"; only the database / oplog may change.
dry-run  - additive only: NEW files are uploaded; nothing on Drive is overwritten, moved or removed, no history,
           nothing local is deleted, offload only plans.
live     - needs the go-live record (config refuses mode = "live" without it).
"""
import copy
import os
import stat

import pytest

from hotswap.config import ConfigError, build
from hotswap.errors import Refused
from hotswap.history import DriveStore
from tests.harness.env import Env

DRIVE_WRITES = ("upload", "moveto", "copyto", "trash", "write")


def area_state(root: str) -> dict:
    """Every entry under the area: (type, mode, size, mtime_ns, inode, content-or-link). Locked folders are
    recorded as they are and not entered (the test must not open them)."""
    out = {}
    for dp, dn, fs in os.walk(root):
        for name in dn + fs:
            p = os.path.join(dp, name)
            st = os.lstat(p)
            body = None
            if stat.S_ISLNK(st.st_mode):
                body = ("link", os.readlink(p))
            elif stat.S_ISREG(st.st_mode) and st.st_mode & 0o400:
                with open(p, "rb") as fh:
                    body = fh.read()
            out[os.path.relpath(p, root)] = (stat.S_IFMT(st.st_mode), stat.S_IMODE(st.st_mode), st.st_size,
                                             st.st_mtime_ns, st.st_ino, body)
        dn[:] = [d for d in dn if os.lstat(os.path.join(dp, d)).st_mode & 0o500 == 0o500]
    return out


def drive_writes(e) -> list:
    return [ev for ev in e.fd.events if ev[0] in DRIVE_WRITES]


def with_mode(e, mode: str):
    cfg = copy.deepcopy(e.cfg)
    cfg.mode.mode = mode
    return cfg


def try_handle(e, cmd, args):
    try:
        return e.svc.handle(cmd, args)
    except Refused as r:
        return {"refused": r.code}


@pytest.fixture
def world():
    """Live setup: A synced and local, B offloaded (locked), C synced and then edited locally (changed, new, deleted),
    plus an unregistered folder in the collection. Then the daemon is restarted in the mode under test."""
    e = Env(name="modes")
    e.add_collection("Games")
    a = e.make("Games", "A", {"a1.bin": 3000, "sub/a2.bin": 2000})
    b = e.make("Games", "B", {"b1.bin": 4000, "b2.bin": 1000})
    c = e.make("Games", "C", {"c1.bin": 1000, "c2.bin": 1000, "c3.bin": 1000})
    r = e.offload(b["id"])
    assert e.container(b["id"])["state"] == "OFFLOADED", r
    e.clock.advance(seconds=3600)
    with open(os.path.join(c["path"], "c1.bin"), "wb") as fh:
        fh.write(b"changed after the last sync")
    with open(os.path.join(c["path"], "new.bin"), "wb") as fh:
        fh.write(b"a new file")
    os.unlink(os.path.join(c["path"], "c3.bin"))
    os.makedirs(os.path.join(e.area, "Games", "Unregistered"))
    with open(os.path.join(e.area, "Games", "Unregistered", "u.bin"), "wb") as fh:
        fh.write(b"not registered")
    yield e, a, b, c
    e.svc.close()


def run_everything(e, a, b, c) -> dict:
    """Every automatic and user path that could write, in one go."""
    out = {}
    e.start()
    out["tick"] = e.svc.tick(force_scan=True)
    out["scan"] = try_handle(e, "scan", {})
    out["sync"] = try_handle(e, "sync", {"force": True})
    out["sync_c"] = try_handle(e, "sync", {"container": c["id"], "force": True})
    out["offload_a"] = try_handle(e, "offload", {"container": a["id"], "force": True, "wait": 60})
    out["restore_b"] = try_handle(e, "restore", {"container": b["id"], "wait": 60})
    out["make_room"] = try_handle(e, "make-room", {"gb": 1, "wait": 60})
    e.svc.run_jobs()
    e.clock.advance(seconds=0, days=40)
    out["tick2"] = e.svc.tick(force_scan=True)
    e.svc.run_jobs()
    return out


# ---------------------------------------------------------------------------------------------------- observe
def test_observe_writes_nothing_to_area_or_drive(world):
    e, a, b, c = world
    e.restart(with_mode(e, "observe"))
    before_area = area_state(e.area)
    before_drive = e.fd.all_objects()
    n_writes = len(drive_writes(e))

    out = run_everything(e, a, b, c)
    e.restart(with_mode(e, "observe"))                 # recovery in observe mode
    e.start()
    e.svc.tick(force_scan=True)
    e.svc.run_jobs()

    assert drive_writes(e)[n_writes:] == [], out
    assert e.fd.all_objects() == before_drive
    assert area_state(e.area) == before_area, out
    assert stat.S_IMODE(os.lstat(b["path"]).st_mode) == 0, "the offloaded container must stay locked"
    assert e.fd.violations == []
    assert out["offload_a"]["result"]["dry_run"] is True, out["offload_a"]


@pytest.mark.parametrize("cmd,args", [
    ("register", {"path": "Games/Unregistered"}),
    ("unregister", {"container": "A"}),
    ("keep", {"container": "A"}),
    ("unkeep", {"container": "A"}),
    ("resolve", {"container": "A", "action": "rescan"}),
    ("undo", {"id": 1}),
    ("history-restore", {"container": "A", "path": "a1.bin"}),
    ("rebuild", {}),
])
def test_observe_refuses_writing_commands(world, cmd, args):
    e, a, b, c = world
    e.restart(with_mode(e, "observe"))
    if cmd == "register":
        args = {"path": os.path.join(e.area, args["path"])}
    before = area_state(e.area)
    with pytest.raises(Refused) as ex:
        e.svc.handle(cmd, args)
    assert ex.value.code == "observe_mode"
    assert area_state(e.area) == before


def test_observe_allows_rebuild_dry_and_reads(world):
    e, a, b, c = world
    e.restart(with_mode(e, "observe"))
    n = len(drive_writes(e))
    e.svc.handle("rebuild", {"dry": True})
    e.svc.handle("status", {})
    e.svc.handle("list", {})
    e.svc.handle("detail", {"container": a["id"]})
    assert drive_writes(e)[n:] == []


def test_observe_leaves_unfinished_transaction_for_later():
    """A crash left an EVICT half done; an observe daemon must not roll it forward or back."""
    from tests.harness import crash_runner  # noqa: F401  (the crash tests cover the live roll-forward)
    e = Env(name="obsrec")
    e.add_collection("Games")
    a = e.make("Games", "A", {"a1.bin": 3000, "a2.bin": 3000})
    tid = e.svc.ctx.journal.begin_txn("EVICT", a["id"], who="t", reason="t", rules="t",
                                      rows=[("a1.bin", 3000, None)])
    e.restart(with_mode(e, "observe"))
    before = area_state(e.area)
    rep = e.start()
    assert area_state(e.area) == before
    row = e.svc.db.one("SELECT status FROM txns WHERE id=?", (tid,))
    assert row["status"] == "PLANNED", (dict(row), rep)
    e.svc.close()


# ---------------------------------------------------------------------------------------------------- dry-run
def test_dry_run_is_additive_only(world):
    e, a, b, c = world
    e.restart(with_mode(e, "dry-run"))
    before_area = area_state(e.area)
    before = e.fd.all_objects()
    n_writes = len(drive_writes(e))

    out = run_everything(e, a, b, c)

    new_writes = drive_writes(e)[n_writes:]
    for ev in new_writes:                            # uploads, and a scratch file renamed onto a NEW name only
        assert ev[0] == "upload" or (ev[0] == "write" and ev[1].endswith(".hotswap-tmp")) or (ev[0] == "moveto" and ev[1].endswith(".hotswap-tmp") and ev[2] not in before), ev
    after = e.fd.all_objects()
    for path, md5 in before.items():                 # nothing that existed was changed or removed
        assert after.get(path) == md5, (path, out)
    added = set(after) - set(before)
    assert any("/Games/C--" in p and p.endswith("/new.bin") for p in added), added   # the new file IS uploaded (D8)
    assert not any("/.history/" in p or p.startswith(".history/") for p in added), added
    now = area_state(e.area)                         # nothing local deleted or changed; only new markers added
    for rel, v in before_area.items():
        if stat.S_ISDIR(v[0]):
            assert now[rel][:2] == v[:2] and now[rel][4] == v[4], rel   # a folder may get a new marker (mtime)
        else:
            assert now.get(rel) == v, (rel, out)
    # new: container markers, and the daemon's own heartbeat at the area root (Q2: dry-run claims the area as well)
    added_here = set(now) - set(before_area) - {".hotswap-daemon"}
    assert all(os.path.basename(r) == ".hotswap-id" for r in added_here), added_here
    assert stat.S_IMODE(os.lstat(b["path"]).st_mode) == 0
    assert out["offload_a"]["result"]["dry_run"] is True, out["offload_a"]
    assert e.fd.violations == []


# ---------------------------------------------------------------------------------------------------- live
def test_live_needs_go_live_record():
    with pytest.raises(ConfigError):
        build({"mode": {"mode": "live"}}, live_allowed=False)
    assert build({"mode": {"mode": "observe"}}).mode.mode == "observe"
    assert build({"mode": {"mode": "dry-run"}}).mode.mode == "dry-run"
    with pytest.raises(ConfigError):
        build({"mode": {"mode": "readonly"}})


def test_live_overwrites_with_history_move(world):
    e, a, b, c = world
    e.start()
    e.sync(c["id"])
    objs = e.fd.all_objects()
    assert any("/.history/" in p or p.startswith(".history/") for p in objs), "live keeps the old copy in history"
    assert e.fd.violations == []


# ---------------------------------------------------------------------------------------------------- DriveStore
@pytest.mark.parametrize("mode", ["observe", "dry-run"])
def test_drivestore_guard(world, mode, tmp_path):
    e, a, b, c = world
    ctx = e.svc.ctx
    store = DriveStore(e.fd, e.svc.db, with_mode(e, mode), e.clock, ctx.area_id)
    src = tmp_path / "x.bin"
    src.write_bytes(b"x")
    dp = e.svc.db.one("SELECT drive_path FROM containers WHERE id=?", (a["id"],))["drive_path"]
    rel = f"{dp}/a1.bin"
    assert e.fd.exists(store.p(rel)), rel
    before = e.fd.all_objects()
    want = "observe_mode" if mode == "observe" else "dry_run"
    with pytest.raises(Refused) as ex:
        store.remove(rel)
    assert ex.value.code == want
    with pytest.raises(Refused) as ex:
        store.put_file(str(src), rel, md5="9dd4e461268c8034f5c8564e155c67a6", size=1)   # overwrite
    assert ex.value.code == want
    with pytest.raises(Refused) as ex:
        store.remove_tree(dp)
    assert ex.value.code == want
    if mode == "observe":
        with pytest.raises(Refused) as ex:
            store.put_file(str(src), f"{dp}/brand-new.bin", md5="9dd4e461268c8034f5c8564e155c67a6", size=1)
        assert ex.value.code == "observe_mode"
    else:
        store.put_file(str(src), f"{dp}/brand-new.bin", md5="9dd4e461268c8034f5c8564e155c67a6", size=1)
        assert e.fd.exists(store.p(f"{dp}/brand-new.bin"))
    after = e.fd.all_objects()
    assert {k: v for k, v in after.items() if k in before} == before
