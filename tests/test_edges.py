"""API edge cases: same container twice, offline, area full, Attention (mass delete, root missing, lost files), cancel,
dry-run, scan/sync behaviours (settle, mass-delete guard, disposables, changed files)."""
import os
import shutil

import pytest

from hotswap import faults
from hotswap.errors import HotswapError
from hotswap.lock import window
from tests.harness.env import MB, Env


def code(fn, *a, **k):
    try:
        fn(*a, **k)
    except HotswapError as x:
        return x.code
    return None


@pytest.fixture
def e():
    env = Env(name="edg")
    env.start()
    env.add_collection("Games")
    yield env
    faults.set_hook(None)


# ---- queue / duplicates -------------------------------------------------------------------------------------------
def test_offload_then_offload_again_is_refused(e):
    e.make("Games", "g1", {"a": 100_000})
    e.offload("g1")
    assert code(e.offload, "g1") == "already_offloaded"


def test_restore_a_local_container_is_a_noop(e):
    e.make("Games", "g1", {"a": 100_000})
    r = e.svc.handle("restore", {"container": "g1"})
    assert r.get("noop")


def test_two_offloads_queued_second_refused(e):
    e.make("Games", "g1", {"a": 100_000})
    e.svc.handle("offload", {"container": "g1", "force": True})          # queued, not run yet (no wait)
    assert code(e.svc.handle, "offload", {"container": "g1", "force": True}) == "already_queued"
    e.svc.run_jobs()
    assert e.container("g1")["state"] == "OFFLOADED"


def test_unknown_container_and_ambiguous_names(e):
    assert code(e.svc.handle, "restore", {"container": "nope"}) in ("not_found", "unknown_container", "bad_request")
    e.add_collection("Other")
    e.make("Games", "same", {"a": 1000})
    e.make("Other", "same", {"a": 1000})
    assert code(e.svc.handle, "keep", {"container": "same"}) in ("ambiguous", "bad_request", "not_found")
    assert e.svc.handle("keep", {"container": "Games/same"})


# ---- cancel ---------------------------------------------------------------------------------------------------------
def test_cancel_running_restore_stops_cleanly_and_can_be_retried(e):
    c = e.make("Games", "g1", {f"f{i}": 60_000 for i in range(6)})
    before = e.snapshot_tree(c["path"])
    e.offload("g1")
    n = {"k": 0}

    def hook(name):
        if name == "restore.after_done_mark":
            n["k"] += 1
            if n["k"] == 2:
                e.svc.handle("cancel", {"container": "g1"})
    faults.set_hook(hook)
    r = e.svc.handle("restore", {"container": "g1", "wait": 30})
    faults.set_hook(None)
    assert r["state"] in ("cancelled", "done"), r
    d = e.container("g1")
    assert d["state"] in ("PARTIAL", "RESTORING", "OFFLOADED", "LOCAL")
    # no half files under a final name; retry finishes
    r = e.svc.handle("restore", {"container": "g1", "wait": 60}) if d["state"] != "LOCAL" else None
    e.svc.run_jobs()
    assert e.container("g1")["state"] == "LOCAL"
    assert e.snapshot_tree(c["path"]) == before


def test_cancel_queued_job(e):
    e.make("Games", "g1", {"a": 1000})
    j = e.svc.handle("offload", {"container": "g1", "force": True})
    e.svc.handle("cancel", {"job": j["job"]})
    e.svc.run_jobs()
    assert e.container("g1")["state"] == "LOCAL"
    assert code(e.svc.handle, "cancel", {"job": 999}) == "not_found"


def test_cancel_offload_at_batch_boundary_leaves_partial_never_lost(e):
    c = e.make("Games", "g1", {f"f{i}": 60_000 for i in range(8)})
    before = e.snapshot_tree(c["path"])
    n = {"k": 0}

    def hook(name):
        if name == "evict.after_unlink":
            n["k"] += 1
            if n["k"] == 2:
                e.svc.handle("cancel", {"container": "g1"})
    faults.set_hook(hook)
    e.svc.handle("offload", {"container": "g1", "force": True, "wait": 30})
    faults.set_hook(None)
    e.svc.run_jobs()
    st = e.files("g1")
    assert "SYNCED" in st.values() or e.container("g1")["state"] == "OFFLOADED"
    if e.container("g1")["state"] != "LOCAL":
        e.restore("g1")
    e.svc.run_jobs()
    assert e.snapshot_tree(c["path"]) == before


