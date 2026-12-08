"""Integrity campaign, Stage 3: the fault matrix (fake Drive; throwaway areas only).

Each test injects one fault into one phase (sync/upload, verify, offload delete, restore download, restore placement,
history move, rebuild) and checks that the original bytes survive somewhere verified, or that the state is flagged and
repairable. Faults already covered elsewhere are listed in docs/REPORT-integrity-campaign.md with their test names.
"""
import errno
import os
import sqlite3

import pytest

from hotswap import faults
from hotswap.lock import is_locked, window
from tests.harness.env import Env


def new_env(name="flt", **kw):
    e = Env(name=name, **kw)
    e.start()
    e.add_collection("Games")
    return e


def tree(e, c):
    with window(c["path"]) if is_locked(c["path"]) else _Null():
        return e.snapshot_tree(c["path"])


class _Null:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def dpath(e, c, rel):
    return f"{e.area_id}/{e.svc.ctx.row(c['id'])['drive_path']}/{rel}"


# ---- B70 (open): a manifest replace killed, then the daemon is in dry-run ----------------------------------------------
def _killed_manifest_replace_then_dry_run():
    e = new_env()
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 3000, "c.bin": 3000})
    want = tree(e, c)
    e.svc.offload_engine.offload(c["id"], ["a.bin"], who="user", reason="t", rules="t")
    g = e.svc.ctx.row(c["id"])["generation"]
    e.svc.db.update("containers", "id", c["id"], generation=g + 1)
    _crash_child(e, "offload", c["id"], "manifest.after_history_move#1")
    e.restart(e.cfg.with_changes(mode={"mode": "dry-run"}))     # what `go-live --revoke` and a kill -9 leave
    e.start()
    return e, c, want


@pytest.mark.xfail(strict=True, reason="B70 open: dry-run refuses the manifest rewrite while its scratch object is on Drive")
def test_b70_the_manifest_is_whole_again_in_dry_run():
    """Found by the Stage 0 suite of clock-offset (the revoke and daemon-kill test, under load): `verify` reported the
    manifest MISSING and its scratch object EXTRA. B64's recovery writes the manifest again, but a leftover scratch
    object makes that write an overwrite, which the dry-run guard refuses."""
    e, c, _ = _killed_manifest_replace_then_dry_run()
    v = e.svc.handle("verify", {"container": c["id"]})["result"]
    assert v["ok"], v["counts"]


def test_b70_going_live_again_repairs_it_with_nothing_lost():
    e, c, want = _killed_manifest_replace_then_dry_run()
    e.restart(e.cfg)
    e.start()
    assert e.svc.handle("verify", {"container": c["id"]})["result"]["ok"]
    assert e.restore(c["id"])["state"] == "done" and tree(e, c) == want


def test_b70_go_live_refuses_the_state_and_removing_the_leftover_repairs_it():
    """The test above puts the go-live record there itself. The real command refuses while the manifest write is
    unfinished, so the runbook's repair is by hand: remove the scratch object, and dry-run may then ADD the manifest."""
    e, c, _ = _killed_manifest_replace_then_dry_run()

    def journal():
        return next(x for x in e.svc.handle("go-live", {"check": True})["checks"] if x["name"] == "journal")

    assert not journal()["ok"] and "unfinished Drive operation" in journal()["detail"]
    (leftover,) = [k for k in e.fd.all_objects() if k.endswith(".hotswap-manifest.json.hotswap-tmp")]
    e.fd.delete_raw(leftover)                                   # "Move to trash" in the Drive web page
    e.clock.advance(seconds=61)
    e.svc.tick()
    e.svc.run_jobs()
    assert e.svc.ctx.dry_run and journal()["ok"]
    assert e.svc.handle("verify", {"container": c["id"]})["result"]["ok"]


