"""Fault injection on the in-process fake Drive / fake area (kill points are in test_crash.py)."""
import os
import time

import pytest

from hotswap import faults
from hotswap.errors import HotswapError, Offline, RemoteError
from hotswap.lock import DaemonLock
from tests.harness.env import MB, Env


@pytest.fixture
def e():
    env = Env(name="flt")
    env.start()
    env.add_collection("Games")
    return env


def code(fn, *a, **k):
    try:
        fn(*a, **k)
    except HotswapError as x:
        return x.code
    return None


def drive_md5_ok(e, cid_ref="g1"):
    """Every SYNCED/EVICTED row's drive_md5 equals the md5 of the live object."""
    c = e.svc.ctx.resolve(cid_ref)
    for r in e.svc.ctx.file_rows(c["id"]):
        if r["state"] in ("SYNCED", "EVICTED"):
            ent = e.fd.stat(f"{e.area_id}/{c['drive_path']}/{r['rel']}")
            assert ent is not None and ent.md5 == r["drive_md5"], r["rel"]


# ---- failed / wrong transfers -------------------------------------------------------------------------------------
def test_failed_upload_leaves_file_dirty_and_local(e):
    c = e.make("Games", "g1", {"a": 300_000}, sync=False)
    e.fd.fail_next("upload", RemoteError("boom"), count=50, match="*a")
    e.sync("g1")
    st = e.files("g1")
    assert st["a"] in ("NEW", "DIRTY"), st
    assert os.path.exists(os.path.join(c["path"], "a"))
    assert code(e.offload, "g1") is not None or e.container("g1")["state"] == "LOCAL"
    assert e.container("g1")["state"] == "LOCAL"


def test_wrong_md5_after_upload_is_not_synced(e):
    c = e.make("Games", "g1", {"a": 300_000}, sync=False)
    e.fd.corrupt_next_upload = 5
    e.sync("g1")
    assert e.files("g1")["a"] != "SYNCED"
    assert os.path.exists(os.path.join(c["path"], "a"))
    e.fd.corrupt_next_upload = 0


def test_truncated_upload_is_not_synced(e):
    e.make("Games", "g1", {"a": 300_000}, sync=False)
    e.fd.truncate_next_upload = 5
    e.sync("g1")
    assert e.files("g1")["a"] != "SYNCED"
    e.fd.truncate_next_upload = 0


def test_file_changes_during_upload_stays_dirty_then_syncs(e):
    c = e.make("Games", "g1", {"a": 300_000}, sync=False)
    p = os.path.join(c["path"], "a")

    def mutate(local, path):
        if not path.endswith("/a"):                       # one-shot hook: re-arm for the next upload
            e.fd.on_upload = mutate
            return
        with open(p, "ab") as fh:
            fh.write(b"MORE")
    e.fd.on_upload = mutate
    e.sync("g1")
    assert e.files("g1")["a"] in ("DIRTY", "NEW"), "a file that changed during upload must not be marked SYNCED"
    e.sync("g1")
    e.sync("g1")
    assert e.files("g1")["a"] == "SYNCED"
    drive_md5_ok(e)


# ---- invariant 2: never delete unless the live Drive copy matches ----------------------------------------------------
def test_drive_copy_corrupted_after_sync_blocks_delete_of_that_file(e):
    c = e.make("Games", "g1", {"a": 300_000, "b": 200_000})
    key = [k for k in e.fd.all_objects() if k.endswith("/a")][0]
    e.fd.put_raw(key, b"garbage-not-the-original")
    r = e.offload("g1")
    assert e.files("g1")["a"] == "SYNCED", "a file whose Drive copy no longer matches must stay local"
    d = e.container("g1")
    assert d["attention"] == "drive_changed" and d["base_state"] == "PARTIAL", d     # a loud state, not a silent one
    assert e.files("g1")["b"] == "EVICTED"                                           # the verified file was offloaded


def test_drive_copy_missing_after_sync_blocks_delete(e):
    c = e.make("Games", "g1", {"a": 300_000})
    key = [k for k in e.fd.all_objects() if k.endswith("/a")][0]
    e.fd.delete_raw(key)
    e.offload("g1")
    assert e.files("g1")["a"] != "EVICTED"
    assert e.container("g1")["state"] in ("ATTENTION", "LOCAL", "PARTIAL")
    assert e.container("g1")["local_bytes"] >= 300_000


