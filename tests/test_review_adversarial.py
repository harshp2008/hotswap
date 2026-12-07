"""Independent review: try to break every path that can delete, overwrite or lock data.

Each test states the invariant it attacks. All of them go through the real Service entry points (`svc.handle`,
the job queue, recovery in a fresh process) - never through mocks of internal interfaces (the B6 lesson).
"""
import os
import threading

import pytest

from hotswap import faults
from hotswap.errors import HotswapError
from tests.harness.env import Env
from tests.test_crash import child


def code(fn, *a, **k):
    try:
        fn(*a, **k)
    except HotswapError as x:
        return x.code
    return None


def read(p):
    with open(p, "rb") as fh:
        return fh.read()


def write(p, data: bytes):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as fh:
        fh.write(data)


def drive_obj(e, cid, rel):
    return f"{e.area_id}/{e.svc.ctx.row(cid)['drive_path']}/{rel}"


@pytest.fixture
def e():
    env = Env(name="adv")
    env.start()
    env.add_collection("Games")
    return env


# ---- offload: "a local file is deleted only when it is the verified file inside the container" -----------------------

def test_offload_never_deletes_through_a_folder_swapped_for_a_symlink(e):
    """Invariant: offload unlinks only files inside the container. Attack: after the last scan the user moves a
    sub-folder out of the area and leaves a symlink in its place (rename keeps inode, size and mtime)."""
    c = e.make("Games", "g1", {"sub/a.bin": 3000, "sub/b.bin": 2500, "top.bin": 2000})
    outside = os.path.join(e.root, "outside-sub")
    os.rename(os.path.join(c["path"], "sub"), outside)
    os.symlink(outside, os.path.join(c["path"], "sub"))
    before = {n: read(os.path.join(outside, n)) for n in os.listdir(outside)}
    e.offload("g1")
    assert {n: read(os.path.join(outside, n)) for n in os.listdir(outside)} == before, "a file outside the area was deleted"


def test_offload_never_unlinks_a_symlink_outside_the_container(e):
    c = e.make("Games", "g1", {"d/link": ("link", "target-x"), "d/f.bin": 1000, "z.bin": 3000})
    outside = os.path.join(e.root, "outside-d")
    os.rename(os.path.join(c["path"], "d"), outside)
    os.symlink(outside, os.path.join(c["path"], "d"))
    e.offload("g1")
    assert os.path.islink(os.path.join(outside, "link")) and os.path.exists(os.path.join(outside, "f.bin"))


# ---- restore: "a restore never overwrites a file it did not verify, and never writes outside the container" ----------

def _mass_delete(e, c, rels):
    for r in rels:
        os.unlink(os.path.join(c["path"], r))
    e.svc.handle("scan", {})
    assert e.container(c["id"])["attention"] == "mass_delete"


def test_resolve_restore_never_overwrites_a_file_the_user_recreated(e):
    c = e.make("Games", "g1", {"a.txt": b"OLD-A" * 100, "b.txt": b"OLD-B" * 100, "c.bin": 3000, "d.bin": 3000})
    _mass_delete(e, c, ["a.txt", "b.txt"])
    write(os.path.join(c["path"], "a.txt"), b"MY NEW WORK, NOT ON DRIVE")     # recreated before the next scan
    e.svc.handle("resolve", {"container": c["id"], "action": "restore", "wait": 60})
    assert read(os.path.join(c["path"], "a.txt")) == b"MY NEW WORK, NOT ON DRIVE"
    assert read(os.path.join(c["path"], "b.txt")) == b"OLD-B" * 100
    assert e.files(c["id"])["a.txt"] in ("DIRTY", "NEW")                       # the user's version will be uploaded


def test_restore_never_writes_through_a_symlinked_folder(e):
    c = e.make("Games", "g1", {"saves/s1.dat": b"DRIVE-COPY" * 50, "x.bin": 2000, "y.bin": 2000, "z.bin": 2000})
    _mass_delete(e, c, ["saves/s1.dat", "x.bin"])
    outside = os.path.join(e.root, "my-saves")
    os.rename(os.path.join(c["path"], "saves"), outside)
    write(os.path.join(outside, "s1.dat"), b"PRECIOUS LOCAL SAVE")
    os.symlink(outside, os.path.join(c["path"], "saves"))
    e.svc.handle("resolve", {"container": c["id"], "action": "restore", "wait": 60})
    assert read(os.path.join(outside, "s1.dat")) == b"PRECIOUS LOCAL SAVE", "restore wrote outside the container"
    assert read(os.path.join(c["path"], "x.bin")) and e.fd.violations == []