# ---- restore: a stale or partial listing ------------------------------------------------------------------------------
def test_b55_a_file_missing_from_one_stale_listing_is_restored_by_the_next_restore():
    """Before: a listing that missed a.bin once marked it LOST, and no later restore looked at it again although Drive
    had the good copy: the file stayed missing (and `resolve` could open the container without it)."""
    e = new_env()
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 3000})
    want = tree(e, c)
    e.offload(c["id"])
    real = e.fd.lsjson
    e.fd.lsjson = lambda path="", recursive=False: [x for x in real(path, recursive) if not x.path.endswith("a.bin")]
    e.restore(c["id"])
    assert e.files(c["id"])["a.bin"] == "LOST" and e.container(c["id"])["attention"] == "lost_files"
    assert is_locked(c["path"])
    e.fd.lsjson = real
    assert e.restore(c["id"])["state"] == "done"
    assert e.files(c["id"])["a.bin"] == "SYNCED", e.files(c["id"])
    d = e.container(c["id"])
    assert d["state"] == "LOCAL" and d["attention"] is None and not is_locked(c["path"])
    assert tree(e, c) == want


def test_b61_a_container_held_for_a_lost_file_stays_closed_across_a_restart_and_is_retried():
    """Before: a restore whose listing missed a file left the container locked with ATTENTION lost_files (B55). At the
    next daemon start the lock reconciler took it for a crash leftover, checked only the files that were there, and
    opened it. Open and LOCAL, `restore` then answered "already local" (a LOST file did not count as missing): the
    file was never retried, although Drive had it. Found by the Stage 5 random campaign (seed 500001)."""
    e = new_env()
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 3000})
    want = tree(e, c)
    e.offload(c["id"])
    real = e.fd.lsjson
    e.fd.lsjson = lambda path="", recursive=False: [x for x in real(path, recursive) if not x.path.endswith("a.bin")]
    e.restore(c["id"])
    e.fd.lsjson = real
    assert e.files(c["id"])["a.bin"] == "LOST" and is_locked(c["path"])
    e.restart()
    e.start()
    assert is_locked(c["path"]), "opened at start with a file missing"
    assert e.container(c["id"])["attention"] == "lost_files"
    r = e.restore(c["id"])
    assert not r.get("noop"), r
    assert e.files(c["id"])["a.bin"] == "SYNCED" and not is_locked(c["path"])
    assert tree(e, c) == want


def test_b62_rot_found_by_an_offload_that_is_then_killed_is_still_flagged():
    """Before: the offload marked the rotten file UNVERIFIED during its full verify, but the container's ATTENTION and
    the urgent notice were only set when the offload returned. Killed in between (here after its first delete),
    recovery left a PARTIAL container with an UNVERIFIED file and no attention, no notice. Found by the Stage 5
    random campaign (seed 500008)."""
    import subprocess
    import sys
    from tests.conftest import sandbox_root
    e = new_env()
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 3000, "c.bin": 3000})
    want = tree(e, c)
    p = os.path.join(c["path"], "b.bin")
    st = os.lstat(p)
    data = bytearray(open(p, "rb").read())
    data[7] ^= 1
    with open(p, "r+b") as fh:
        fh.write(bytes(data))
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
    e.save_meta()
    e.svc.close()
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ, PYTHONPATH=root, HOTSWAP_SANDBOX=sandbox_root(), HOTSWAP_CRASH_AT="evict.after_unlink#1")
    r = subprocess.run([sys.executable, "-m", "tests.harness.crash_runner", e.root, "offload", c["id"]], cwd=root,
                       env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == -9, r.stderr[-800:]
    e.restart()
    e.start()
    assert e.files(c["id"])["b.bin"] == "UNVERIFIED"
    d = e.container(c["id"])
    assert d["attention"] == "unverified_files", d
    assert any(n["kind"] == "unverified_files" for n in e.svc.handle("notices", {})["notices"])
    e.restore(c["id"])
    assert tree(e, c) == want


def test_b63_a_restore_that_brought_a_lost_file_back_and_was_killed_leaves_no_stale_flag():
    """Before: the restore that brought the LOST file back was killed right after its done mark; recovery finished it
    and opened the folder, but ATTENTION lost_files stayed with no LOST file left: the container could never be
    offloaded again and kept saying data was missing. Found by the Stage 5 random campaign (seed 116)."""
    import subprocess
    import sys
    from tests.conftest import sandbox_root
    e = new_env()
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 3000})
    want = tree(e, c)
    e.offload(c["id"])
    real = e.fd.lsjson
    e.fd.lsjson = lambda path="", recursive=False: [x for x in real(path, recursive) if not x.path.endswith("a.bin")]
    e.restore(c["id"])
    e.fd.lsjson = real
    assert e.container(c["id"])["attention"] == "lost_files"
    e.save_meta()
    e.svc.close()
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ, PYTHONPATH=root, HOTSWAP_SANDBOX=sandbox_root(), HOTSWAP_CRASH_AT="restore.after_done_mark#1")
    r = subprocess.run([sys.executable, "-m", "tests.harness.crash_runner", e.root, "restore", c["id"]], cwd=root,
                       env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == -9, r.stderr[-800:]
    e.restart()
    e.start()
    e.svc.run_jobs()
    assert e.files(c["id"])["a.bin"] == "SYNCED"
    d = e.container(c["id"])
    assert d["attention"] is None and d["state"] == "LOCAL", d
    assert not is_locked(c["path"]) and tree(e, c) == want
    assert e.offload(c["id"])["state"] == "done"            # offloadable again


def _crash_child(e, op, cid, point, extra=None):
    import json
    import subprocess
    import sys
    from tests.conftest import sandbox_root
    e.save_meta()
    e.svc.close()
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ, PYTHONPATH=root, HOTSWAP_SANDBOX=sandbox_root(), HOTSWAP_CRASH_AT=point)
    r = subprocess.run([sys.executable, "-m", "tests.harness.crash_runner", e.root, op, cid,
                        *([json.dumps(extra)] if extra else [])], cwd=root, env=env, capture_output=True, text=True,
                       timeout=120)
    assert r.returncode == -9, r.stderr[-800:]


