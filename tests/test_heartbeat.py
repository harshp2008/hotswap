"""Q2 (D49, D50): `<area>/.hotswap-daemon`, the heartbeat that keeps two daemons with DIFFERENT databases off one area.

The one-daemon lock (B59) only covers two daemons on the same database. Throwaway areas only (fake Drive, or the real
daemon process on a local folder).
"""
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time

import pytest

from hotswap import faults, golive, heartbeat
from hotswap.config import resolve_paths
from hotswap.errors import Refused
from hotswap.lock import is_locked
from hotswap.service import Service
from tests.harness import fidelity as F
from tests.harness.env import Env
from tests.test_daemon_process import ROOT, cli, daemon  # noqa: F401  (the real-daemon fixture)

FILES = {"a.bin": 30_000, "b.bin": 3000, "data/c.pak": 20_000, "data/d.txt": b"hello\n"}


def new_env(name="hb", **kw):
    e = Env(name=name, **kw)
    e.start()
    e.add_collection("Games")
    return e


def second(e, tag="two", **cfg):
    """A second daemon: the same area, Drive and clock, its own database (a second config file with another db)."""
    st = os.path.join(e.root, tag)
    c = e.cfg.with_changes(paths={"db": os.path.join(st, "state.db"), "state_dir": os.path.join(st, "state")}, **cfg)
    s = Service(c, resolve_paths(c), e.fd, clock=e.clock, space_fn=e.space, handles_fn=e.handles,
                ismount_fn=lambda p: e.mounted)
    if c.mode.mode == "live":                          # the dangerous case: both really delete
        s.db.set_json(golive.RECORD_KEY, golive.make_record(c, e.clock.now()))
    return s


def beat_file(e):
    return os.path.join(e.area, ".hotswap-daemon")


def read_beat(e):
    with open(beat_file(e)) as fh:
        return json.load(fh)


def present(root, files=FILES):
    return sorted(r for r in files if os.path.lexists(os.path.join(root, r)))


def urgent(e):
    return [n for n in e.svc.handle("notices", {})["notices"] if n["kind"] == "other_daemon"]


# ---- the file --------------------------------------------------------------------------------------------------------
def test_the_daemon_writes_its_heartbeat_at_start_and_at_every_tick():
    e = new_env()
    b = read_beat(e)
    assert b["db"] == os.path.realpath(e.paths.db) and b["pid"] == os.getpid() and b["host"] == socket.gethostname()
    assert b["ts"] == e.clock.now() and b["boottime"] == e.clock.boottime() and b["boot_id"] == e.clock.boot_id()
    e.clock.advance(seconds=5)
    e.svc.tick()
    assert read_beat(e)["ts"] == e.clock.now()


def test_observe_mode_writes_no_heartbeat():
    """D8: observe writes nothing into the area."""
    e = Env(name="hbo", live=False, cfg={"mode": {"mode": "observe"}})
    e.start()
    e.svc.tick()
    assert not os.path.exists(beat_file(e))


def test_no_heartbeat_is_written_into_an_unmounted_area():
    e = new_env(cfg={"area": {"require_mountpoint": True}})
    os.unlink(beat_file(e))
    e.mounted = False
    e.svc.tick()
    assert not os.path.exists(beat_file(e))


# ---- starting a second daemon -------------------------------------------------------------------------------------------
def test_a_daemon_with_another_database_is_refused_while_the_heartbeat_is_fresh():
    e = new_env()
    e.make("Games", "g1", FILES)
    e.svc.tick()
    before = read_beat(e)
    s2 = second(e)
    e.clock.advance(seconds=179)
    with pytest.raises(Refused) as x:
        s2.start()
    assert x.value.code == "other_daemon"
    assert os.path.realpath(e.paths.db) in x.value.message and str(os.getpid()) in x.value.message
    assert read_beat(e) == before, "the refused daemon must not overwrite the heartbeat"
    s2.close()


def test_a_stale_heartbeat_does_not_block():
    e = new_env()
    s2 = second(e)
    e.clock.advance(seconds=181)
    s2.start()
    assert read_beat(e)["db"] == os.path.realpath(s2.paths.db)
    s2.close()


def test_the_same_database_does_not_block():
    e = new_env()
    e.restart()
    e.start()
    assert read_beat(e)["db"] == os.path.realpath(e.paths.db)


def test_a_clock_set_back_does_not_make_a_fresh_heartbeat_look_stale():
    """The age comes from CLOCK_BOOTTIME on the same boot, so a wall clock change does not move it."""
    e = new_env()
    s2 = second(e)
    e.clock.step(days=40)
    with pytest.raises(Refused):
        s2.start()
    e.clock.step(days=-80)
    with pytest.raises(Refused):
        s2.start()
    s2.close()


def test_after_a_reboot_the_wall_clock_decides():
    e = new_env()
    s2 = second(e)
    e.clock.reboot(off_seconds=600)
    s2.start()
    s2.close()


