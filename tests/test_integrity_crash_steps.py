"""Integrity campaign, Stage 3: a kill after EVERY write step of a representative offload and restore.

`tests/harness/writesteps.py` counts every durable change (file-system call, database commit, Drive write). One clean
run enumerates them; then for each step k a fresh world runs the same operation in a child process that is SIGKILLed
right after step k. Three variants per step:

  kill      plain kill -9 after step k
  lostfs    kill, then every directory change whose folder was never fsynced afterwards is undone (power cut)
  lostdb    kill, then the database goes back to before its last COMMIT (a disk that lied about a flush), while the
            files and Drive keep everything that happened after it

After each: a new daemon starts (recovery), the invariants below are checked on the state recovery left, then the
container is restored and the FULL manifest (bytes, modes, mtimes, symlinks, xattrs) must equal the original.

  C1  no transaction is left open
  C2  no byte is lost: every original file is on the disk with its original bytes, or on Drive at its live path with
      the original MD5 (or in Drive history for the lost-commit variant, reported separately)
  C3  a row that says the file is here (SYNCED, UNVERIFIED, DIRTY, NEW) has a file there; a SYNCED row's file has
      exactly the recorded bytes
  C4  a row that says the file is on Drive only (EVICTED) has the matching object on Drive
  C5  LOCAL is unlocked; PARTIAL and OFFLOADED are locked
  C6  Drive objects of the container were never changed or removed

HOTSWAP_WS_EVERY=n runs the two lost-fsync variants on every n-th step only (default 1: every step).
"""
import hashlib
import json
import os
import random
import subprocess
import sys

import pytest

from hotswap.lock import is_locked, window
from tests.conftest import sandbox_root
from tests.harness import fidelity as F
from tests.harness import writesteps
from tests.harness.env import Env

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EVERY = int(os.environ.get("HOTSWAP_WS_EVERY", "1"))


def build(root: str) -> None:
    """Small but awkward: nested folders, an empty folder, exec and read-only files, symlinks, old and odd times, an
    xattr, an empty file."""
    rnd = random.Random(11)
    w = F._write
    w(os.path.join(root, "a.bin"), rnd.randbytes(200_000))
    w(os.path.join(root, "sub/b.bin"), rnd.randbytes(150_000), mtime_ns=F.PAST)
    w(os.path.join(root, "sub/c.txt"), b"hello hotswap")
    w(os.path.join(root, "bin/run"), b"#!/bin/sh\necho hi\n", 0o755)
    w(os.path.join(root, "ro.dat"), rnd.randbytes(5000), 0o444)
    w(os.path.join(root, "empty"), b"")
    os.makedirs(os.path.join(root, "empty-dir"))
    os.symlink("sub/c.txt", os.path.join(root, "link"))
    os.symlink("gone", os.path.join(root, "dangling"))
    os.setxattr(os.path.join(root, "a.bin"), "user.k", b"v")
    os.utime(os.path.join(root, "sub"), ns=(F.PAST, F.PAST))


def fresh(offloaded: bool):
    e = Env(name="ws")
    e.start()
    e.add_collection("Games")
    root = os.path.join(e.area, "Games", "g1")
    build(root)
    cid = e.svc.handle("register", {"path": root})["container"]["id"]
    back = e.clock.now() - 40 * 86400
    e.svc.db.update("containers", "id", cid, registered_at=back, last_change_seen=back - 3600)
    before = F.manifest(root)
    e.sync(cid)
    e.clock.advance(minutes=40 * 1440)
    md5s = {r["rel"]: r["drive_md5"] for r in e.svc.ctx.file_rows(cid) if r["type"] == "file"}
    if offloaded:
        assert e.offload(cid)["state"] == "done"
    e.save_meta()
    e.svc.close()
    return e, {"id": cid, "path": root}, before, md5s


def child(e: Env, op: str, **env_extra):
    env = dict(os.environ, PYTHONPATH=ROOT, HOTSWAP_SANDBOX=sandbox_root())
    for k in ("HOTSWAP_CRASH_AT", "HOTSWAP_CRASH_TRACE", "HOTSWAP_WS_KILL", "HOTSWAP_WS_TRACE", "HOTSWAP_WS_UNDO",
              "HOTSWAP_WS_DBSNAP"):
        env.pop(k, None)
    env.update({k: str(v) for k, v in env_extra.items()})
    return subprocess.run([sys.executable, "-m", "tests.harness.crash_runner", e.root, op, "g1"], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=120)


def enumerate_steps(op: str) -> list:
    e, c, _, _ = fresh(op == "restore")
    tr = os.path.join(e.root, "trace.txt")
    r = child(e, op, HOTSWAP_WS_TRACE=tr)
    assert r.returncode == 0, r.stderr[-2000:]
    return [ln.split("\t") for ln in open(tr).read().splitlines()]


STEPS = {op: enumerate_steps(op) for op in ("offload", "restore")}


def cases():
    out = []
    for op, steps in STEPS.items():
        for n, kind, detail in steps:
            k = int(n)
            out.append(pytest.param(op, k, "kill", id=f"{op}-{k:03d}-{kind}-kill"))
            if k % EVERY == 0 or k == len(steps):
                out.append(pytest.param(op, k, "lostfs", id=f"{op}-{k:03d}-{kind}-lostfs"))
                out.append(pytest.param(op, k, "lostdb", id=f"{op}-{k:03d}-{kind}-lostdb"))
    return out