def test_restore_never_chmods_outside_through_a_symlinked_dir(e):
    c = e.make("Games", "g1", {"d/f.bin": 2000, "x.bin": 2000})
    outside = os.path.join(e.root, "outside-mode")
    os.makedirs(outside)
    os.chmod(outside, 0o750)
    assert e.offload("g1")["state"] == "done"
    root = c["path"]
    os.chmod(root, 0o700)                         # someone opens the lock by hand and swaps d/ for a symlink
    if os.path.isdir(os.path.join(root, "d")):
        os.rmdir(os.path.join(root, "d"))
    os.symlink(outside, os.path.join(root, "d"))
    os.chmod(root, 0)
    e.restore("g1")
    assert (os.lstat(outside).st_mode & 0o777) == 0o750
    assert not os.path.exists(os.path.join(outside, "f.bin"))


# ---- two jobs on one container / name vs id ---------------------------------------------------------------------------

def test_unregister_is_refused_while_an_offload_is_queued(e):
    """Attack: queue an offload, unmark the container with 'delete from Drive' before the worker runs the job."""
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 3000})
    before = e.snapshot_tree(c["path"])
    e.svc.handle("offload", {"container": "g1", "force": True})                 # queued, not run yet
    code(e.svc.handle, "unregister", {"container": "g1", "delete_from_drive": True})
    e.svc.run_jobs()
    if not e.svc.ctx.row(c["id"])["managed"]:
        assert e.snapshot_tree(c["path"]) == {k: v for k, v in before.items() if k != ".hotswap-id"}, \
            "an unmanaged container lost local files"
    else:
        assert e.container(c["id"])["state"] in ("OFFLOADED", "PARTIAL", "LOCAL")


def test_queued_offload_does_not_run_after_the_container_was_pinned(e):
    c = e.make("Games", "g1", {"a.bin": 3000})
    e.svc.handle("offload", {"container": "g1", "force": True})
    e.svc.handle("keep", {"container": "g1"})
    e.svc.run_jobs()
    assert os.path.exists(os.path.join(c["path"], "a.bin")), "a pinned container was offloaded by a stale job"


def test_history_restore_refused_while_a_transfer_is_queued(e):
    c = e.make("Games", "g1", {"a": b"V1" * 500, "b.bin": 3000})
    write(os.path.join(c["path"], "a"), b"V2" * 600)
    e.svc.handle("scan", {})
    e.sync("g1")
    e.svc.handle("offload", {"container": "g1", "force": True})                 # queued
    assert code(e.svc.handle, "history-restore", {"container": "g1", "path": "a", "replace_local": True}) in ("busy", "already_queued")


def test_scan_does_not_attach_an_old_identity_to_a_new_folder_with_the_same_name(e):
    """Trusting a name: the user renames a container and a new folder with the old name appears (a reinstall)."""
    c = e.make("Games", "g1", {"a.bin": b"ORIGINAL" * 300, "b.bin": 3000})
    moved = os.path.join(e.area, "Games", "g1-old")
    os.rename(c["path"], moved)
    write(os.path.join(c["path"], "a.bin"), b"FRESH INSTALL" * 300)
    write(os.path.join(c["path"], "b.bin"), b"y" * 3000)
    e.clock.advance(minutes=30)
    e.svc.tick(force_scan=True)
    assert e.svc.ctx.row(c["id"])["path"] == moved, "the container identity stayed on the new folder"
    e.sync()
    assert e.fd.peek(drive_obj(e, c["id"], "a.bin")) == b"ORIGINAL" * 300


def test_recovery_follows_a_rename_made_while_the_daemon_was_down(e):
    c = e.make("Games", "g1", {"a.bin": 200_000, "b.bin": 150_000, "c.bin": 90_000})
    e.save_meta()
    r = child(e, "offload", "g1", {}, crash="evict.after_evicting_marks#1")
    assert r.returncode != 0
    moved = os.path.join(e.area, "Games", "g1-renamed")
    os.rename(c["path"], moved)                                                 # renaming a locked folder is allowed
    e.restart()
    e.start()
    e.svc.run_jobs()
    row = e.svc.ctx.row(c["id"])
    assert row["path"] == moved
    os.chmod(moved, 0o700)
    try:
        for rel, st in e.files(c["id"]).items():
            if st == "EVICTED":
                assert not os.path.exists(os.path.join(moved, rel)), f"{rel} is marked EVICTED but still on disk"
    finally:
        if row["locked"]:
            os.chmod(moved, 0)


