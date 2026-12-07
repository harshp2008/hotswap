"""Integrity campaign, Stage 4: concurrency.

Edits while a sync, an offload or a restore runs; a second daemon or a second job for the same container; a daemon
killed during a revoke; a container renamed or moved during an offload; the area replaced by another partition in the
middle of an offload. Throwaway areas only (fake Drive, or the real daemon on a local folder).

Covered elsewhere and not repeated here (named in docs/REPORT-integrity-campaign.md):
  edits during a sync             tests/test_faults.py::test_file_changes_during_upload_stays_dirty_then_syncs,
                                  tests/test_batching.py::test_a_file_that_changes_during_the_batch_stays_unsynced
  edits while hashed before delete tests/test_integrity_faults.py::test_a_file_that_changes_while_it_is_hashed_...
  revoke during an offload        tests/test_golive.py::test_revoke_during_a_running_offload_stops_the_deletes
  rename while the daemon is down tests/test_review_adversarial.py::test_recovery_follows_a_rename_made_while_...
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import time

import pytest

from hotswap import faults
from hotswap.area import MARKER
from hotswap.errors import Refused
from hotswap.lock import is_locked, window
from tests.harness.env import Env
from tests.test_daemon_process import ROOT, cli, daemon  # noqa: F401  (the real-daemon fixture)

FILES = {"a.bin": 30_000, "b.bin": 3000, "data/c.pak": 20_000, "data/d.txt": b"hello\n"}


def new_env(name="cc", **kw):
    e = Env(name=name, **kw)
    e.start()
    e.add_collection("Games")
    return e


class _Null:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def opened(path):
    return window(path) if is_locked(path) else _Null()


def tree(e, root):
    with opened(root):
        return e.snapshot_tree(root)


def on_drive(e, data: bytes) -> bool:
    return any(e.fd.peek(k) == data for k in e.fd.all_objects())


# ---- a second daemon ------------------------------------------------------------------------------------------------
def test_b59_a_second_daemon_on_the_same_database_is_refused_whatever_its_runtime_dir(daemon):  # noqa: F811
    """Before: the one-daemon lock lived in $XDG_RUNTIME_DIR only. A second daemon started with another runtime dir
    (a systemd unit and a login shell of another session, or `lock_file` set differently) ran on the SAME database
    and area: two workers could offload and restore the same container at once."""
    cfg2 = os.path.join(daemon["base"], "config2.toml")
    sock2 = os.path.join(daemon["base"], "h2.sock")
    text = open(daemon["cfg"]).read().replace(daemon["sock"], sock2).replace(
        f'lock_file = "{daemon["base"]}/d.lock"', f'lock_file = "{daemon["base"]}/other-runtime/d.lock"')
    open(cfg2, "w").write(text)
    p = subprocess.Popen([sys.executable, "-m", "hotswap.daemon", "--config", cfg2], cwd=ROOT, env=daemon["env"],
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        rc = p.wait(15)
    except subprocess.TimeoutExpired:
        rc = None
    out = ""
    if rc is None:
        p.kill()
        p.wait(10)
    out = p.stdout.read() if p.stdout else ""
    assert rc is not None and rc != 0, f"a second daemon kept running on the same database: {out[-500:]}"
    assert "already running" in out, out[-500:]
    assert not os.path.exists(sock2)
    assert cli(daemon["sock"], "status")["result"]["daemon_state"] == "READY"   # the first one is unharmed


def test_a_second_job_for_the_same_container_is_refused_while_one_is_queued():
    e = new_env()
    c = e.make("Games", "g1", FILES)
    r = e.svc.handle("offload", {"container": c["id"], "force": True, "wait": 0})
    assert r.get("job")
    for op, args in (("offload", {"force": True}), ("restore", {}), ("unregister", {})):
        with pytest.raises(Refused) as x:
            e.svc.handle(op, {"container": c["id"], "wait": 0, **args})
        assert x.value.code in ("already_queued", "busy", "bad_state"), (op, x.value.code)
    e.svc.run_jobs()
    assert e.container(c["id"])["state"] == "OFFLOADED"


# ---- edits while an offload or a restore runs -----------------------------------------------------------------------------
def test_an_edit_after_the_full_verify_keeps_the_new_bytes_and_offloads_nothing_stale():
    """A program that held a file open from before the lock (and was missed) writes between the verify of every file
    and the deletes: the per-file check before the unlink sees the change and keeps the file."""
    e = new_env()
    c = e.make("Games", "g1", FILES)
    p = os.path.join(c["path"], "a.bin")

    def hook(name):
        if name == "evict.after_verify_all":
            with window(c["path"]):
                with open(p, "r+b") as fh:
                    fh.write(b"EDITED")
    faults.set_hook(hook)
    try:
        e.offload(c["id"])
    finally:
        faults.set_hook(None)
    with opened(c["path"]):
        assert open(p, "rb").read(6) == b"EDITED", "the edited file is kept locally"
    assert e.files(c["id"])["a.bin"] == "DIRTY", e.files(c["id"])
    # a locked (PARTIAL) container is not scanned or synced (B19): the edit is local-only and flagged DIRTY until the
    # folder is open again; it is never an offload candidate meanwhile
    e.restore(c["id"])
    e.svc.handle("scan", {})
    e.sync(c["id"])
    assert e.files(c["id"])["a.bin"] == "SYNCED", e.files(c["id"])
    with opened(c["path"]):
        new = open(p, "rb").read()
    assert on_drive(e, new), "the edit reaches Drive at the next sync"


def test_a_file_written_into_the_folder_during_a_restore_is_never_overwritten():
    """The owner opens the restoring folder (chmod) and saves a file where the restore is about to put one: the
    restore must keep the user's bytes, and the Drive copy stays on Drive (or is kept aside), never lost."""
    e = new_env()
    c = e.make("Games", "g1", FILES)
    want = tree(e, c["path"])
    with opened(c["path"]):
        drive_bytes = open(os.path.join(c["path"], "b.bin"), "rb").read()
    e.offload(c["id"])
    p = os.path.join(c["path"], "b.bin")

    def hook(name):
        if name == "restore.after_verify" and not os.path.exists(p + ".user"):
            with window(c["path"]):
                with open(p, "wb") as fh:
                    fh.write(b"USER SAVED THIS")
                open(p + ".user", "w").close()
    faults.set_hook(hook)
    try:
        e.restore(c["id"])
    finally:
        faults.set_hook(None)
    for _ in range(3):
        if e.container(c["id"])["state"] == "LOCAL":
            break
        e.clock.advance(minutes=5)
        e.restore(c["id"])
    with opened(c["path"]):
        assert open(p, "rb").read() == b"USER SAVED THIS", "the user's file was overwritten"
        kept = [os.path.join(dp, f) for dp, _d, fs in os.walk(c["path"]) for f in fs if "hotswap-kept" in dp + f]
        assert on_drive(e, drive_bytes) or any(open(k, "rb").read() == drive_bytes for k in kept)
        for rel in want:
            if rel != "b.bin":
                assert os.path.exists(os.path.join(c["path"], rel)), rel