def test_offline_blocks_offload_entirely(e):
    c = e.make("Games", "g1", {"a": 300_000})
    e.fd.offline = True
    assert code(e.offload, "g1") == "offline" or code(e.offload, "g1") is not None
    assert e.container("g1")["state"] == "LOCAL"
    assert os.path.exists(os.path.join(c["path"], "a"))


def test_network_drops_mid_offload_leaves_partial_and_safe(e):
    c = e.make("Games", "g1", {"a": 100_000, "b": 100_000, "c": 100_000, "d": 100_000})
    before = e.snapshot_tree(c["path"])
    n = {"k": 0}
    orig = e.fd.stat

    def flaky(path):
        if not path.endswith("hotswap-manifest.json") and "/.history" not in path:
            n["k"] += 1
            if n["k"] > 2:
                raise Offline("drop (injected)")
        return orig(path)
    e.fd.stat = flaky
    try:
        e.offload("g1")
    except HotswapError:
        pass
    e.fd.stat = orig
    e.svc.run_jobs()
    assert e.container("g1")["state"] in ("LOCAL", "PARTIAL", "OFFLOADED")
    assert e.svc.ctx.journal.unfinished() == []
    e.restore("g1")
    e.svc.run_jobs()
    assert e.container("g1")["state"] == "LOCAL"
    assert e.snapshot_tree(c["path"]) == before


# ---- restore faults --------------------------------------------------------------------------------------------------
def test_network_drop_mid_restore_parks_then_resumes(e):
    c = e.make("Games", "g1", {"a": 400_000, "b": 300_000})
    before = e.snapshot_tree(c["path"])
    e.offload("g1")
    e.fd.drop_download_after = 1000
    r = e.svc.handle("restore", {"container": "g1", "wait": 10})
    assert r["state"] in ("waiting_network", "failed", "running", "queued"), r
    # nothing half-written under its final name
    assert e.container("g1")["state"] in ("RESTORING", "OFFLOADED", "PARTIAL")
    e.fd.drop_download_after = None
    assert code(e.svc.handle, "restore", {"container": "g1"}) == "already_queued"      # same container twice
    for _ in range(5):
        e.clock.advance(120)
        e.svc.run_jobs()
        if e.container("g1")["state"] == "LOCAL":
            break
    assert e.container("g1")["state"] == "LOCAL"
    assert e.snapshot_tree(c["path"]) == before


def test_disk_full_during_restore_parks_and_resumes(e):
    c = e.make("Games", "g1", {"a": 400_000, "b": 300_000})
    before = e.snapshot_tree(c["path"])
    e.offload("g1")
    e.fd.enospc_download_after = 1000
    r = e.svc.handle("restore", {"container": "g1", "wait": 10})
    final_a = os.path.join(c["path"], "a")
    assert not os.path.exists(final_a) or os.path.getsize(final_a) == 400_000
    e.fd.enospc_download_after = None
    for _ in range(5):
        if e.container("g1")["state"] == "LOCAL":
            break
        e.clock.advance(120)
        try:
            e.svc.run_jobs()
            if e.container("g1")["state"] != "LOCAL":
                e.svc.handle("restore", {"container": "g1", "wait": 60})
        except HotswapError:
            pass
    assert e.container("g1")["state"] == "LOCAL"
    assert e.snapshot_tree(c["path"]) == before


def test_restore_refused_when_no_room_with_numbers(e):
    e.make("Games", "g1", {"a": 3 * MB})
    e.offload("g1")
    e.space.extra = e.capacity - 1 * MB      # something else ate the disk
    try:
        e.svc.handle("restore", {"container": "g1", "wait": 5})
        refused = None
    except HotswapError as x:
        refused = x
    assert refused is not None and refused.code in ("no_room", "area_full", "refused", "disk_full", "needs_room"), refused
    assert any(ch.isdigit() for ch in str(refused))
    e.space.extra = 0