@pytest.mark.parametrize("drive_down_at_start", [False, True], ids=["drive-up", "drive-down-at-start"])
def test_b64_a_manifest_rewrite_killed_between_history_move_and_rename_leaves_a_restorable_container(drive_down_at_start):
    """Before: an offload of a PARTIAL container rewrote the manifest and was killed after the old manifest went to
    history but before the new one got its name. Recovery only marked the manifest for rewrite "at the next sync", and a
    PARTIAL container is never synced: restore found no manifest, flagged manifest_missing and refused for good, with
    the evicted files' bytes on Drive and no command that could bring them back. Found by the Stage 5 campaign (seed 70)."""
    e = new_env()
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 3000, "c.bin": 3000})
    want = tree(e, c)
    e.svc.offload_engine.offload(c["id"], ["a.bin"], who="user", reason="t", rules="t")
    assert e.container(c["id"])["state"] == "PARTIAL"
    g = e.svc.ctx.row(c["id"])["generation"]
    e.svc.db.update("containers", "id", c["id"], generation=g + 1)     # a change recorded while PARTIAL
    _crash_child(e, "offload", c["id"], "manifest.after_history_move#1")
    e.fd.offline = drive_down_at_start
    e.restart()
    e.start()
    if drive_down_at_start:
        from hotswap.errors import Offline
        with pytest.raises(Offline):
            e.restore(c["id"])
        e.fd.offline = False
        e.svc.tick()
        e.svc.run_jobs()
    r = e.restore(c["id"])
    assert r.get("state") == "done", (r, e.container(c["id"]))
    d = e.container(c["id"])
    assert d["attention"] is None and d["state"] == "LOCAL", d
    assert tree(e, c) == want
    assert e.offload(c["id"])["state"] == "done"
    assert e.restore(c["id"])["state"] == "done" and tree(e, c) == want


def test_b63_clearing_a_stale_lost_files_flag_keeps_an_unverified_file_flagged():
    """Regression of the first B63 fix (caught by campaign seeds 1499, 1577, 1628, 1691, 1712, 1854, 1869): a container
    with a stale lost_files flag and an UNVERIFIED file. The unverified flag stays behind lost_files (the first reason is
    shown), so clearing lost_files to nothing left the UNVERIFIED file with no attention: uploadable, evictable, trusted."""
    e = new_env()
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 3000, "c.bin": 3000})
    p = os.path.join(c["path"], "b.bin")
    st = os.lstat(p)
    data = bytearray(open(p, "rb").read())
    data[7] ^= 1
    with open(p, "r+b") as fh:
        fh.write(bytes(data))
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
    e.svc.offload_engine.offload(c["id"], ["a.bin", "b.bin"], who="user", reason="t", rules="t")
    assert e.files(c["id"])["b.bin"] == "UNVERIFIED"
    e.svc.db.update("containers", "id", c["id"], attention="lost_files")   # shown first; its LOST file since repaired
    e.restart()
    e.start()
    d = e.container(c["id"])
    assert d["attention"] == "unverified_files", d
    assert e.files(c["id"])["b.bin"] == "UNVERIFIED" and is_locked(c["path"])