# ---- rename / move during an offload -------------------------------------------------------------------------------------
@pytest.mark.parametrize("how", ["rename", "move_to_other_collection"])
def test_a_container_renamed_or_moved_during_an_offload_loses_nothing(how):
    e = new_env()
    e.svc.offload_engine.batch_files = 1               # one delete per batch: the event lands between two
    e.add_collection("Other")
    c = e.make("Games", "g1", FILES)
    want = tree(e, c["path"])
    dest = os.path.join(e.area, "Games", "g1-renamed") if how == "rename" else os.path.join(e.area, "Other", "g1")
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    moved = []

    def hook(name):
        if name == "evict.after_batch_done" and not moved:
            try:
                os.rename(c["path"], dest)
            except PermissionError:
                # a locked folder cannot change its parent (rename rewrites its ".." entry): the user opens it first
                os.chmod(c["path"], 0o755)
                os.rename(c["path"], dest)
            moved.append(dest)
    faults.set_hook(hook)
    try:
        try:
            e.offload(c["id"])
        except Exception:
            pass
    finally:
        faults.set_hook(None)
    assert moved
    assert not os.path.exists(c["path"]) or not os.listdir(c["path"]) if os.path.exists(c["path"]) else True
    e.clock.advance(minutes=20)
    e.svc.handle("scan", {})
    e.svc.recovery.run()
    row = e.svc.ctx.row(c["id"])
    assert os.path.realpath(row["path"]) == os.path.realpath(dest), (row["path"], dest)
    for _ in range(4):
        e.svc.run_jobs()
        if e.container(c["id"])["state"] == "LOCAL" and not is_locked(dest):
            break
        e.clock.advance(minutes=5)
        e.restore(c["id"])
    assert e.container(c["id"])["state"] == "LOCAL", e.container(c["id"])
    assert tree(e, dest) == want


# ---- the area replaced by another partition ---------------------------------------------------------------------------
def test_the_area_replaced_by_a_copy_mid_offload_deletes_nothing_on_it():
    """Unmounted and replaced by another partition (here: another folder at the same path with another area id and
    a byte-identical copy of the container) between two batches. The copy has other inode numbers, so the per-file
    check (size, mtime, inode) already refuses it; the B60 test below covers a replacement that keeps them."""
    e = new_env()
    e.svc.offload_engine.batch_files = 1               # one delete per batch: the event lands between two
    c = e.make("Games", "g1", FILES)
    want = tree(e, c["path"])
    aside = e.area + ".orig"
    swapped = []

    def hook(name):
        if name == "evict.after_batch_done" and not swapped:
            os.rename(e.area, aside)                        # "unmount"
            g = os.path.join(aside, "Games", "g1")
            os.chmod(g, 0o700)                              # (only to copy it: the copy is what the other disk holds)
            shutil.copytree(aside, e.area, symlinks=True)   # "another partition" with the same layout and bytes
            os.chmod(g, 0)
            os.chmod(os.path.join(e.area, "Games", "g1"), 0o755)
            with open(os.path.join(e.area, MARKER), "w") as fh:
                fh.write("otherarea9\n")
            swapped.append(1)
    faults.set_hook(hook)
    try:
        try:
            e.offload(c["id"])
        except Exception:
            pass
    finally:
        faults.set_hook(None)
    assert swapped
    other = os.path.join(e.area, "Games", "g1")
    with opened(other):
        left = e.snapshot_tree(other)
    before_swap_left = len(left)
    assert before_swap_left >= len(want) - 1, f"files were deleted on the other partition: {sorted(left)}"
    # the real area comes back: everything is restorable and nothing is lost
    os.chmod(other, 0o755) if is_locked(other) else None
    shutil.rmtree(e.area)
    os.rename(aside, e.area)
    e.svc.recovery.run()
    for _ in range(4):
        e.svc.run_jobs()
        if e.container(c["id"])["state"] == "LOCAL" and not is_locked(c["path"]):
            break
        e.clock.advance(minutes=5)
        e.restore(c["id"])
    assert tree(e, c["path"]) == want