# ---- Drive history: purge vs history-restore -------------------------------------------------------------------------

def test_purge_racing_history_restore_never_leaves_the_live_path_empty(e):
    c = e.make("Games", "g1", {"a": b"V1" * 500})
    p = os.path.join(c["path"], "a")
    for v in (b"V2" * 600, b"V3" * 700):
        write(p, v)
        e.svc.handle("scan", {})
        e.sync("g1")
        e.clock.advance(days=40)
    v1 = e.svc.handle("history-list", {"container": "g1", "path": "a"})["versions"][0]["version"]
    live = drive_obj(e, c["id"], "a")
    go, trashed = threading.Event(), threading.Event()
    real_trash = e.fd.trash

    def slow_trash(path):
        if f"/{v1}/" in path:
            go.wait(3)                     # purge computed its list; let the history-restore start now
        real_trash(path)
        trashed.set()

    def hook(name):
        if name == "history_restore.after_move":
            go.set()
            trashed.wait(3)

    e.fd.trash = slow_trash
    faults.set_hook(hook)
    out = {}
    try:
        t = threading.Thread(target=lambda: out.setdefault("purge", e.svc.ctx.store.purge()))
        t.start()
        try:
            out["restore"] = e.svc.handle("history-restore", {"container": "g1", "path": "a", "version": v1,
                                                               "replace_local": True})
        except HotswapError as x:
            out["restore_error"] = x.code
        t.join(10)
    finally:
        faults.set_hook(None)
        e.fd.trash = real_trash
    assert e.fd.exists(live), f"the live Drive object is gone: {out}"
    if "restore" in out:
        assert e.fd.peek(live) == b"V1" * 500


# ---- user-delete propagation ------------------------------------------------------------------------------------------

def test_user_delete_is_not_propagated_when_the_file_came_back(e):
    c = e.make("Games", "g1", {f"f{i}.bin": 1000 for i in range(10)})
    p = os.path.join(c["path"], "f0.bin")
    data = read(p)
    os.unlink(p)
    e.svc.tick(force_scan=True)
    assert e.files(c["id"])["f0.bin"] == "USER_DELETED"
    write(p, data + b"edited")                                                  # back before the next scan
    e.clock.advance(seconds=25 * 3600)
    e.svc._last_scan = e.clock.now()                                            # the propagation runs before a scan
    e.svc.tick()
    assert e.fd.exists(drive_obj(e, c["id"], "f0.bin")), "the Drive copy was removed while the file exists locally"


# ---- API argument validation ------------------------------------------------------------------------------------------

def test_like_wildcards_do_not_select_a_container(e):
    e.make("Games", "g1", {"a.bin": 1000})
    for ref in ("%", "_", "%%", "_%", "*"):
        assert code(e.svc.handle, "detail", {"container": ref}) == "not_found", ref


def test_container_names_with_odd_characters_resolve_exactly(e):
    names = ["100% done", "a_b", "-dash", "sp ace"]
    for n in names:
        e.make("Games", n, {"f.bin": 500})
    for n in names:
        assert e.svc.handle("detail", {"container": n})["container"]["name"] == n
        assert e.svc.handle("detail", {"container": f"Games/{n}"})["container"]["name"] == n
    # B37: a control character in the folder's own name is refused at registration (every Drive path contains it)
    os.makedirs(os.path.join(e.area, "Games", "new\nline"))
    assert code(e.svc.handle, "register", {"path": os.path.join(e.area, "Games", "new\nline")}) == "preflight_failed"


def test_collection_slash_name_does_not_reach_nested_paths(e):
    e.make("Games", "g1", {"sub/f.bin": 500, "x.bin": 500})
    assert code(e.svc.handle, "detail", {"container": "Games/g1/sub"}) == "not_found"
    assert code(e.svc.handle, "unregister", {"container": "Games/g1/sub"}) == "not_found"
    assert code(e.svc.handle, "register", {"path": os.path.join(e.area, "Games", "g1", "sub")}) == "preflight_failed"
    assert code(e.svc.handle, "register", {"path": os.path.join(e.area, "Games", "..", "..")}) == "preflight_failed"
    assert code(e.svc.handle, "register", {"path": os.path.join(e.area, "Games", "g1", "..", "..", "..")}) == "preflight_failed"