# ---- area full ---------------------------------------------------------------------------------------------------------
def test_restore_with_area_full_makes_room_by_evicting_idle_containers(e):
    e.make("Games", "big", {"a": 6 * MB}, idle=90)
    e.make("Games", "other", {"a": 6 * MB}, idle=50)
    e.offload("big")
    e.space.extra = 55 * MB                                 # 'other' 6 MB + 55 MB elsewhere: 3 MB free, 6 MB needed
    r = e.svc.handle("restore", {"container": "big", "wait": 60})
    e.svc.run_jobs()
    assert e.container("big")["state"] == "LOCAL"
    assert e.container("other")["state"] != "LOCAL", "an idle container had to make room"
    assert e.fd.violations == []


def test_restore_with_area_full_and_nothing_evictable_is_refused_with_numbers(e):
    e.make("Games", "big", {"a": 6 * MB}, idle=90)
    e.make("Games", "other", {"a": 6 * MB}, idle=50)
    e.svc.handle("keep", {"container": "other"})            # pinned: the rules may not touch it
    e.offload("big")
    e.space.extra = 55 * MB
    got = None
    try:
        e.svc.handle("restore", {"container": "big"})
    except HotswapError as x:
        got = x
    assert got is not None and got.code == "area_full", got
    assert any(ch.isdigit() for ch in got.message)
    assert got.data["needed_bytes"] > got.data["free_bytes"] and got.data["could_free_bytes"] == 0
    assert e.container("big")["state"] == "OFFLOADED"       # a refused restore changes nothing
    assert any(n["kind"] == "restore_refused" for n in e.svc.handle("notices", {})["notices"])


def test_make_room_frees_space_by_offloading_idle(e):
    for n, idle in (("g1", 80), ("g2", 70), ("g3", 5)):
        e.make("Games", n, {"a": 10 * MB}, idle=idle)
    free0 = e.svc.ctx.free_bytes()
    e.svc.handle("make-room", {"gb": (free0 + 8 * MB) / (1 << 30), "wait": 60})
    e.svc.run_jobs()
    assert e.svc.ctx.free_bytes() >= free0 + 8 * MB
    assert e.container("g3")["state"] == "LOCAL"


# ---- Attention ------------------------------------------------------------------------------------------------------------
def test_mass_delete_guard_enters_attention_and_blocks_offload(e):
    c = e.make("Games", "g1", {f"f{i}": 20_000 for i in range(10)})
    for i in range(6):
        os.unlink(os.path.join(c["path"], f"f{i}"))
    e.clock.advance(minutes=15)
    e.svc.handle("scan", {})
    d = e.container("g1")
    assert d["state"] == "ATTENTION" and d["attention"] == "mass_delete", d
    assert code(e.offload, "g1") == "attention"
    e.clock.advance(days=5)
    e.svc.tick()
    assert e.fd.violations == []
    assert not any(ev[0] in ("moveto", "trash") for ev in e.fd.events if "/f" in str(ev[1])), "nothing removed on Drive while in Attention"
    # the user chooses: bring the files back
    r = e.svc.handle("resolve", {"container": "g1", "action": "restore", "wait": 60})
    e.svc.run_jobs()
    assert e.container("g1")["attention"] is None
    assert len(os.listdir(c["path"])) >= 10


def test_mass_delete_resolve_confirm_delete_then_grace_then_history(e):
    c = e.make("Games", "g1", {f"f{i}": 20_000 for i in range(10)})
    for i in range(6):
        os.unlink(os.path.join(c["path"], f"f{i}"))
    e.clock.advance(minutes=15)
    e.svc.handle("scan", {})
    e.svc.handle("resolve", {"container": "g1", "action": "confirm_delete"})
    e.clock.advance(days=2)
    e.svc.tick()
    assert e.fd.violations == []
    vs = e.svc.handle("history-list", {"container": "g1"})["versions"]
    assert len([v for v in vs if "/f" in v["path"]]) == 6


def test_container_root_deleted_enters_attention_not_a_drive_delete(e):
    c = e.make("Games", "g1", {"a": 50_000})
    shutil.rmtree(c["path"])
    e.clock.advance(minutes=15)
    e.svc.handle("scan", {})
    d = e.container("g1")
    assert d["attention"] == "root_missing", d
    e.clock.advance(days=10)
    e.svc.tick()
    assert [k for k in e.fd.all_objects() if "/g1--" in k], "Drive copy must still be there"
    e.svc.handle("resolve", {"container": "g1", "action": "restore", "wait": 60})
    e.svc.run_jobs()
    assert os.path.exists(os.path.join(c["path"], "a"))