def test_b60_an_area_whose_identity_changes_mid_offload_stops_before_the_next_delete():
    """Before: the area identity (mount point, UUID, label, .hotswap-area-id) was checked once, when the offload
    started. A partition swapped in between two batches that keeps sizes, times and inode numbers (a block-level
    clone, a snapshot mounted in its place) passed the per-file check, and the offload went on deleting on it. Here
    the identity file changes between two batches, the files stay as they are: no delete may follow."""
    e = new_env()
    e.svc.offload_engine.batch_files = 1
    c = e.make("Games", "g1", FILES)
    want = tree(e, c["path"])
    marker = os.path.join(e.area, MARKER)
    seen = []

    def hook(name):
        if name == "evict.after_batch_done" and not seen:
            seen.append(open(marker).read())
            with open(marker, "w") as fh:
                fh.write("otherarea9\n")
    faults.set_hook(hook)
    try:
        try:
            e.offload(c["id"])
        except Exception:
            pass
    finally:
        faults.set_hook(None)
    assert seen
    evicted = [r for r, s in e.files(c["id"]).items() if s == "EVICTED"]
    assert len(evicted) == 1, f"deleted after the area changed identity: {e.files(c['id'])}"
    with open(marker, "w") as fh:                          # the right area is back
        fh.write(seen[0])
    e.svc.recovery.run()
    for _ in range(4):
        e.svc.run_jobs()
        if e.container(c["id"])["state"] == "LOCAL" and not is_locked(c["path"]):
            break
        e.clock.advance(minutes=5)
        e.restore(c["id"])
    assert tree(e, c["path"]) == want


# ---- a daemon killed during a revoke ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("delay", [0.05, 0.3, 0.8])
def test_a_daemon_killed_right_after_a_revoke_comes_back_in_dry_run_with_nothing_lost(delay):
    """Offload running, `go-live --revoke`, then kill -9 at once. The daemon must come back in dry-run (the revoke
    holds), with every file either on disk unchanged or EVICTED with its Drive copy (`verify` exit 0); going live
    again and restoring gives back the exact tree."""
    from hotswap import golive
    from hotswap.config import load_config
    from hotswap.db import Database
    from tests.harness import fidelity as F
    from tests.test_integrity_daemon_kill import cli as kcli, finish_and_check, kill, start, world
    w = world("rvk")
    try:
        req = subprocess.Popen([sys.executable, "-m", "hotswap.cli", "--socket", w["sock"], "--json", "offload",
                                "hotswap-trial", "--force", "--trial"], cwd=ROOT,
                               env=dict(os.environ, PYTHONPATH=ROOT), stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL)
        time.sleep(delay)
        rc, out = kcli(w, "go-live", "--revoke")
        assert rc == 0, out
        kill(w)
        req.wait(30)
        st = start(w)
        assert st["result"]["mode"] == "dry-run", st
        rc, out = kcli(w, "verify", "hotswap-trial")
        assert rc == 0, out
        # no file is lost: present and identical, or absent and verified on Drive (verify above)
        now = F.manifest(w["root"])
        for rel, m in now.items():
            if rel in w["before"]:
                assert m == w["before"][rel], (rel, m, w["before"][rel])
        # going live again: write the record as go-live would, then restore everything
        kcli(w, "stop")
        if w["proc"].poll() is None:
            w["proc"].send_signal(signal.SIGTERM)
            w["proc"].wait(10)
        txt = open(w["cfg"]).read()
        open(w["cfg"], "w").write(txt.replace('mode = "dry-run"', 'mode = "live"'))
        db = Database(os.path.join(w["base"], "st", "state.db"))
        db.set_json(golive.RECORD_KEY, golive.make_record(load_config(w["cfg"], live_allowed=True), time.time()))
        db.close()
        try:
            os.unlink(w["sock"])
        except FileNotFoundError:
            pass
        assert start(w)["result"]["mode"] == "live"
        finish_and_check(w)
    finally:
        if w.get("proc") and w["proc"].poll() is None:
            w["proc"].send_signal(signal.SIGTERM)
            w["proc"].wait(10)


def _dump(x):
    return json.dumps(x, indent=1, default=str)[:2000]