def test_history_restore_refuses_dot_dot_paths(e):
    a = e.make("Games", "g1", {"x": b"A" * 100})
    b = e.make("Games", "g2", {"y": b"B" * 100})
    other = e.svc.ctx.row(b["id"])["drive_path"].split("/", 1)[1]
    assert code(e.svc.handle, "history-restore", {"container": "g1", "path": f"../{other}/y", "replace_local": True}) == "bad_request"
    assert code(e.svc.handle, "history-restore", {"path": f"{e.svc.ctx.row(a['id'])['drive_path']}/../{other}/y"}) == "bad_request"


def test_rebuild_ignores_a_marker_that_is_not_a_container_id(e):
    e.make("Games", "g1", {"a.bin": 1000})
    evil = os.path.join(e.area, "Games", "evil")
    write(os.path.join(evil, "f.bin"), b"x" * 100)
    write(os.path.join(evil, ".hotswap-id"), b"../../escape\n")
    e.lose_database()
    e.start()
    e.svc.handle("rebuild", {})
    for r in e.svc.db.q("SELECT id, drive_path FROM containers"):
        assert ".." not in r["drive_path"] and "/" not in r["id"], dict(r)


# ---- B19: a file added or edited after the last scan must never be hidden inside a locked container -------------------
def _settle(e):
    e.svc.db.exec("UPDATE containers SET last_change_seen = last_change_seen - 7200 WHERE last_change_seen IS NOT NULL")
    e.clock.advance(minutes=11)


def test_b19_file_added_after_scan_is_synced_before_offload():
    e = Env(name="b19a")
    e.add_collection("Games")
    c = e.make("Games", "G", {"a.bin": 3000, "b.bin": 2000})
    write(os.path.join(c["path"], "late.bin"), b"added after the last scan")
    _settle(e)
    r = e.offload(c["id"])
    assert r["state"] == "done", r
    assert e.files(c["id"]).get("late.bin") == "EVICTED"
    assert e.fd.peek(drive_obj(e, c["id"], "late.bin")) == b"added after the last scan"
    e.restore(c["id"])
    assert read(os.path.join(c["path"], "late.bin")) == b"added after the last scan"
    e.svc.close()


def test_b19_file_created_between_sync_and_lock_cancels_the_offload():
    e = Env(name="b19b")
    e.add_collection("Games")
    c = e.make("Games", "G", {"a.bin": 3000, "b.bin": 2000})
    _settle(e)

    def hook(name):
        if name == "evict.plan_committed":
            write(os.path.join(c["path"], "race.bin"), b"created while the offload was being planned")

    faults.set_hook(hook)
    try:
        r = e.offload(c["id"])
    finally:
        faults.set_hook(None)
    assert r["result"]["refused"] == "new_files", r
    d = e.container(c["id"])
    assert d["state"] == "LOCAL" and os.lstat(c["path"]).st_mode & 0o777 != 0
    assert read(os.path.join(c["path"], "a.bin")) and read(os.path.join(c["path"], "race.bin"))
    _settle(e)
    r = e.offload(c["id"])                                    # next time it is scanned, synced, then offloaded
    assert r["state"] == "done", r
    assert e.fd.peek(drive_obj(e, c["id"], "race.bin")) == b"created while the offload was being planned"
    e.svc.close()


def test_b19_cleaner_never_locks_a_container_with_an_unscanned_edit():
    e = Env(name="b19c")
    e.add_collection("Games")
    c = e.make("Games", "G", {"a.bin": 3000, "b.bin": 2000})
    write(os.path.join(c["path"], "b.bin"), b"edited, not scanned yet")
    assert code(e.svc.offload_engine.offload, c["id"], ["a.bin"], who="auto", reason="test", rules="rule3") == "unsynced"
    assert e.container(c["id"])["state"] == "LOCAL" and e.files(c["id"])["b.bin"] == "DIRTY"
    assert os.lstat(c["path"]).st_mode & 0o777 != 0
    e.sync(c["id"])
    e.svc.offload_engine.offload(c["id"], ["a.bin"], who="auto", reason="test", rules="rule3")
    assert e.container(c["id"])["state"] == "PARTIAL"
    assert e.fd.peek(drive_obj(e, c["id"], "b.bin")) == b"edited, not scanned yet"
    e.svc.close()


