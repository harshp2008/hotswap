"""The rclone adapter (against a local folder, no network) and Drive history (layer 2) on the fake Drive."""
import os
import shutil
import tempfile

import pytest

from hotswap.config import build
from hotswap.db import Database
from hotswap.errors import DuplicateName, Offline, VerifyMismatch
from hotswap.history import DriveStore
from hotswap.rclone import RcloneRemote
from hotswap.util import FakeClock, md5_bytes, DAY
from tests.conftest import sandbox_root
from tests.harness.fakedrive import FakeDrive

needs_rclone = pytest.mark.skipif(shutil.which("rclone") is None, reason="rclone not installed")


@pytest.fixture
def root():
    return tempfile.mkdtemp(prefix="rr", dir=sandbox_root())


@needs_rclone
def test_rclone_adapter_roundtrip_on_a_local_folder_remote(root):
    """RcloneRemote with a plain folder as base: the real rclone binary, the real command lines, zero network."""
    r = RcloneRemote(os.path.join(root, "remote"))
    assert r.reachable()
    src = os.path.join(root, "a.bin")
    open(src, "wb").write(b"hello world" * 1000)
    r.upload(src, "area/c/a.bin")
    e = r.stat("area/c/a.bin")
    assert e.size == 11000 and e.md5 == md5_bytes(b"hello world" * 1000)
    assert r.stat("area/c/nope.bin") is None
    r.write_bytes("area/c/m.json", b"{}")
    assert r.read_bytes("area/c/m.json") == b"{}"
    names = sorted(x.path for x in r.lsjson("area/c") if not x.is_dir)
    assert names == ["a.bin", "m.json"]
    r.moveto("area/c/a.bin", "area/.history/v1/c/a.bin")
    assert r.stat("area/c/a.bin") is None and r.stat("area/.history/v1/c/a.bin") is not None
    r.copyto("area/.history/v1/c/a.bin", "area/c/a.bin")
    out = os.path.join(root, "dl", "a.bin")
    os.makedirs(os.path.dirname(out))
    r.download("area/c/a.bin", out)
    assert open(out, "rb").read() == b"hello world" * 1000
    rec = sorted(x.path for x in r.lsjson("area", recursive=True) if not x.is_dir)
    assert "c/a.bin" in rec and ".history/v1/c/a.bin" in rec
    assert r.lsjson("area/missing-dir") == []


@needs_rclone
def test_rclone_adapter_unreachable_remote_is_false_not_an_exception(root):
    r = RcloneRemote("definitelynotaremote:HotSwap", probe_timeout_s=3)
    assert r.reachable() is False


# ---------------------------------------------------------------------------------------------------------------

@pytest.fixture
def env(root):
    db = Database(os.path.join(root, "s.db"))
    clock = FakeClock()
    # these tests exercise the live mechanics of the store; the D8 mode guard has its own tests (test_modes.py)
    cfg = build({"history": {"keep_days": 30, "max_gb": 200}, "mode": {"mode": "live"}}, live_allowed=True)
    fd = FakeDrive(os.path.join(root, "drive"))
    store = DriveStore(fd, db, cfg, clock, "area1")
    return type("E", (), dict(db=db, clock=clock, cfg=cfg, fd=fd, store=store, root=root))


def mkfile(env, name, data: bytes):
    p = os.path.join(env.root, name)
    open(p, "wb").write(data)
    return p, md5_bytes(data), len(data)


def put(env, rel, data, name="src.bin"):
    p, m, n = mkfile(env, name, data)
    return env.store.put_file(p, rel, md5=m, size=n)


def test_new_upload_needs_no_history(env):
    put(env, "G/g1/a.bin", b"v1")
    assert env.fd.exists("area1/G/g1/a.bin")
    assert env.store.versions() == []
    assert env.fd.violations == []


def test_identical_upload_is_skipped(env):
    put(env, "G/g1/a.bin", b"v1")
    before = env.fd.calls.get("upload", 0)
    put(env, "G/g1/a.bin", b"v1")
    assert env.fd.calls.get("upload", 0) == before


