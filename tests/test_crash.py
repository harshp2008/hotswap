"""Kill -9 the daemon at EVERY crash point of offload, restore and sync; restart; check nothing is lost.

Each case: fresh throwaway Env -> child process runs one operation and is SIGKILLed at `point#n` -> a new service
starts on the same state (the crash-recovery pass) -> we finish the work and compare the tree byte for byte.
"""
import os
import subprocess
import sys

import pytest

from tests.conftest import sandbox_root
from tests.harness.env import MB, Env

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FILES = {"a.bin": 200_000, "sub/b.bin": 150_000, "sub/c.txt": b"hello hotswap", "z.bin": 90_000}


def child(env: Env, op: str, ref=None, extra=None, crash=None, trace=None):
    env.save_meta()
    e = dict(os.environ, PYTHONPATH=ROOT, HOTSWAP_SANDBOX=sandbox_root())
    e.pop("HOTSWAP_CRASH_AT", None)
    e.pop("HOTSWAP_CRASH_TRACE", None)
    if crash:
        e["HOTSWAP_CRASH_AT"] = crash
    if trace:
        e["HOTSWAP_CRASH_TRACE"] = trace
    args = [sys.executable, "-m", "tests.harness.crash_runner", env.root, op, ref or ""]
    if extra is not None:
        args.append(__import__("json").dumps(extra))
    return subprocess.run(args, cwd=ROOT, env=e, capture_output=True, text=True, timeout=120)


def fresh(offloaded: bool = False):
    e = Env(name="crash")
    e.start()
    e.add_collection("Games")
    c = e.make("Games", "g1", FILES, idle=40)
    before = e.snapshot_tree(c["path"])
    if offloaded:
        assert e.offload("g1")["state"] == "done"
    e.save_meta()
    return e, c, before


def points(op: str, offloaded: bool, extra=None):
    """Enumerate (name, count) of every crash point one clean run of `op` goes through."""
    e, c, _ = fresh(offloaded)
    trace = os.path.join(e.root, "trace.txt")
    r = child(e, op, "g1", extra, trace=trace)
    assert r.returncode == 0, r.stderr
    hits: dict[str, int] = {}
    for line in open(trace).read().split():
        hits[line] = hits.get(line, 0) + 1
    return hits


def consistent(e: Env):
    """Cross-checks that must hold after ANY recovery."""
    svc = e.svc
    assert svc.ctx.journal.unfinished() == [], "a transaction is still open after recovery"
    d = e.container("g1")
    locked = os.path.exists(d["path"]) and (os.lstat(d["path"]).st_mode & 0o777) == 0
    if d["state"] == "OFFLOADED":
        assert locked, "OFFLOADED but not locked"
    if d["state"] == "LOCAL":
        assert not locked, "LOCAL but still locked"
        for rel, st in e.files("g1").items():
            assert st in ("SYNCED", "NEW", "DIRTY"), (rel, st)


def finish_and_compare(e: Env, c, before):
    """Whatever state recovery left, bring everything back and prove no byte was lost."""
    e.svc.run_jobs()
    consistent(e)
    d = e.container("g1")
    if d["state"] != "LOCAL" or any(s in ("EVICTED", "RESTORING") for s in e.files("g1").values()):
        r = e.restore("g1")
        assert r.get("state") in ("done", None) or r.get("noop"), r
    e.svc.run_jobs()
    assert e.container("g1")["state"] == "LOCAL"
    assert e.snapshot_tree(c["path"]) == before, "tree differs from the original after crash + recovery"
    assert not (os.lstat(c["path"]).st_mode & 0o777) == 0


def _cases(op, offloaded, extra=None):
    out = []
    for name, n in sorted(points(op, offloaded, extra).items()):
        for i in range(1, n + 1):
            out.append(f"{name}#{i}")
    return out


OFFLOAD_CASES = _cases("offload", False, {})
RESTORE_CASES = _cases("restore", True)


def test_enumeration_found_points():
    assert any(c.startswith("evict.after_lock") for c in OFFLOAD_CASES)
    assert any(c.startswith("restore.") for c in RESTORE_CASES)
    assert len(OFFLOAD_CASES) >= 6 and len(RESTORE_CASES) >= 6


@pytest.mark.parametrize("crash", OFFLOAD_CASES)
def test_kill_during_offload(crash):
    e, c, before = fresh(False)
    r = child(e, "offload", "g1", {}, crash=crash)
    assert r.returncode == -9, (crash, r.returncode, r.stderr[-500:])
    e.restart()
    rep = e.svc.start()
    finish_and_compare(e, c, before)
    assert e.fd.violations == []


@pytest.mark.parametrize("crash", RESTORE_CASES)
def test_kill_during_restore(crash):
    e, c, before = fresh(True)
    r = child(e, "restore", "g1", crash=crash)
    assert r.returncode == -9, (crash, r.returncode, r.stderr[-500:])
    e.restart()
    e.svc.start()
    finish_and_compare(e, c, before)
    assert e.fd.violations == []


def _recovered_states(crash):
    e, c, before = fresh(False)
    r = child(e, "offload", "g1", {}, crash=crash)
    assert r.returncode == -9
    e.restart()
    rep = e.svc.start()
    return e, c, rep


def test_recovery_table_file_gone_marks_evicted():
    """Crash between unlink and DONE mark (row 'File absent, Drive copy matches -> mark DONE and EVICTED')."""
    e, c, rep = _recovered_states("evict.after_unlink#2")
    st = e.files("g1")
    assert "EVICTED" in st.values(), st
    assert rep["evict_done"] >= 1 or rep.get("resume_evict") is not None
    e.svc.run_jobs()
    # recovery either finished the eviction or left it PARTIAL: never LOCAL with a file missing
    d = e.container("g1")
    if d["state"] == "LOCAL":
        assert "EVICTED" not in e.files("g1").values()


def test_recovery_table_before_unlink_keeps_file_or_finishes():
    e, c, rep = _recovered_states("evict.before_unlink#1")
    e.svc.run_jobs()
    d = e.container("g1")
    assert d["state"] in ("LOCAL", "PARTIAL", "OFFLOADED")
    for rel, s in e.files("g1").items():
        if s in ("SYNCED",):
            assert os.path.exists(os.path.join(c["path"], rel)) or d["locked"]


def test_plan_survives_in_db_and_plan_file():
    e, c, rep = _recovered_states("evict.plan_file_written#1")
    n = e.svc.db.scalar("SELECT COUNT(*) FROM txns WHERE kind LIKE '%EVICT%'", (), 0)
    assert n >= 1
    plans = os.listdir(e.paths.plans_dir) if os.path.isdir(e.paths.plans_dir) else []
    assert plans, "readable plan JSON must exist before any delete"