def test_b61_a_lost_file_in_an_open_container_is_still_retried_by_restore():
    """The same file LOST in a container that is open (opened by `resolve`, or by an older version): restore must not
    answer "already local" while Drive has the file."""
    e = new_env()
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 3000})
    want = tree(e, c)
    e.offload(c["id"])
    real = e.fd.lsjson
    e.fd.lsjson = lambda path="", recursive=False: [x for x in real(path, recursive) if not x.path.endswith("a.bin")]
    e.restore(c["id"])
    e.fd.lsjson = real
    with window(c["path"]):
        pass
    os.chmod(c["path"], 0o775)                              # opened by hand, the row still LOST
    e.svc.db.update("containers", "id", c["id"], locked=0)
    r = e.restore(c["id"])
    assert not r.get("noop"), r
    assert e.files(c["id"])["a.bin"] == "SYNCED"
    assert tree(e, c) == want


def finish(e, c, want):
    """Bring the container back whatever state the fault left, and prove every byte is there."""
    for _ in range(4):
        e.svc.run_jobs()
        if e.container(c["id"])["state"] == "LOCAL" and not is_locked(c["path"]):
            break
        e.clock.advance(minutes=5)
        e.restore(c["id"])
    assert e.container(c["id"])["state"] == "LOCAL", e.container(c["id"])
    assert tree(e, c) == want


def no_lies(e, c):
    """No row claims a local file that is not there, or a Drive-only file that Drive does not have."""
    objs = e.fd.all_objects()
    with window(c["path"]) if is_locked(c["path"]) else _Null():
        for r in e.svc.ctx.file_rows(c["id"]):
            p = os.path.join(c["path"], r["rel"])
            if r["state"] in ("SYNCED", "UNVERIFIED", "DIRTY", "NEW"):
                assert os.path.lexists(p), (r["rel"], r["state"])
            if r["state"] == "EVICTED" and r["type"] == "file":
                assert objs.get(dpath(e, c, r["rel"])) == r["drive_md5"], (r["rel"], "EVICTED without its Drive copy")


# ---- verify / offload delete -------------------------------------------------------------------------------------------
def test_drive_copy_replaced_between_the_full_verify_and_the_delete_keeps_the_local_file():
    e = new_env()
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 3000})
    want = tree(e, c)
    hit = []

    def hook(name):
        if name == "evict.after_verify_all" and not hit:
            hit.append(1)
            e.fd.put_raw(dpath(e, c, "a.bin"), b"someone else's bytes")
    faults.set_hook(hook)
    try:
        e.offload(c["id"])
    finally:
        faults.set_hook(None)
    assert hit
    with window(c["path"]) if is_locked(c["path"]) else _Null():
        assert open(os.path.join(c["path"], "a.bin"), "rb").read() == want["a.bin"]
    assert e.files(c["id"])["a.bin"] == "SYNCED"
    no_lies(e, c)


def test_a_partial_listing_at_the_offload_never_counts_as_verified():
    e = new_env()
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 3000})
    want = tree(e, c)
    real = e.fd.lsjson
    e.fd.lsjson = lambda path="", recursive=False: [x for x in real(path, recursive) if not x.path.endswith("a.bin")]
    e.offload(c["id"])
    e.fd.lsjson = real
    # not on Drive as far as the listing says: kept, and re-uploaded by the next sync (DIRTY) - never deleted. Since
    # B80 the whole offload is cancelled before any delete, so a.bin is not held DIRTY inside a locked folder
    assert e.files(c["id"])["a.bin"] in ("SYNCED", "DIRTY") and e.files(c["id"])["b.bin"] == "SYNCED"
    assert e.container(c["id"])["state"] == "LOCAL" and not is_locked(c["path"])
    assert os.path.exists(os.path.join(c["path"], "a.bin"))
    no_lies(e, c)
    finish(e, c, want)