# ---- B20: a propagated user deletion on a locked container must not come back as LOST ---------------------------------
@pytest.mark.parametrize("manifest_write_fails", [False, True])
def test_b20_user_delete_on_offloaded_container_is_not_lost_on_restore(manifest_write_fails):
    e = Env(name="b20")
    e.add_collection("Games")
    files = {f"f{i}.bin": 500 + i for i in range(9)}       # one deletion out of ten stays under the mass-delete guard
    c = e.make("Games", "G", {"a.bin": 3000, **files, "gone.bin": 1000})
    os.unlink(os.path.join(c["path"], "gone.bin"))
    _settle(e)
    r = e.offload(c["id"])
    assert r["state"] == "done", r
    assert e.container(c["id"])["state"] in ("PARTIAL", "OFFLOADED")   # PARTIAL while the deletion is pending
    e.clock.advance(seconds=25 * 3600)                      # past delete_grace_hours
    if manifest_write_fails:
        e.fd.fail_next("write", count=10, match="*.hotswap-manifest.json*")
    e.svc.tick(force_scan=True)
    e.fd._fail.clear()
    assert not e.fd.exists(drive_obj(e, c["id"], "gone.bin")), "the deletion was not propagated"
    r = e.restore(c["id"])
    d = e.container(c["id"])
    states = e.files(c["id"])
    assert "LOST" not in states.values() and "gone.bin" not in states, (r, states)
    assert d["state"] == "LOCAL" and not d.get("attention"), d
    assert os.lstat(c["path"]).st_mode & 0o777 != 0, "restored container left locked"
    assert read(os.path.join(c["path"], "a.bin")) and not os.path.exists(os.path.join(c["path"], "gone.bin"))
    e.svc.close()


# ---- B21: recovery must not mark a symlink of an interrupted offload DIRTY --------------------------------------------
def test_b21_recovery_keeps_a_present_symlink_synced():
    e = Env(name="b21")
    e.start()
    e.add_collection("Games")
    outside = os.path.join(e.root, "elsewhere")
    os.makedirs(outside)
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 2000, "link": ("link", outside)})
    e.save_meta()
    r = child(e, "offload", "g1", {}, crash="evict.after_evicting_marks#1")
    assert r.returncode == -9, r.stderr[-800:]
    e.restart()
    e.svc.start()
    e.svc.run_jobs()
    st = e.files("g1")
    assert st["link"] in ("SYNCED", "EVICTED"), st
    assert "DIRTY" not in st.values(), st
    e.svc.close()


# ---- B22: a crash inside the window must not leave a LOCAL container marked locked; restore never overwrites an edit ----
def test_b22_crash_inside_the_window_is_reopened_by_recovery():
    e = Env(name="b22a")
    e.start()
    e.add_collection("Games")
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 2000})
    mode0 = os.lstat(c["path"]).st_mode & 0o777
    e.save_meta()
    r = child(e, "offload", "g1", {}, crash="evict.before_unlink#1")      # killed while the window (0700) is open
    assert r.returncode == -9, r.stderr[-800:]
    e.restart()
    e.svc.start()
    e.svc.run_jobs()
    row = e.svc.ctx.row(c["id"])
    if row["state"] == "LOCAL":
        assert row["locked"] == 0, dict(row)
        assert os.lstat(c["path"]).st_mode & 0o777 == mode0
    e.svc.close()


def test_b22_restore_never_replaces_an_edited_file_with_the_old_drive_copy():
    e = Env(name="b22b")
    e.add_collection("Games")
    c = e.make("Games", "G", {"a.bin": 3000, "b.bin": 2000})
    e.svc.db.update("containers", "id", c["id"], locked=1, saved_mode=0o755)   # the state B22 left behind
    write(os.path.join(c["path"], "a.bin"), b"the user's newer edit")
    e.svc.handle("restore", {"container": c["id"], "wait": 60})
    e.svc.run_jobs()
    assert read(os.path.join(c["path"], "a.bin")) == b"the user's newer edit"
    assert e.files(c["id"])["a.bin"] == "DIRTY"
    e.svc.close()