@pytest.mark.parametrize("content", [b"", b"not json", b"[1]", b'{"db": 3}'])
def test_an_unreadable_heartbeat_blocks_deletes_only_while_it_is_fresh(content):
    e = new_env()
    c = e.make("Games", "g1", FILES)
    with open(beat_file(e), "wb") as fh:
        fh.write(content)
    os.utime(beat_file(e), (e.clock.now(), e.clock.now()))
    with pytest.raises(Refused) as x:
        e.offload(c["id"])
    assert x.value.code == "other_daemon" and present(c["path"]) == sorted(FILES)
    e.clock.advance(seconds=181)
    e.offload(c["id"])
    assert e.container(c["id"])["state"] == "OFFLOADED"


# ---- no delete while another database's heartbeat is fresh ------------------------------------------------------------
def takeover(e):
    """What a second daemon does when it found ours stale: writes its own heartbeat."""
    s2 = second(e)
    e.clock.advance(seconds=181)
    s2.start()
    return s2


def test_an_offload_is_refused_while_another_daemon_has_the_area():
    e = new_env()
    c = e.make("Games", "g1", FILES)
    s2 = takeover(e)
    with pytest.raises(Refused) as x:
        e.offload(c["id"])
    assert x.value.code == "other_daemon" and os.path.realpath(s2.paths.db) in x.value.message
    assert present(c["path"]) == sorted(FILES) and not is_locked(c["path"])
    assert urgent(e) and urgent(e)[0]["severity"] == "urgent"
    s2.close()


def test_the_first_daemon_does_not_overwrite_the_others_heartbeat():
    e = new_env()
    s2 = takeover(e)
    e.svc.tick()
    assert read_beat(e)["db"] == os.path.realpath(s2.paths.db)
    assert urgent(e)
    s2.close()
    e.clock.advance(seconds=181)                      # the second one is gone: ours again
    e.svc.tick()
    assert read_beat(e)["db"] == os.path.realpath(e.paths.db) and not urgent(e)


@pytest.mark.parametrize("point", ["evict.after_lock", "evict.after_verify_all"])
def test_a_heartbeat_written_mid_offload_stops_it_before_the_first_delete(point):
    e = new_env()
    c = e.make("Games", "g1", FILES)
    s2 = second(e)

    def hook(name):
        if name == point:
            os.unlink(beat_file(e))
            assert s2.ctx.heartbeat.beat() is None
    s2.ctx.area.check()
    faults.set_hook(hook)
    try:
        r = e.offload(c["id"])
    finally:
        faults.set_hook(None)
    assert r["result"]["refused"] == "other_daemon" and r["result"]["files"] == 0, r
    assert present(c["path"]) == sorted(FILES) and not is_locked(c["path"])
    assert set(e.files(c["id"]).values()) == {"SYNCED"}
    assert urgent(e)
    s2.close()


def test_a_heartbeat_written_between_two_batches_stops_the_rest():
    e = new_env()
    e.svc.offload_engine.batch_files = 1
    c = e.make("Games", "g1", FILES)
    s2 = second(e)
    s2.ctx.area.check()

    def hook(name):
        if name == "evict.after_batch_done" and read_beat(e)["db"] == os.path.realpath(e.paths.db):
            os.unlink(beat_file(e))
            s2.ctx.heartbeat.beat()
    faults.set_hook(hook)
    try:
        r = e.offload(c["id"])
    finally:
        faults.set_hook(None)
    assert r["result"]["files"] == 1 and r["result"]["refused"] == "other_daemon", r
    st = {r: s for r, s in e.files(c["id"]).items() if r != ".hotswap-id"}      # the container identity file stays
    assert sorted(st) == sorted(FILES) and sorted(st.values()) == ["EVICTED", "SYNCED", "SYNCED", "SYNCED"], st
    assert e.container(c["id"])["state"] == "PARTIAL" and is_locked(c["path"])
    os.chmod(c["path"], 0o700)                          # (locked means unreadable: open it to count)
    assert len(present(c["path"])) == len(FILES) - 1
    s2.close()


def test_make_room_and_the_cleaner_delete_nothing_while_another_daemon_has_the_area():
    e = new_env()
    c = e.make("Games", "g1", FILES)
    os.makedirs(os.path.join(c["path"], "node_modules"))
    with open(os.path.join(c["path"], "node_modules", "x.js"), "w") as fh:
        fh.write("x" * 1000)
    with open(os.path.join(c["path"], "package.json"), "w") as fh:
        fh.write("{}")
    e.svc.handle("scan", {})
    e.sync(c["id"])
    s2 = takeover(e)
    e.svc.handle("make-room", {"bytes": 10 ** 9, "absolute": False, "wait": 60})
    e.space.extra = e.capacity
    e.svc.tick(force_scan=True)
    e.svc.run_jobs()
    assert present(c["path"]) == sorted(FILES)
    assert os.path.exists(os.path.join(c["path"], "node_modules", "x.js"))
    s2.close()