@pytest.mark.parametrize("err", [errno.EROFS, errno.EACCES, errno.EPERM])
def test_an_unlink_that_fails_keeps_the_file_and_its_record(monkeypatch, err):
    e = new_env()
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 3000})
    want = tree(e, c)
    real = os.unlink

    def unlink(path, *a, **k):
        if os.fsdecode(path).endswith("a.bin"):
            raise OSError(err, os.strerror(err))
        return real(path, *a, **k)
    monkeypatch.setattr(os, "unlink", unlink)
    e.offload(c["id"])
    monkeypatch.setattr(os, "unlink", real)
    assert e.files(c["id"])["a.bin"] == "SYNCED"
    no_lies(e, c)
    finish(e, c, want)


def test_a_read_only_sub_folder_is_offloaded_and_comes_back_read_only():
    """An unlink inside a 0555 folder fails with EACCES even for the owner. Nothing may be lost or lied about, and
    after the round trip the folder is 0555 again."""
    e = new_env()
    c = e.make("Games", "g1", {"ro/inside.bin": 3000, "rw.bin": 3000})
    os.chmod(os.path.join(c["path"], "ro"), 0o555)
    e.svc.handle("scan", {})
    e.sync(c["id"])
    want = tree(e, c)
    e.offload(c["id"])
    no_lies(e, c)
    finish(e, c, want)
    assert os.stat(os.path.join(c["path"], "ro")).st_mode & 0o777 == 0o555


@pytest.mark.parametrize("change", ["grows", "vanishes", "rewritten"])
def test_a_file_that_changes_while_it_is_hashed_before_the_delete_is_not_deleted(monkeypatch, change):
    import hotswap.offload as off
    e = new_env()
    c = e.make("Games", "g1", {"a.bin": 300_000, "b.bin": 3000})
    p = os.path.join(c["path"], "a.bin")
    real = off.md5_at

    def md5_at(pfd, name, *a, **k):
        r = real(pfd, name, *a, **k)
        if name == "a.bin":
            if change == "grows":
                with open(p, "ab") as fh:
                    fh.write(b"more")
            elif change == "vanishes":
                os.unlink(p)
            else:
                with open(p, "r+b") as fh:
                    fh.write(b"X")
        return r
    monkeypatch.setattr(off, "md5_at", md5_at)
    e.offload(c["id"])
    monkeypatch.setattr(off, "md5_at", real)
    st = e.files(c["id"])["a.bin"]
    with window(c["path"]) if is_locked(c["path"]) else _Null():
        exists = os.path.exists(p)
    if change == "vanishes":
        assert not exists and st in ("EVICTED", "SYNCED", "USER_DELETED"), st   # gone by itself: Drive vouches for it
        assert e.fd.all_objects().get(dpath(e, c, "a.bin"))
    else:
        assert exists and st in ("DIRTY", "SYNCED", "UNVERIFIED"), st
    no_lies(e, c)


# ---- restore download and placement -----------------------------------------------------------------------------------
@pytest.mark.parametrize("damage", ["truncated", "flipped"])
def test_a_damaged_transfer_never_gets_the_final_name(damage):
    e = new_env()
    c = e.make("Games", "g1", {"a.bin": 30_000, "b.bin": 3000})
    want = tree(e, c)
    e.offload(c["id"])
    k = dpath(e, c, "a.bin")
    good = e.fd.peek(k)
    bad = good[:-100] if damage == "truncated" else bytes([good[0] ^ 1]) + good[1:]
    e.fd.put_raw(k, bad)
    e.restore(c["id"])
    with window(c["path"]):
        assert not os.path.exists(os.path.join(c["path"], "a.bin"))
    assert is_locked(c["path"]) and e.files(c["id"])["a.bin"] in ("LOST", "EVICTED")
    no_lies(e, c)
    e.fd.put_raw(k, good)                                  # Drive is right again (B55: LOST is retried)
    finish(e, c, want)