def test_overwrite_moves_old_copy_to_history_first(env):
    put(env, "G/g1/a.bin", b"v1")
    env.clock.advance(60)
    put(env, "G/g1/a.bin", b"version-two")
    vs = env.store.versions()
    assert len(vs) == 1 and vs[0].path == "G/g1/a.bin" and vs[0].size == 2
    assert env.fd.peek("area1/G/g1/a.bin") == b"version-two"
    assert env.fd.peek(f"area1/.history/{vs[0].version}/G/g1/a.bin") == b"v1"
    # order of events: stat, moveto(history), upload
    ops = [e[0] for e in env.fd.events if e[0] in ("moveto", "upload")]
    assert ops == ["upload", "moveto", "upload"]
    assert env.fd.violations == []
    row = env.db.one("SELECT * FROM remote_ops")
    assert row["status"] == "DONE" and row["history_rel"].startswith(".history/")


def test_overwrite_without_the_store_is_a_violation_the_fake_detects(env):
    """Proof that the strict invariant check bites: write straight to the remote, bypassing DriveStore."""
    put(env, "G/g1/a.bin", b"v1")
    p, m, n = mkfile(env, "x.bin", b"sneaky")
    env.fd.upload(p, "area1/G/g1/a.bin")
    assert env.fd.violations and "upload onto existing" in env.fd.violations[0]
    env.fd.violations.clear()
    env.fd.trash("area1/G/g1/a.bin")
    assert "trash of a live object" in env.fd.violations[0]


def test_remove_is_a_history_move_never_a_delete(env):
    put(env, "G/g1/a.bin", b"v1")
    hrel = env.store.remove("G/g1/a.bin")
    assert not env.fd.exists("area1/G/g1/a.bin") and env.fd.exists(f"area1/{hrel}")
    assert env.fd.violations == []
    assert env.fd.find_in_trash("area1/G/g1/a.bin") == []        # not even the trash: it is in history


def test_wrong_md5_after_upload_raises_and_next_attempt_repairs(env):
    p, m, n = mkfile(env, "s.bin", b"payload-1234")
    env.fd.corrupt_next_upload = 1
    with pytest.raises(VerifyMismatch):
        env.store.put_file(p, "G/g/a.bin", md5=m, size=n)
    env.store.put_file(p, "G/g/a.bin", md5=m, size=n)             # retry: bad copy goes to history, good copy in place
    assert env.fd.stat("area1/G/g/a.bin").md5 == m
    assert len(env.store.versions()) == 1 and env.fd.violations == []


def test_truncated_upload_is_caught(env):
    p, m, n = mkfile(env, "s.bin", b"x" * 4000)
    env.fd.truncate_next_upload = 1
    with pytest.raises(VerifyMismatch):
        env.store.put_file(p, "G/g/a.bin", md5=m, size=n)


def test_duplicate_name_on_drive_raises(env):
    put(env, "G/g/a.bin", b"1")
    env.fd.duplicates.add("area1/G/g/a.bin")
    with pytest.raises(DuplicateName):
        env.store.stat("G/g/a.bin")


def test_manifest_write_is_atomic_and_old_manifest_goes_to_history(env):
    env.store.put_bytes("G/g/.hotswap-manifest.json", b'{"generation": 1}')
    env.store.put_bytes("G/g/.hotswap-manifest.json", b'{"generation": 2}')
    assert env.fd.peek("area1/G/g/.hotswap-manifest.json") == b'{"generation": 2}'
    assert not env.fd.exists("area1/G/g/.hotswap-manifest.json.hotswap-tmp")
    assert [v.size for v in env.store.versions()] == [len(b'{"generation": 1}')]
    assert env.fd.violations == []


def test_history_disabled_uses_drive_trash_not_history(env):
    cfg = env.cfg.with_changes(history={"enabled": False})
    store = DriveStore(env.fd, env.db, cfg, env.clock, "area1")
    env.fd.strict = False
    p, m, n = mkfile(env, "s.bin", b"one")
    store.put_file(p, "G/g/a.bin", md5=m, size=n)
    p2, m2, n2 = mkfile(env, "s2.bin", b"two!")
    store.put_file(p2, "G/g/a.bin", md5=m2, size=n2)
    assert store.versions() == []
    assert len(env.fd.find_in_trash("area1/G/g/a.bin")) == 1


# ---- retention ------------------------------------------------------------------------------------------------------