# ---- the heartbeat is not part of the user's data -----------------------------------------------------------------------
def test_the_heartbeat_is_in_no_scan_manifest_verify_or_rebuild():
    e = new_env()
    c = e.make("Games", "g1", FILES)
    e.svc.tick(force_scan=True)
    e.svc.run_jobs()
    before = F.manifest(c["path"])
    assert not any(".hotswap-daemon" in k for k in e.fd.all_objects())
    assert not e.svc.db.q("SELECT 1 FROM files WHERE rel LIKE '%hotswap-daemon%'")
    rep = e.svc.handle("verify", {"all": True, "wait": 60})["result"]
    assert rep["ok"] and "hotswap-daemon" not in json.dumps(rep), rep
    e.offload(c["id"])
    e.restore(c["id"])
    assert F.compare(before, F.manifest(c["path"])) == []
    e.lose_database()
    e.start()
    out = e.svc.handle("rebuild", {})
    assert "hotswap-daemon" not in json.dumps(out), out
    assert os.path.isfile(beat_file(e))


# ---- the real daemon process -----------------------------------------------------------------------------------------------
def second_config(daemon):  # noqa: F811
    cfg2 = os.path.join(daemon["base"], "config2.toml")
    text = open(daemon["cfg"]).read()
    for old, new in ((daemon["sock"], os.path.join(daemon["base"], "h2.sock")),
                     (f'{daemon["base"]}/st/state.db', f'{daemon["base"]}/st2/state.db'),
                     (f'{daemon["base"]}/st/state"', f'{daemon["base"]}/st2/state"'),
                     (f'{daemon["base"]}/d.lock', f'{daemon["base"]}/d2.lock')):
        assert old in text
        text = text.replace(old, new)
    open(cfg2, "w").write(text)
    return cfg2


def test_a_real_second_daemon_with_another_database_exits_naming_the_first(daemon):  # noqa: F811
    cfg2 = second_config(daemon)
    p = subprocess.run([sys.executable, "-m", "hotswap.daemon", "--config", cfg2], cwd=ROOT, env=daemon["env"],
                       capture_output=True, text=True, timeout=30)
    out = p.stdout + p.stderr
    assert p.returncode == 2, out
    assert f'{daemon["base"]}/st/state.db' in out and f"pid {daemon['proc'].pid}" in out, out
    assert not os.path.exists(os.path.join(daemon["base"], "h2.sock"))
    assert cli(daemon["sock"], "status")["result"]["daemon_state"] == "READY"


def test_the_real_daemon_holds_nothing_open_in_the_area(daemon):  # noqa: F811
    """`umount` must keep working: no descriptor, working folder or mapping of the daemon is inside the area."""
    path = os.path.join(daemon["area"], ".hotswap-daemon")
    first = json.load(open(path))
    assert first["pid"] == daemon["proc"].pid
    for _ in range(80):                                     # a tick (every 5 s) rewrites it
        if json.load(open(path))["ts"] > first["ts"]:
            break
        time.sleep(0.1)
    assert json.load(open(path))["ts"] > first["ts"]
    area = os.path.realpath(daemon["area"])
    proc = f"/proc/{daemon['proc'].pid}"
    for _ in range(20):
        links = [os.readlink(f"{proc}/cwd")]
        for fd in os.listdir(f"{proc}/fd"):
            try:
                links.append(os.readlink(f"{proc}/fd/{fd}"))
            except OSError:
                pass
        assert not [x for x in links if x == area or x.startswith(area + os.sep)], links
        time.sleep(0.05)
    assert area not in open(f"{proc}/maps").read()
    assert sorted(n for n in os.listdir(area) if "daemon" in n) == [".hotswap-daemon"]


def test_the_heartbeat_is_renewed_while_the_worker_is_busy(tmp_path, monkeypatch):
    """A long transfer runs on the worker, so there are no ticks for as long as it lasts: a thread of its own keeps the
    heartbeat fresh."""
    from hotswap import daemon as daemonmod
    from tests.harness.fakedrive import FakeDrive
    e = new_env("hbt")
    cfg = os.path.join(e.root, "d.toml")
    st = os.path.join(e.root, "dst")
    with open(cfg, "w") as fh:
        fh.write(f'[area]\nmount = "{e.area}"\nsize_gb = {e.capacity / (1 << 30)}\ndrive_remote = "fake:HotSwap"\n'
                 f'require_mountpoint = false\n[eviction]\nlow_free_gb = 0.007\ntarget_free_gb = 0.014\n'
                 f'max_txn_gb = 0.03\nmax_container_gb = 0.03\n[paths]\ndb = "{st}/state.db"\nstate_dir = "{st}/s"\n'
                 f'socket = "{e.root}/b.sock"\nlock_file = "{e.root}/b.lock"\n')
    e.svc.close()
    os.unlink(beat_file(e))
    monkeypatch.setattr(heartbeat, "BEAT_EVERY_S", 0.05)
    monkeypatch.setattr(Service, "tick", lambda self, **kw: {})
    d = daemonmod.Daemon(cfg, remote=FakeDrive(os.path.join(e.root, "drive2")))
    d.start()
    try:
        os.unlink(beat_file(e))
        for _ in range(100):
            if os.path.exists(beat_file(e)):
                break
            time.sleep(0.05)
        assert read_beat(e)["db"] == os.path.realpath(f"{st}/state.db")
    finally:
        d.stop()
    assert not d.beater.is_alive()