@pytest.mark.parametrize("where", ["link", "stage_mkdir", "stage_write"])
def test_no_space_during_a_restore_parks_it_and_loses_nothing(monkeypatch, where):
    import hotswap.restore as rs
    import hotswap.safepath as sp
    e = new_env()
    c = e.make("Games", "g1", {"a.bin": 30_000, "sub/b.bin": 3000})
    want = tree(e, c)
    e.offload(c["id"])
    real_link, real_makedirs = os.link, os.makedirs
    if where == "link":
        def link(src, dst, *a, **k):
            if ".hotswap-stage" in os.fsdecode(src):
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_link(src, dst, *a, **k)
        monkeypatch.setattr(os, "link", link)
    elif where == "stage_mkdir":
        def makedirs(p, *a, **k):
            if ".hotswap-stage" in os.fsdecode(p):
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_makedirs(p, *a, **k)
        monkeypatch.setattr(os, "makedirs", makedirs)
    else:
        e.fd.enospc_download_after = 1000
    e.restore(c["id"])
    monkeypatch.setattr(os, "link", real_link)
    monkeypatch.setattr(os, "makedirs", real_makedirs)
    e.fd.enospc_download_after = None
    assert e.container(c["id"])["state"] in ("OFFLOADED", "PARTIAL") and is_locked(c["path"])
    no_lies(e, c)
    finish(e, c, want)


def test_a_read_error_on_the_staged_file_is_not_accepted(monkeypatch):
    import hotswap.restore as rs
    e = new_env()
    c = e.make("Games", "g1", {"a.bin": 30_000})
    want = tree(e, c)
    e.offload(c["id"])
    real = rs.md5_file
    n = []

    def md5_file(p, *a, **k):
        if ".hotswap-stage" in p and not n:
            n.append(1)
            raise OSError(errno.EIO, "Input/output error")
        return real(p, *a, **k)
    monkeypatch.setattr(rs, "md5_file", md5_file)
    e.restore(c["id"])
    monkeypatch.setattr(rs, "md5_file", real)
    no_lies(e, c)
    finish(e, c, want)


# ---- sync / upload and history move -------------------------------------------------------------------------------------
def test_a_read_error_while_hashing_for_upload_uploads_nothing_and_marks_nothing_synced(monkeypatch):
    import hotswap.sync as sy
    e = new_env()
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 3000}, sync=False)
    real = sy.md5_file

    def md5_file(p, *a, **k):
        if p.endswith("a.bin"):
            raise OSError(errno.EIO, "Input/output error")
        return real(p, *a, **k)
    monkeypatch.setattr(sy, "md5_file", md5_file)
    e.sync(c["id"])
    monkeypatch.setattr(sy, "md5_file", real)
    assert e.files(c["id"])["a.bin"] in ("NEW", "DIRTY") and e.files(c["id"])["b.bin"] == "SYNCED"
    assert dpath(e, c, "a.bin") not in e.fd.all_objects()
    e.offload(c["id"])                                             # the offload syncs first: now it can be uploaded
    no_lies(e, c)


def test_a_failed_history_move_never_lets_the_new_version_overwrite_the_old():
    e = new_env()
    c = e.make("Games", "g1", {"a.bin": 3000})
    k = dpath(e, c, "a.bin")
    old = e.fd.peek(k)
    p = os.path.join(c["path"], "a.bin")
    with open(p, "wb") as fh:
        fh.write(b"a newer version")
    e.svc.handle("scan", {})
    e.fd.fail_next("moveto", count=5)
    e.sync(c["id"])
    assert e.fd.peek(k) == old, "the Drive copy was replaced without its history move"
    assert e.files(c["id"])["a.bin"] == "DIRTY"
    assert e.fd.violations == []
    e.fd._fail.clear()
    e.sync(c["id"])
    assert e.fd.peek(k) == b"a newer version" and e.files(c["id"])["a.bin"] == "SYNCED"
    assert old in [v for kk, v in ((kk, e.fd.peek(kk)) for kk in e.fd.all_objects() if "/.history/" in kk)]