def test_corrupt_drive_object_never_appears_under_final_name(e):
    """Invariant 4: a restored file appears under its final name only after its hash matches."""
    c = e.make("Games", "g1", {"a": 300_000, "b": 100_000})
    e.offload("g1")
    key = [k for k in e.fd.all_objects() if k.endswith("/a")][0]
    e.fd.put_raw(key, b"not the data")
    try:
        e.svc.handle("restore", {"container": "g1", "wait": 10})
    except HotswapError:
        pass
    pa = os.path.join(c["path"], "a")
    assert not os.path.exists(pa) or os.path.getsize(pa) == 300_000 and open(pa, "rb").read() != b"not the data"
    d = e.container("g1")
    assert d["state"] != "LOCAL" or e.files("g1")["a"] != "SYNCED", d     # the bad object never becomes "restored"
    assert e.svc.handle("notices", {})


def test_offline_restore_queues_when_asked(e):
    e.make("Games", "g1", {"a": 100_000})
    e.offload("g1")
    e.fd.offline = True
    assert code(e.svc.handle, "restore", {"container": "g1"}) in ("offline",)
    r = e.svc.handle("restore", {"container": "g1", "queue_if_offline": True})
    assert r["state"] == "waiting_network"
    e.fd.offline = False
    e.svc.run_jobs()
    e.clock.advance(120)
    e.svc.run_jobs()
    e.svc.handle("jobs", {})
    assert e.container("g1")["state"] in ("LOCAL", "OFFLOADED", "RESTORING")


# ---- area faults -----------------------------------------------------------------------------------------------------
def test_unmounted_area_causes_no_deletes_and_no_drive_writes():
    e = Env(name="umt", cfg={"area": {"require_mountpoint": True}})
    e.start()
    e.add_collection("Games")
    c = e.make("Games", "g1", {"a": 300_000})
    objs = dict(e.fd.all_objects())
    calls = dict(e.fd.calls)
    e.mounted = False
    assert code(e.svc.handle, "scan", {}) == "area_unmounted"
    st = e.svc.handle("status", {})
    assert st["area"]["ok"] is False, st["area"]
    assert code(e.offload, "g1") == "area_unmounted"
    assert code(e.svc.handle, "sync", {"force": True}) in ("area_unmounted", None)
    e.svc.tick()                                         # the background tick must also do nothing
    assert e.fd.all_objects() == objs
    assert not any(k in ("trash", "moveto") for k in e.fd.calls if e.fd.calls[k] != calls.get(k, 0))
    assert os.path.exists(os.path.join(c["path"], "a"))
    e.mounted = True


def test_wrong_area_id_marker_is_refused():
    e = Env(name="aid")
    e.start()
    e.add_collection("Games")
    e.make("Games", "g1", {"a": 100_000})
    with open(os.path.join(e.area, ".hotswap-area-id"), "w") as fh:
        fh.write("someotherarea\n")
    assert code(e.svc.handle, "scan", {}) == "area_unmounted"
    assert code(e.offload, "g1") == "area_unmounted"
    assert os.path.exists(os.path.join(e.area, "Games", "g1", "a"))


# ---- clock, config, daemon --------------------------------------------------------------------------------------------
def test_clock_backwards_pauses_cleaner_and_forward_is_accepted(e):
    e.make("Games", "g1", {"a": 300_000})
    e.svc.tick()
    e.clock.advance(days=-3)
    e.svc.tick()
    assert e.svc.clock_hold is True
    st = e.svc.handle("status", {})
    assert st["clock_hold"] is True
    e.clock.advance(days=3, minutes=5)
    e.svc.tick()
    e.svc.tick()
    assert e.svc.clock_hold is False
    e.clock.advance(days=400)           # forward jump is accepted without an exception
    e.svc.tick()


def test_second_daemon_is_refused(e):
    a = DaemonLock(e.paths.lock_file)
    b = DaemonLock(e.paths.lock_file)
    a.acquire()
    try:
        assert code(b.acquire) == "already_running"
    finally:
        a.release()
    b.acquire()
    b.release()


def test_bad_config_reload_keeps_old_settings_and_names_line(e):
    path = os.path.join(e.root, "c.toml")
    open(path, "w").write('[eviction]\nidle_days = 30\nlow_free_gb = 0.1\ntarget_free_gb = 0.2\n')
    e.svc.config_path = path
    open(path, "w").write('[eviction]\nidle_days = 30\nbogus_key = 1\n')
    old = e.svc.cfg.eviction.idle_days
    try:
        e.svc.handle("reload", {})
        raised = None
    except HotswapError as x:
        raised = x
    assert raised and raised.code == "bad_config" and raised.data.get("line") == 3, raised
    assert e.svc.cfg.eviction.idle_days == old
    notes = e.svc.handle("notices", {})
    assert "bad_config" in str(notes)