def history_with(env, versions):
    """versions: list of (age_days, path, data). Creates them directly in history with proper names."""
    from hotswap.util import ts_name
    made = []
    for i, (age, path, data) in enumerate(versions, 1):
        name = ts_name(env.clock.now() - age * DAY, i)
        env.fd.put_raw(f"area1/.history/{name}/{path}", data)
        made.append(name)
    return made


def test_purge_keep_days_never_removes_newest_version_of_a_path(env):
    names = history_with(env, [(50, "G/a", b"a-old"), (40, "G/a", b"a-older-but-newer"), (45, "G/b", b"b-only"),
                               (5, "G/c", b"c-recent")])
    rep = env.store.purge()
    removed = {(r["path"], r["size"]) for r in rep["removed"]}
    assert removed == {("G/a", 5)}                       # the 50-day-old a; a's 40-day copy is its newest -> kept
    assert env.fd.exists(f"area1/.history/{names[1]}/G/a")
    assert env.fd.exists(f"area1/.history/{names[2]}/G/b")          # only version of b: kept though 45 days old
    assert env.fd.exists(f"area1/.history/{names[3]}/G/c")
    assert not env.fd.exists(f"area1/.history/{names[0]}/G/a")
    assert len(env.fd.find_in_trash(f"area1/.history/{names[0]}/G/a")) == 1       # second net: Drive trash


def test_purge_max_gb_removes_oldest_first_but_keeps_newest_per_path(env):
    cfg = env.cfg.with_changes(history={"max_gb": 0.000003})            # about 3.2 KB
    store = DriveStore(env.fd, env.db, cfg, env.clock, "area1")
    big = b"x" * 1500
    history_with(env, [(10, "G/a", big), (9, "G/a", big), (8, "G/a", big), (7, "G/b", big)])
    rep = store.purge()
    assert rep["usage_before"] == 6000
    assert len(rep["removed"]) == 2 and all(r["path"] == "G/a" for r in rep["removed"])
    assert rep["removed"][0]["ts"] < rep["removed"][1]["ts"]
    left = {v.path for v in store.versions()}
    assert left == {"G/a", "G/b"}                                       # newest of each survives even over the cap


def test_purge_auto_purge_off_removes_nothing_and_warns_as_usage_climbs(env):
    cfg = env.cfg.with_changes(history={"auto_purge": False, "max_gb": 0.000005})
    store = DriveStore(env.fd, env.db, cfg, env.clock, "area1")
    history_with(env, [(90, "G/a", b"x" * 3000), (80, "G/a", b"y" * 3000)])
    rep = store.purge()
    assert rep["removed"] == [] and rep["warn"] is True
    assert len(store.versions()) == 2


def test_purge_skips_paths_under_an_open_history_restore(env):
    history_with(env, [(90, "G/a", b"old"), (80, "G/a", b"newer")])
    env.store.open_history_restores.add("G/a")
    assert env.store.purge()["removed"] == []
    env.store.open_history_restores.clear()
    assert len(env.store.purge()["removed"]) == 1


def test_purge_dry_run_changes_nothing(env):
    history_with(env, [(90, "G/a", b"old"), (80, "G/a", b"newer")])
    rep = env.store.purge(dry_run=True)
    assert len(rep["removed"]) == 1 and len(env.store.versions()) == 2


def test_restore_version_by_time_and_current_object_goes_to_history(env):
    put(env, "G/g/a.bin", b"v1")
    env.clock.advance(3600)
    t_between = env.clock.now()
    env.clock.advance(3600)
    put(env, "G/g/a.bin", b"v2-longer")
    env.clock.advance(3600)
    put(env, "G/g/a.bin", b"v3-longest-of-all")
    v = env.store.restore_version("G/g/a.bin", at=t_between + 1800)      # versions older than that: only v1
    assert v.size == 2
    assert env.fd.peek("area1/G/g/a.bin") == b"v1"
    assert env.fd.violations == []
    sizes = sorted(x.size for x in env.store.versions(path="G/g/a.bin"))
    assert sizes == sorted([2, 9, 17])                 # v1 still in history (copied), v2 and v3 preserved


def test_restore_version_unknown_path_raises(env):
    with pytest.raises(Exception) as ei:
        env.store.restore_version("G/none")
    assert getattr(ei.value, "code", "") == "no_history"


def test_offline_remote_raises_offline(env):
    env.fd.offline = True
    with pytest.raises(Offline):
        env.store.stat("G/a")