# ---- the database and its journal -----------------------------------------------------------------------------------
def test_a_read_only_database_lets_nothing_be_deleted():
    e = new_env()
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 3000})
    want = tree(e, c)
    ro = sqlite3.connect(f"file:{e.paths.db}?mode=ro", uri=True)
    e.svc.db.conn.execute("PRAGMA query_only=ON")              # every write now fails, as on a read-only file system
    try:
        try:
            e.offload(c["id"])
        except Exception:
            pass
        assert tree(e, c) == want and not is_locked(c["path"])
    finally:
        e.svc.db.conn.execute("PRAGMA query_only=OFF")
        ro.close()


def test_a_locked_database_lets_nothing_be_deleted_without_its_record():
    """Another process holds the write lock for longer than the busy timeout during an offload."""
    e = new_env()
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 3000})
    want = tree(e, c)
    e.svc.db.conn.execute("PRAGMA busy_timeout=100")
    other = sqlite3.connect(e.paths.db, timeout=0.1, isolation_level=None)
    taken = []

    def hook(name):
        if name == "evict.after_verify_all" and not taken:
            taken.append(1)
            other.execute("BEGIN IMMEDIATE")
    faults.set_hook(hook)
    try:
        try:
            e.offload(c["id"])
        except Exception:
            pass
    finally:
        faults.set_hook(None)
        if other.in_transaction:
            other.execute("ROLLBACK")
        other.close()
    assert taken
    e.restart()
    e.svc.start()
    no_lies(e, c)
    finish(e, c, want)