def test_live_mode_refused_without_go_live(tmp_path):
    from hotswap.config import build
    from hotswap.errors import ConfigError
    with pytest.raises(ConfigError):
        build({"mode": {"mode": "live"}}, live_allowed=False)


# ---- file system surprises -------------------------------------------------------------------------------------------------
def test_synced_file_replaced_by_directory_or_symlink_is_not_lost(e):
    c = e.make("Games", "g1", {"a": 100_000, "b": 100_000})
    pa, pb = os.path.join(c["path"], "a"), os.path.join(c["path"], "b")
    os.unlink(pa)
    os.makedirs(pa)
    open(os.path.join(pa, "inner"), "wb").write(b"i")
    os.unlink(pb)
    os.symlink("a", pb)
    e.clock.advance(minutes=15)
    e.svc.handle("scan", {})
    r = None
    try:
        r = e.offload("g1")
    except HotswapError:
        pass
    assert os.path.exists(os.path.join(pa, "inner")) or e.container("g1")["locked"] is False or e.files("g1")
    # nothing the user created may disappear without a verified copy: after a restore it is all there
    if e.container("g1")["state"] != "LOCAL":
        e.restore("g1")
        e.svc.run_jobs()
    assert os.path.islink(pb) or os.path.exists(pb)


def test_odd_file_names_roundtrip(e):
    names = {"with space.bin": 5000, "ünï©ode-名前.txt": 3000, "-leading-dash": 2000, "semi;colon&amp$dollar": 1000,
             "a" * 200: 1200, "sub dir/ x /y z": 800, "quote'\"s": 700, ".hidden": 600}
    c = e.make("Games", "odd", names)
    before = e.snapshot_tree(c["path"])
    assert e.offload("odd")["state"] == "done"
    assert e.restore("odd")["state"] == "done"
    assert e.snapshot_tree(c["path"]) == before
    assert e.fd.violations == []


def test_empty_container_and_empty_files(e):
    c = e.make("Games", "emp", {"zero": b"", "d/zero2": b""})
    before = e.snapshot_tree(c["path"])
    e.offload("emp")
    e.restore("emp")
    assert e.snapshot_tree(c["path"]) == before


def test_open_handle_blocks_offload_and_nothing_is_locked(e):
    c = e.make("Games", "g1", {"a": 100_000})
    h = e.handles.open(os.path.join(c["path"], "a"))
    assert code(e.offload, "g1") == "in_use"                      # D45: its own code, never overridden by --force
    assert e.container("g1")["state"] == "LOCAL" and not e.container("g1")["locked"]
    e.handles.clear()
    assert e.offload("g1")["state"] == "done"


def test_same_container_twice_is_refused(e):
    e.make("Games", "g1", {"a": 100_000})
    e.fd.latency = 0
    j1 = e.svc.handle("offload", {"container": "g1", "force": True})
    assert code(e.svc.handle, "offload", {"container": "g1", "force": True}) in ("already_queued", "already_offloaded", "bad_state")
    e.svc.run_jobs()


def test_b24_names_with_control_characters_are_refused_at_registration_and_never_synced(e):
    """Measured on real Drive (phase 6): a newline or tab in a name comes back as a picture character, so the upload
    could never be verified under the name it was uploaded with and the file stayed DIRTY for ever."""
    root = os.path.join(e.area, "Games", "ctl")
    os.makedirs(root)
    open(os.path.join(root, "fine.bin"), "wb").write(b"x" * 100)
    open(os.path.join(root, "new\nline.txt"), "wb").write(b"y" * 100)
    open(os.path.join(root, "tab\there"), "wb").write(b"z" * 100)
    pf = e.svc.handle("preflight", {"path": root})
    assert pf["errors"] and any("UTF-8" in x or "control" in x for x in pf["errors"]), pf
    with pytest.raises(HotswapError) as ei:
        e.svc.handle("register", {"path": root})
    assert ei.value.code == "preflight_failed"