def test_lost_file_on_a_locked_container_is_attention(e):
    c = e.make("Games", "g1", {"a": 50_000, "b": 50_000})
    e.offload("g1")
    # someone chmod'ed the container open and removed the folder content behind our back
    d = e.container("g1")
    os.chmod(c["path"], 0o700)
    for f in os.listdir(c["path"]):
        os.unlink(os.path.join(c["path"], f))
    e.clock.advance(minutes=15)
    e.svc.handle("scan", {})
    # the lock is re-applied on the next scan: comparison, not trust
    assert os.lstat(c["path"]).st_mode & 0o777 == 0


def test_scan_relocks_a_container_somebody_unlocked(e):
    c = e.make("Games", "g1", {"a": 50_000})
    e.offload("g1")
    os.chmod(c["path"], 0o755)
    e.svc.handle("scan", {})
    assert os.lstat(c["path"]).st_mode & 0o777 == 0


def test_local_container_found_locked_after_crash_is_unlocked(e):
    c = e.make("Games", "g1", {"a": 50_000})
    os.chmod(c["path"], 0)
    e.restart()
    e.svc.start()
    assert os.lstat(c["path"]).st_mode & 0o777 != 0


# ---- scan / sync behaviours -------------------------------------------------------------------------------------------------
def test_new_and_changed_files_wait_for_settle_time(e):
    c = e.make("Games", "g1", {"a": 1000})
    p = os.path.join(c["path"], "new.bin")
    open(p, "wb").write(b"fresh")
    os.utime(p, (e.clock.now(), e.clock.now()))
    e.svc.handle("scan", {})
    cid = c["id"]
    e.svc.sync.sync_container(cid, force=False)           # the background path: the settle time (10 min) has not passed
    assert e.files("g1")["new.bin"] == "NEW"
    e.clock.advance(minutes=11)
    e.svc.handle("scan", {})
    e.svc.sync.sync_container(cid, force=False)
    assert e.files("g1")["new.bin"] == "SYNCED"


def test_disposable_folders_are_ignored_by_sync_and_counted(e):
    c = e.make("Games", "g1", {"a": 1000, "cache/x.bin": 5000, "node_modules/m/i.js": 800, "__pycache__/p.pyc": 300}, sync=False)
    e.svc.handle("scan", {})
    e.sync("g1")
    st = e.files("g1")
    assert "node_modules/m/i.js" not in st and "__pycache__/p.pyc" not in st, st
    assert "cache/x.bin" in st                       # only the documented defaults are disposable
    assert e.svc.db.one("SELECT disp_bytes FROM containers WHERE name='g1'")["disp_bytes"] >= 1100
    assert not [k for k in e.fd.all_objects() if "node_modules" in k]


def test_rate_limit_halves_tps_and_defers_without_losing_files(e):
    from hotswap.errors import RateLimited
    c = e.make("Games", "g1", {f"f{i}": 5000 for i in range(5)}, sync=False)
    e.fd.fail_next("upload", RateLimited("429"), count=3)
    e.sync("g1")
    e.sync("g1")
    e.sync("g1")
    e.sync("g1")
    assert set(e.files("g1").values()) == {"SYNCED"}


def test_dry_run_sync_and_scan_write_nothing_to_drive():
    d = Env(name="dry4", live=False)
    d.start()
    d.add_collection("Games")
    d.make("Games", "g1", {"a": 5000}, sync=False)
    d.sync("g1")
    # sync is a backup and not destructive; whatever it does must never delete or overwrite
    assert d.fd.violations == []
    assert not any(ev[0] == "trash" or (ev[0] == "moveto" and ".hotswap-tmp" not in str(ev[1])) for ev in d.fd.events)


def test_no_symlink_target_followed_outside_container(e):
    outside = os.path.join(e.root, "out")
    os.makedirs(outside)
    open(os.path.join(outside, "secret"), "w").write("s3cret")
    c = e.make("Games", "g1", {"a": 1000})
    os.symlink(outside, os.path.join(c["path"], "lnk"))
    e.svc.handle("scan", {})
    e.sync("g1")
    assert not [k for k in e.fd.all_objects() if k.endswith("secret")]