@pytest.mark.parametrize("damage", ["truncated", "garbage"])
def test_a_damaged_tail_of_the_database_journal_is_survived(damage):
    """A crash right after the offload marked its files: the WAL then loses its last bytes or gains garbage."""
    import subprocess
    import sys
    from tests.conftest import sandbox_root
    e = new_env()
    c = e.make("Games", "g1", {"a.bin": 30_000, "b.bin": 3000})
    want = tree(e, c)
    e.save_meta()
    e.svc.close()
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ, PYTHONPATH=root, HOTSWAP_SANDBOX=sandbox_root(), HOTSWAP_CRASH_AT="evict.after_unlink#1")
    r = subprocess.run([sys.executable, "-m", "tests.harness.crash_runner", e.root, "offload", "g1"], cwd=root,
                       env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == -9, r.stderr[-800:]
    wal = e.paths.db + "-wal"
    assert os.path.getsize(wal) > 0
    with open(wal, "r+b") as fh:
        if damage == "truncated":
            fh.truncate(os.path.getsize(wal) - 1000)
        else:
            fh.seek(0, 2)
            fh.write(os.urandom(5000))
    e.restart()
    e.svc.start()
    no_lies(e, c)
    finish(e, c, want)


def test_a_garbage_plan_file_does_not_stop_recovery():
    import subprocess
    import sys
    from tests.conftest import sandbox_root
    e = new_env()
    c = e.make("Games", "g1", {"a.bin": 30_000, "b.bin": 3000})
    want = tree(e, c)
    e.save_meta()
    e.svc.close()
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ, PYTHONPATH=root, HOTSWAP_SANDBOX=sandbox_root(), HOTSWAP_CRASH_AT="evict.after_unlink#1")
    r = subprocess.run([sys.executable, "-m", "tests.harness.crash_runner", e.root, "offload", "g1"], cwd=root,
                       env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == -9
    plans = e.paths.plans_dir
    for f in os.listdir(plans):
        with open(os.path.join(plans, f), "wb") as fh:
            fh.write(b"\x00{not json")
    e.restart()
    e.svc.start()
    no_lies(e, c)
    finish(e, c, want)


# ---- rebuild ------------------------------------------------------------------------------------------------------------
def test_a_garbage_manifest_at_rebuild_skips_that_container_and_touches_nothing():
    e = new_env()
    c = e.make("Games", "g1", {"a.bin": 3000})
    c2 = e.make("Games", "g2", {"b.bin": 3000})
    e.offload(c["id"])
    want2 = tree(e, c2)
    mk = f"{e.area_id}/{e.svc.ctx.row(c['id'])['drive_path']}/.hotswap-manifest.json"
    e.fd.put_raw(mk, b"{garbage")
    objs = e.fd.all_objects()
    e.lose_database()
    rep = e.svc.handle("rebuild", {})
    assert any("manifest" in s["why"] for s in rep["skipped"]), rep["skipped"]
    assert is_locked(c["path"])                                  # nothing opened, nothing deleted
    assert tree(e, c2) == want2
    assert {k: v for k, v in e.fd.all_objects().items() if "/_state/" not in "/" + k} == \
        {k: v for k, v in objs.items() if "/_state/" not in "/" + k}


def test_offline_in_the_middle_of_a_rebuild_changes_nothing():
    e = new_env()
    c = e.make("Games", "g1", {"a.bin": 3000})
    e.offload(c["id"])
    e.lose_database()
    e.fd.fail_next("read", exc=__import__("hotswap.errors", fromlist=["Offline"]).Offline("down"), count=1)
    try:
        e.svc.handle("rebuild", {})
    except Exception:
        pass
    assert is_locked(c["path"])
    rep = e.svc.handle("rebuild", {})
    assert any(x["id"] == c["id"] for x in rep["containers"]) or c["id"] in [x for x in rep.get("already_known", [])], rep


# ---- B57: the database lost acknowledged commits (a lying flush, an old backup put back) ---------------------------------
def _crash_offload_with_old_db(e, c, point="evict.after_unlink#2"):
    """The offload is killed after it deleted files; then the database is put back as it was BEFORE the offload began
    (it knows no transaction). Only the fsynced plan file remembers what happened."""
    import shutil
    import subprocess
    import sys
    from tests.conftest import sandbox_root
    e.save_meta()
    e.svc.close()
    old = e.paths.db + ".before"
    shutil.copyfile(e.paths.db, old)
    assert not os.path.exists(e.paths.db + "-wal") or os.path.getsize(e.paths.db + "-wal") == 0
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ, PYTHONPATH=root, HOTSWAP_SANDBOX=sandbox_root(), HOTSWAP_CRASH_AT=point)
    r = subprocess.run([sys.executable, "-m", "tests.harness.crash_runner", e.root, "offload", c["id"]], cwd=root,
                       env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == -9, r.stderr[-800:]
    for suffix in ("-wal", "-shm"):
        if os.path.exists(e.paths.db + suffix):
            os.unlink(e.paths.db + suffix)
    shutil.copyfile(old, e.paths.db)
    assert any(n.endswith(".json") for n in os.listdir(e.paths.plans_dir))


def test_b57_files_an_offload_removed_are_not_taken_for_user_deletions_after_the_database_lost_it():
    """Before: the database came back with every file SYNCED and the offload unknown; the scan then took the files the
    offload had deleted for user deletions, and after the grace period their Drive copies went to history (and were
    purged after keep_days)."""
    e = new_env()
    c = e.make("Games", "g1", {"a.bin": 30_000, "b.bin": 3000, "c.bin": 3000})
    want = tree(e, c)
    _crash_offload_with_old_db(e, c)
    e.restart()
    e.svc.start()
    st = e.files(c["id"])
    assert "USER_DELETED" not in st.values(), st
    assert list(st.values()).count("EVICTED") >= 2, st
    no_lies(e, c)
    assert any(n["kind"] == "journal_mismatch" for n in e.svc.ctx.db.q("SELECT kind FROM notices"))
    e.svc.handle("scan", {})
    e.clock.advance(minutes=60 * 72)
    e.svc.sync.propagate_user_deletes()
    assert "USER_DELETED" not in e.files(c["id"]).values()
    finish(e, c, want)


def test_b57_with_drive_down_the_container_is_held_until_drive_answers():
    from hotswap.errors import Offline
    e = new_env()
    c = e.make("Games", "g1", {"a.bin": 30_000, "b.bin": 3000, "c.bin": 3000})
    want = tree(e, c)
    _crash_offload_with_old_db(e, c)
    e.fd.offline = True
    e.restart()
    e.svc.start()
    assert e.container(c["id"])["attention"] == "journal_mismatch"
    e.fd.offline = False
    e.restart()
    e.svc.start()
    assert e.container(c["id"])["attention"] is None
    assert "USER_DELETED" not in e.files(c["id"]).values()
    no_lies(e, c)
    finish(e, c, want)
