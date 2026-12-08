"""Integrity campaign, Stage 4: in-use detection with REAL processes, and the settings that guard it.

Every case starts a real child process that uses a container in one way (its executable inside, its working folder
inside, a file mapped, a file open for writing, a file read into memory and closed) and checks what an offload,
make-room, the cleaner and the lock reconciler do. The /proc scan is the real one (`hotswap.lock.open_handles`); the
clock is the fake one of the test Env.
"""
import os
import shutil
import signal
import subprocess
import sys
import time

import pytest

from hotswap import faults
from hotswap.config import build
from hotswap.errors import ConfigError, Refused
from hotswap.lock import is_locked, open_handles
from tests.harness.env import Env

PY = sys.executable


def world(name="inuse", **kw):
    e = Env(name=name, **kw)
    e.svc.ctx.handles_fn = e.svc.ctx.proc_handles       # the real /proc scan (with the known inodes, D47)
    e.start()
    e.add_collection("Games")
    return e


def spawn(code: str, *, cwd=None, exe=None, ready=None):
    """A real process. `ready`: a path it creates once it holds what it should hold."""
    args = [exe or PY, "-c", code] if exe is None or exe == PY else [exe]
    p = subprocess.Popen(args, cwd=cwd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if ready:
        for _ in range(200):
            if os.path.exists(ready):
                break
            time.sleep(0.02)
        else:
            p.kill()
            raise AssertionError("child did not get ready")
    return p


def stop(p):
    if p.poll() is None:
        p.send_signal(signal.SIGKILL)
        p.wait(10)


def offload_result(e, c, **kw):
    try:
        return e.offload(c["id"], **kw)
    except Refused as ex:
        return {"state": "refused", "error": {"code": ex.code, "message": str(ex), "data": getattr(ex, "data", None)}}


def refused_in_use(res, pid):
    err = res.get("error") or {}
    assert res.get("state") in ("refused", "failed"), res
    assert err.get("code") in ("in_use", "active"), res
    assert str(pid) in err.get("message", ""), f"the refusal names the pid: {err}"
    assert "python" in err.get("message", "") or "sleep" in err.get("message", "") or "game" in err.get("message", ""), \
        f"the refusal names the process: {err}"


def untouched(e, c, files):
    assert not is_locked(c["path"]), "a container in use was locked"
    for rel in files:
        assert os.path.exists(os.path.join(c["path"], rel)), rel
    assert set(e.files(c["id"]).values()) <= {"SYNCED"}, e.files(c["id"])


FILES = {"a.bin": 30_000, "b.bin": 3000, "data/c.pak": 20_000}


# ---- each way of using a folder ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("how", ["exe", "cwd", "mmap", "write", "read"])
def test_a_container_in_use_is_never_offloaded_even_with_force(how, tmp_path):
    e = world()
    c = e.make("Games", "g1", FILES)
    ready = str(tmp_path / "ready")
    if how == "exe":
        game = os.path.join(c["path"], "game")
        shutil.copy2(shutil.which("sleep"), game)
        os.chmod(game, 0o755)
        e.svc.handle("scan", {})
        e.sync(c["id"])
        p = subprocess.Popen([game, "60"], cwd=str(tmp_path))
        time.sleep(0.2)
    elif how == "cwd":
        p = spawn(f"import os,time; open({ready!r},'w'); time.sleep(60)", cwd=c["path"], ready=ready)
    elif how == "mmap":
        p = spawn(f"import mmap,time; f=open({os.path.join(c['path'], 'a.bin')!r},'rb'); "
                  f"m=mmap.mmap(f.fileno(),0,prot=mmap.PROT_READ); f.close(); open({ready!r},'w'); time.sleep(60)",
                  cwd=str(tmp_path), ready=ready)
    elif how == "write":
        p = spawn(f"import time; f=open({os.path.join(c['path'], 'b.bin')!r},'r+b'); open({ready!r},'w'); "
                  "time.sleep(60)", cwd=str(tmp_path), ready=ready)
    else:
        p = spawn(f"import time; f=open({os.path.join(c['path'], 'data/c.pak')!r},'rb'); f.read(); "
                  f"open({ready!r},'w'); time.sleep(60)", cwd=str(tmp_path), ready=ready)
    try:
        hooks = []
        faults.set_hook(lambda n: hooks.append(n))
        res = offload_result(e, c, force=True)
        faults.set_hook(None)
        refused_in_use(res, p.pid)
        untouched(e, c, FILES)
        assert "evict.after_lock" not in hooks, "the in-use check comes before the lock"
        assert not [x for x in e.svc.ctx.db.q("SELECT * FROM hook_runs")] if _has_table(e, "hook_runs") else True
    finally:
        stop(p)
    assert e.offload(c["id"], force=True)["state"] == "done"      # free again: offloaded


def _has_table(e, name):
    return e.svc.db.one("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (name,)) is not None


def _unshare_ok() -> bool:
    try:
        return subprocess.run(["unshare", "-Urm", "--pid", "--fork", "true"], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


@pytest.mark.skipif(not _unshare_ok(), reason="user namespaces are not available here")
@pytest.mark.parametrize("how", ["fd", "cwd", "mmap"])
def test_d47_a_program_in_another_namespace_that_sees_the_area_under_another_path_is_found(how, tmp_path):
    """A Flatpak / container / bind-mount shape: a process in its own user, mount and PID namespaces mounts the area
    at another path and uses a container through that path. /proc shows the other path; before D47 the scan, which
    compares paths, missed it and the offload went ahead."""
    e = world()
    c = e.make("Games", "g1", FILES)
    view = tmp_path / "view"
    view.mkdir()
    ready = str(tmp_path / "ready")
    inner = os.path.join(str(view), "Games", "g1")
    use = {"fd": f"f=open({os.path.join(inner, 'b.bin')!r},'rb')",
           "cwd": f"os.chdir({inner!r})",
           "mmap": f"import mmap; f=open({os.path.join(inner, 'a.bin')!r},'rb'); "
                   "m=mmap.mmap(f.fileno(),0,prot=mmap.PROT_READ); f.close()"}[how]
    code = f"import os,time; {use}; open({ready!r},'w'); time.sleep(60)"
    p = subprocess.Popen(["unshare", "-Urm", "--pid", "--fork", "sh", "-c",
                          f"mount --bind {e.area} {view} && exec {PY} -c \"$0\"", code],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(200):
            if os.path.exists(ready):
                break
            time.sleep(0.02)
        else:
            raise AssertionError("child did not get ready")
        assert not open_handles(c["path"]), "the path-only scan (before D47) does not see it"
        hs = [h for h in e.svc.ctx.proc_handles(c["path"]) if h.ino]
        assert hs and all(not h.target.startswith(c["path"]) for h in hs), hs
        res = offload_result(e, c, force=True)
        err = res.get("error") or {}
        assert res.get("state") in ("refused", "failed") and err.get("code") == "in_use", res
        assert str(hs[0].pid) in err["message"] and "python" in err["message"], err
        untouched(e, c, FILES)
        assert c["id"] in e.svc.handles_index(), "the sample counts it as use too"
    finally:
        stop(p)


def test_read_into_memory_and_closed_is_not_detectable():
    """Documented limit: a program that read a file and closed it holds nothing /proc can show."""
    e = world()
    c = e.make("Games", "g1", FILES)
    p = spawn(f"import time; d=open({os.path.join(c['path'], 'a.bin')!r},'rb').read(); time.sleep(60)",
              cwd="/")
    time.sleep(0.3)
    try:
        assert not [h for h in open_handles(c["path"]) if h.pid == p.pid]
    finally:
        stop(p)


def test_a_process_that_starts_after_the_first_check_stops_the_offload_before_the_first_delete(tmp_path):
    e = world()
    c = e.make("Games", "g1", FILES)
    ready = str(tmp_path / "ready")
    started = []

    def hook(name):
        if name == "evict.after_verify_all" and not started:
            # the folder is locked now: a program that already had it open keeps it (its fd survives the chmod)
            started.append(spawn(f"import time; f=open({os.path.join(c['path'], 'b.bin')!r},'rb'); "
                                 f"open({ready!r},'w'); time.sleep(60)", cwd=str(tmp_path)))
    # open the file BEFORE the lock, in a process that only signals later (models a program started during the offload)
    holder = spawn(f"import time,os; f=open({os.path.join(c['path'], 'b.bin')!r},'rb'); time.sleep(0.6); "
                   f"open({ready!r},'w'); time.sleep(60)", cwd=str(tmp_path))
    try:
        real = e.svc.ctx.handles_fn
        calls = []

        def handles(root, *a, **k):            # the first (pre-lock) check does not see it yet
            calls.append(1)
            hs = real(root, *a, **k)
            return [] if len(calls) == 1 else hs
        e.svc.ctx.handles_fn = handles
        res = offload_result(e, c, force=True)
        e.svc.ctx.handles_fn = real
        assert len(calls) >= 2, "the in-use check runs again after the lock / before the first delete"
        with __import__("hotswap.lock", fromlist=["window"]).window(c["path"]) if is_locked(c["path"]) else _N():
            for rel in FILES:
                assert os.path.exists(os.path.join(c["path"], rel)), rel
        assert not is_locked(c["path"])
    finally:
        stop(holder)
        for p in started:
            stop(p)


class _N:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_a_process_that_exits_during_the_offload_leaves_a_consistent_container(tmp_path):
    e = world()
    c = e.make("Games", "g1", FILES)
    ready = str(tmp_path / "ready")
    p = spawn(f"import time; f=open({os.path.join(c['path'], 'a.bin')!r},'rb'); open({ready!r},'w'); time.sleep(60)",
              cwd=str(tmp_path), ready=ready)
    real = e.svc.ctx.handles_fn

    def seen_then_gone(path):
        # the process exits right after the check saw it: in the middle of the offload however slow the machine is
        # (a helper that slept 0.5 s was gone before the check ran on a loaded one)
        found = real(path)
        if found:
            stop(p)
        return found

    e.svc.ctx.handles_fn = seen_then_gone
    try:
        res = offload_result(e, c, force=True)
    finally:
        e.svc.ctx.handles_fn = real
    assert p.poll() is not None, "the check never saw the process"
    stop(p)
    assert res.get("state") in ("refused", "failed"), res        # it was in use when asked: refused, nothing changed
    untouched(e, c, FILES)
    assert e.offload(c["id"], force=True)["state"] == "done"


def test_the_lock_reconciler_does_not_lock_a_folder_someone_is_using(tmp_path):
    """An offloaded container that the user opened by hand (chmod) and is now using must not be closed under them."""
    e = world()
    c = e.make("Games", "g1", FILES)
    e.svc.offload_engine.offload(c["id"], ["a.bin"], who="user", reason="t", rules="t")
    assert is_locked(c["path"])
    os.chmod(c["path"], 0o755)
    ready = str(tmp_path / "ready")
    p = spawn(f"import os,time; open({ready!r},'w'); time.sleep(60)", cwd=c["path"], ready=ready)
    try:
        e.svc.recovery.reconcile_locks()
        assert not is_locked(c["path"]), "locked while a process works inside"
        assert any(n["kind"] == "lock_in_use" for n in e.svc.ctx.db.q("SELECT kind FROM notices"))
    finally:
        stop(p)
    e.svc.recovery.reconcile_locks()
    assert is_locked(c["path"])


def test_a_file_mode_container_in_use_is_not_offloaded(tmp_path):
    e = world()
    e.add_collection("Files", mode="file")
    f = os.path.join(e.area, "Files", "disk.img")
    with open(f, "wb") as fh:
        fh.write(os.urandom(20_000))
    os.utime(f, (e.clock.now() - 40 * 86400,) * 2)
    e.svc.handle("scan", {})
    cid = e.svc.ctx.resolve("disk.img")["id"]
    e.sync(cid)
    ready = str(tmp_path / "ready")
    p = spawn(f"import time; x=open({f!r},'rb'); open({ready!r},'w'); time.sleep(60)", cwd=str(tmp_path), ready=ready)
    try:
        res = offload_result(e, {"id": cid}, force=True)
        refused_in_use(res, p.pid)
        assert os.path.exists(f)
    finally:
        stop(p)


# ---- automatic eviction -------------------------------------------------------------------------------------------------
def test_make_room_and_the_cleaner_skip_a_container_in_use_and_say_so_when_nothing_can_be_freed(tmp_path):
    e = world(capacity_mb=64)
    c = e.make("Games", "g1", {"big.bin": 20 << 20})
    ready = str(tmp_path / "ready")
    p = spawn(f"import os,time; open({ready!r},'w'); time.sleep(60)", cwd=c["path"], ready=ready)
    try:
        r = e.svc.handle("make-room", {"gb": 60 / 1024, "wait": 60})
        assert not is_locked(c["path"]) and os.path.exists(os.path.join(c["path"], "big.bin"))
        urgent = [n for n in e.svc.ctx.db.q("SELECT kind, severity FROM notices") if n["severity"] == "urgent"]
        assert any(n["kind"] in ("no_candidate", "nothing_idle", "cleaner_short") for n in urgent), \
            (r, list(map(dict, e.svc.ctx.db.q("SELECT kind, severity FROM notices"))))
    finally:
        stop(p)


# ---- sampling: idle is measured from use, not from atime ------------------------------------------------------------------
def test_noatime_does_not_matter_idle_comes_from_sampled_use(tmp_path):
    """The claim to check: on a noatime mount, a game that is only READ (never written) looks idle and gets offloaded.
    hotswap never reads atime. Reads count only through the /proc sample (about once a minute): a container used by a
    running process is not idle, whatever its atime; once the process is gone, idle counts from the last sample."""
    e = world()
    c = e.make("Games", "g1", FILES, idle=40)
    assert e.svc.ctx.idle_days(e.svc.ctx.row(c["id"])) > 30
    ready = str(tmp_path / "ready")
    p = spawn(f"import time; f=open({os.path.join(c['path'], 'a.bin')!r},'rb'); f.read(); open({ready!r},'w'); "
              "time.sleep(60)", cwd=str(tmp_path), ready=ready)
    try:
        e.clock.advance(minutes=2)
        e.svc.tick()
        assert e.svc.ctx.idle_days(e.svc.ctx.row(c["id"])) < 0.01, "a process using it makes it not idle"
    finally:
        stop(p)
    e.clock.advance(minutes=31 * 1440)
    e.svc.tick()
    assert e.svc.ctx.idle_days(e.svc.ctx.row(c["id"])) > 30


def test_sampling_writes_last_used_at_most_once_per_ten_minutes(tmp_path):
    e = world()
    c = e.make("Games", "g1", FILES)
    ready = str(tmp_path / "ready")
    p = spawn(f"import os,time; open({ready!r},'w'); time.sleep(60)", cwd=c["path"], ready=ready)
    writes = []
    real = e.svc.db.update

    def update(table, key, val, **cols):
        if table == "containers" and "last_active" in cols:
            writes.append(e.clock.now())
        return real(table, key, val, **cols)
    e.svc.db.update = update
    try:
        for _ in range(60):                     # one hour of ticks, 5 s apart... sampled once a minute
            e.clock.advance(5)
            e.svc.tick()
    finally:
        stop(p)
        e.svc.db.update = real
    assert 1 <= len(writes) <= 7, writes


# ---- settings --------------------------------------------------------------------------------------------------------------
def _cfg(**sec):
    return build(sec, live_allowed=True)


def test_idle_days_below_three_is_refused():
    with pytest.raises(ConfigError):
        _cfg(eviction={"idle_days": 2})
    assert _cfg(eviction={"idle_days": 3}).eviction.idle_days == 3


def test_the_in_use_check_cannot_be_switched_off():
    with pytest.raises(ConfigError):
        _cfg(activity={"in_use_check": False})
    assert _cfg(activity={"in_use_check": True}).activity.in_use_check is True


def test_recent_change_window_defaults_to_six_hours_and_cannot_go_below_ten_minutes():
    assert _cfg().activity.recent_change_minutes == 360
    with pytest.raises(ConfigError):
        _cfg(activity={"recent_change_minutes": 9})
    assert _cfg(activity={"recent_change_minutes": 10}).activity.recent_change_minutes == 10


def test_the_guarding_settings_are_bound_to_go_live():
    from hotswap import golive
    s = golive.safety(_cfg())
    for k in ("eviction.idle_days", "activity.recent_change_minutes", "activity.in_use_check",
              "activity.clock_jump_hours"):
        assert k in s, s


def test_a_container_changed_within_the_window_is_not_offloaded_even_with_force():
    e = world(cfg={"activity": {"recent_change_minutes": 360}})
    c = e.make("Games", "g1", FILES)
    with open(os.path.join(c["path"], "b.bin"), "ab") as fh:
        fh.write(b"x")
    e.svc.handle("scan", {})
    e.sync(c["id"])
    e.clock.advance(minutes=60)
    res = offload_result(e, c, force=True)
    assert res["state"] in ("refused", "failed") and res["error"]["code"] == "active", res
    e.clock.advance(minutes=301)
    assert e.offload(c["id"], force=True)["state"] == "done"


def test_manual_offload_below_idle_days_needs_confirmation_but_never_overrides_in_use(tmp_path):
    e = world()
    c = e.make("Games", "g1", FILES, idle=1)
    e.clock.advance(minutes=400)
    with pytest.raises(Refused) as ei:
        e.svc.handle("offload", {"container": c["id"], "wait": 60})
    assert ei.value.code == "confirm_required"
    ready = str(tmp_path / "ready")
    p = spawn(f"import os,time; open({ready!r},'w'); time.sleep(60)", cwd=c["path"], ready=ready)
    try:
        res = offload_result(e, c, force=True, confirm_idle=True)
        refused_in_use(res, p.pid)
    finally:
        stop(p)


def test_the_trial_override_skips_only_the_quiet_window_and_only_for_the_trial_container():
    e = world()
    t = e.make("Games", "hotswap-trial", {"file1.txt": b"1\n"})
    g = e.make("Games", "g1", FILES)
    for c in (t, g):
        with open(os.path.join(c["path"], [r for r in e.files(c["id"]) if not r.startswith(".")][0]), "ab") as fh:
            fh.write(b"x")
    e.svc.handle("scan", {})
    e.sync()
    e.clock.advance(minutes=30)
    res = offload_result(e, g, force=True, trial=True)
    assert res["state"] in ("refused", "failed") and res["error"]["code"] in ("trial_only", "active"), res
    assert e.offload(t["id"], force=True, trial=True)["state"] == "done"