def _md5(p: str) -> str:
    h = hashlib.md5()
    with open(p, "rb") as fh:
        h.update(fh.read())
    return h.hexdigest()


def check_invariants(e: Env, c, before, md5s, *, variant: str) -> dict:
    """C1-C6 on the state recovery left. Returns facts for the report (history-only files)."""
    ctx = e.svc.ctx
    facts = {"history_only": []}
    assert ctx.journal.unfinished() == [], "C1: a transaction is still open after recovery"
    row = ctx.row(c["id"])
    rows = {r["rel"]: r for r in ctx.file_rows(c["id"])}
    dp = f"{e.area_id}/{row['drive_path']}"
    objs = e.fd.all_objects()
    locked = is_locked(c["path"])
    if row["state"] == "LOCAL":
        assert not locked, "C5: LOCAL but locked"
    if row["state"] in ("PARTIAL", "OFFLOADED"):
        assert locked, f"C5: {row['state']} but not locked"
    with window(c["path"]) if locked else _Null():
        for rel, ent in before.items():
            if ent["type"] != "file" or rel == "":
                continue
            p = os.path.join(c["path"], rel)
            here = os.path.isfile(p) and not os.path.islink(p) and F._sha256(p) == ent["sha256"]
            on_drive = objs.get(f"{dp}/{rel}") == md5s[rel]
            if not (here or on_drive):
                hist = [k for k, v in objs.items() if "/.history/" in k and k.endswith("/" + rel.split("/")[-1])
                        and v == md5s[rel]]
                assert variant == "lostdb" and hist, f"C2: {rel} is neither here nor on Drive (history: {hist})"
                facts["history_only"].append(rel)
            r = rows.get(rel)
            if r is None:
                continue
            if r["state"] in ("SYNCED", "UNVERIFIED", "DIRTY", "NEW"):
                assert os.path.lexists(p), f"C3: {rel} is {r['state']} but not on the disk"
            if r["state"] == "SYNCED":
                assert _md5(p) == r["drive_md5"], f"C3: {rel} is SYNCED with bytes that differ from the record"
            if r["state"] == "EVICTED":
                assert objs.get(f"{dp}/{rel}") == r["drive_md5"], f"C4: {rel} is EVICTED but Drive has no such copy"
    for rel, m in md5s.items():                             # C6
        k = f"{dp}/{rel}"
        assert objs.get(k) in (m, None), f"C6: Drive copy of {rel} changed"
        if objs.get(k) is None:
            assert rel in facts["history_only"], f"C6: Drive copy of {rel} is gone"
    return facts


class _Null:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def finish(e: Env, c, before, facts):
    e.svc.run_jobs()
    d = e.container(c["id"])
    if d["state"] != "LOCAL" or any(s in ("EVICTED", "RESTORING", "UNVERIFIED") for s in e.files(c["id"]).values()):
        r = e.restore(c["id"], **({"include_user_deleted": True} if facts["history_only"] else {}))
        assert r.get("state") == "done" or (r.get("result") or {}).get("noop"), r
    e.svc.run_jobs()
    if facts["history_only"]:
        return                                              # reported; the bytes are in Drive history, not lost
    assert e.container(c["id"])["state"] == "LOCAL" and not is_locked(c["path"])
    diffs = F.compare(before, F.manifest(c["path"]))
    assert diffs == [], diffs[:8]
    assert e.fd.violations == []


@pytest.mark.parametrize("op,k,variant", cases())
def test_kill_after_every_write_step(op, k, variant):
    e, c, before, md5s = fresh(op == "restore")
    extra = {"HOTSWAP_WS_KILL": k}
    if variant == "lostfs":
        extra["HOTSWAP_WS_UNDO"] = os.path.join(e.root, "ws", "undo.jsonl")
        os.makedirs(os.path.dirname(extra["HOTSWAP_WS_UNDO"]), exist_ok=True)
    if variant == "lostdb":
        extra["HOTSWAP_WS_DBSNAP"] = os.path.join(e.root, "ws", "dbsnap")
    r = child(e, op, **extra)
    assert r.returncode == -9, (k, r.returncode, r.stdout[-300:], r.stderr[-1500:])
    if variant == "lostfs":
        writesteps.lose_unsynced(extra["HOTSWAP_WS_UNDO"])
    if variant == "lostdb":
        writesteps.lose_last_commit(extra["HOTSWAP_WS_DBSNAP"], e.paths.db)
    e.restart()
    e.svc.start()
    facts = check_invariants(e, c, before, md5s, variant=variant)
    finish(e, c, before, facts)
    if facts["history_only"]:
        pytest.xfail(f"lost DB commit: {facts['history_only']} only in Drive history (reported)")


def test_enumeration_covers_every_kind_of_step():
    kinds = {s[1] for st in STEPS.values() for s in st}
    assert {"unlink", "link", "db_commit", "chmod", "fsync", "utime"} <= kinds, kinds
    assert len(STEPS["offload"]) >= 30 and len(STEPS["restore"]) >= 50, {k: len(v) for k, v in STEPS.items()}
