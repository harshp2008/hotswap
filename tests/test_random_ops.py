"""Seeded, model-based random test: random user and daemon operations, random SIGKILLs at crash points (a real
child process killed with kill -9), random Drive faults. After every step the real state is checked against an
in-memory model of what the user's files must be.

Invariants checked after every step:
  I1  the fake Drive saw no overwrite / removal without a history move (fd.violations empty)
  I2  every file of the model is recoverable: present locally with the model's bytes, or (only when it cannot be
      read locally) its row is EVICTED and the live Drive object has the model's MD5
  I3  a container that is OFFLOADED is locked (0000), a LOCAL one is not
  I4  after a restart + recovery: no open EVICT/RESTORE transaction, no EVICTING row, no stale stage folder
  I5  the sentinel folder outside the area is never touched (symlinks into it point from every container)
  End: everything is restored and every container's tree equals the model exactly.

A failure prints the seed and the step log. More seeds:  HOTSWAP_RANDOM_SEEDS=200 python3 -m pytest tests/test_random_ops.py
Reproduce one:  HOTSWAP_RANDOM_SEED=<seed> python3 -m pytest tests/test_random_ops.py -k one
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import stat
import subprocess
import sys

import pytest

from hotswap.errors import HotswapError
from hotswap.offload import MARKERS
from tests.conftest import sandbox_root
from tests.harness.env import Env

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
N_SEEDS = int(os.environ.get("HOTSWAP_RANDOM_SEEDS", "6"))
STEPS = int(os.environ.get("HOTSWAP_RANDOM_STEPS", "45"))

CRASH_POINTS = {
    "offload": ["evict.plan_committed", "evict.plan_file_written", "evict.after_evicting_marks", "evict.after_lock",
                "evict.before_unlink", "evict.after_unlink", "evict.after_batch_done", "manifest.after_tmp_written",
                "manifest.after_history_move", "manifest.after_rename", "upload.after_transfer"],
    "restore": ["restore.plan_committed", "restore.plan_file_written", "restore.after_plan_marks",
                "restore.after_download", "restore.after_verify", "restore.after_rename", "restore.after_done_mark",
                "restore.before_finish"],
    "sync": ["sync.before_upload", "upload.after_planned", "sync.after_upload", "upload.after_transfer",
             "history.after_op_planned", "history.after_move", "manifest.after_tmp_written", "manifest.after_history_move",
             "manifest.after_rename", "remote_delete.after_history_move"],
}
FAULT_OPS = ("upload", "download", "moveto", "copyto", "stat", "lsjson")


def md5(b: bytes) -> str:
    return hashlib.md5(b, usedforsecurity=False).hexdigest()


class Run:
    ENV_CFG: dict | None = None

    def __init__(self, seed: int):
        self.seed = seed
        self.rnd = random.Random(seed)
        self.log: list[str] = []
        self.e = Env(name=f"r{seed % 100000}", cfg=self.ENV_CFG)
        self.e.start()
        self.e.add_collection("Games")
        self.outside = os.path.join(self.e.root, "outside")
        os.makedirs(self.outside)
        with open(os.path.join(self.outside, "sentinel.txt"), "wb") as fh:
            fh.write(b"must never change")
        self.sentinel = self._outside_state()
        self.model: dict[str, dict[str, object]] = {}           # container path -> rel -> bytes | ("link", target)
        for i in range(3):
            files = {f"f{j}.bin": self.rnd.randbytes(self.rnd.randint(1, 6000)) for j in range(self.rnd.randint(1, 4))}
            files["deep/x/y.txt"] = self.rnd.randbytes(self.rnd.randint(0, 300))
            files["out-link"] = ("link", self.outside)
            c = self.e.make("Games", f"C{i}", files)
            self.model[c["path"]] = dict(files)
        self.n_new = 0

    # ---- helpers -------------------------------------------------------------------------------------------
    def _outside_state(self):
        out = {}
        for dp, _dn, fs in os.walk(self.outside):
            for f in fs:
                p = os.path.join(dp, f)
                st = os.lstat(p)
                out[p] = (st.st_mode, st.st_mtime_ns, st.st_ino, open(p, "rb").read())
        return out

    def row(self, path):
        return self.e.svc.db.one("SELECT * FROM containers WHERE path=? ORDER BY managed DESC", (path,))

    def accessible(self, path) -> bool:
        try:
            return os.lstat(path).st_mode & 0o500 == 0o500
        except FileNotFoundError:
            return False

    def settle(self):
        self.e.svc.db.exec("UPDATE containers SET last_change_seen = last_change_seen - 7200 "
                           "WHERE last_change_seen IS NOT NULL")
        self.e.clock.advance(minutes=11)

    def call(self, cmd, args):
        try:
            return self.e.svc.handle(cmd, args)
        except HotswapError as x:
            return {"refused": getattr(x, "code", type(x).__name__)}

    def maybe_fault(self):
        if self.rnd.random() < 0.15:
            op = self.rnd.choice(FAULT_OPS)
            self.e.fd.fail_next(op, count=self.rnd.randint(1, 2))
            self.log.append(f"  fault: next {op} fails")

    # ---- user operations (only on accessible, LOCAL containers: the user cannot open a locked folder) ----------------
    def local_container(self):
        cands = [p for p in self.model if self.accessible(p) and (self.row(p) or {"state": "?"})["state"] == "LOCAL"]
        return self.rnd.choice(cands) if cands else None

    def op_edit(self):
        p = self.local_container()
        files = [r for r, v in self.model.get(p, {}).items() if not isinstance(v, tuple)] if p else []
        if not files:
            return "edit: nothing"
        rel = self.rnd.choice(files)
        data = self.rnd.randbytes(self.rnd.randint(0, 5000))
        with open(os.path.join(p, rel), "wb") as fh:
            fh.write(data)
        self.model[p][rel] = data
        return f"edit {os.path.basename(p)}/{rel}"

    def op_add(self):
        p = self.local_container()
        if not p:
            return "add: nothing"
        self.n_new += 1
        rel = self.rnd.choice(["", "deep/", "new/"]) + f"n{self.n_new}.bin"
        data = self.rnd.randbytes(self.rnd.randint(0, 4000))
        os.makedirs(os.path.dirname(os.path.join(p, rel)), exist_ok=True)
        with open(os.path.join(p, rel), "wb") as fh:
            fh.write(data)
        self.model[p][rel] = data
        return f"add {os.path.basename(p)}/{rel}"

    def op_delete(self):
        p = self.local_container()
        files = [r for r, v in self.model.get(p, {}).items() if not isinstance(v, tuple)] if p else []
        if len(files) < 2:
            return "delete: nothing"
        rel = self.rnd.choice(files)
        os.unlink(os.path.join(p, rel))
        del self.model[p][rel]
        return f"delete {os.path.basename(p)}/{rel}"

    def op_rename(self):
        p = self.local_container()
        files = [r for r, v in self.model.get(p, {}).items() if not isinstance(v, tuple)] if p else []
        if not files:
            return "rename: nothing"
        rel = self.rnd.choice(files)
        self.n_new += 1
        new = f"renamed{self.n_new}.bin"
        os.rename(os.path.join(p, rel), os.path.join(p, new))
        self.model[p][new] = self.model[p].pop(rel)
        return f"rename {os.path.basename(p)}/{rel} -> {new}"

    # ---- daemon operations -------------------------------------------------------------------------------------
    def some_container(self):
        return self.rnd.choice(list(self.model))

    def op_pin(self):
        p = self.some_container()
        r = self.row(p)
        cmd = self.rnd.choice(["keep", "unkeep"])
        res = self.call(cmd, {"container": r["id"]})
        return f"{cmd} {os.path.basename(p)} -> {res.get('refused', 'ok')}"

    def op_offload(self):
        p = self.some_container()
        self.settle()
        return self._transfer("offload", p, {"force": True})

    def op_restore(self):
        p = self.some_container()
        return self._transfer("restore", p, {})

    def op_sync(self):
        self.settle()
        return self._transfer("sync", self.some_container(), {})

    def _transfer(self, op, p, extra):
        r = self.row(p)
        name = os.path.basename(p)
        if self.rnd.random() < 0.3:
            point = f"{self.rnd.choice(CRASH_POINTS[op])}#{self.rnd.randint(1, 2)}"
            rc, out = self.child(op, r["id"], extra, point)
            self.recover()
            return f"{op} {name} in a child killed at {point} -> rc {rc}"
        self.maybe_fault()
        if op == "offload":
            res = self.call("offload", {"container": r["id"], "wait": 60, **extra})
        elif op == "restore":
            res = self.call("restore", {"container": r["id"], "wait": 60})
        else:
            res = self.call("sync", {"container": r["id"], "force": True})
        self.e.fd._fail.clear()
        self.e.svc.run_jobs()
        return f"{op} {name} -> {res.get('refused') or res.get('state') or 'ok'}"

    def op_make_room(self):
        self.settle()
        self.maybe_fault()
        res = self.call("make-room", {"bytes": self.rnd.randint(1, 30000), "absolute": False, "wait": 60})
        self.e.fd._fail.clear()
        self.e.svc.run_jobs()
        return f"make-room -> {res.get('refused') or res.get('state')}"

    def op_tick(self):
        self.e.clock.advance(seconds=self.rnd.choice([60, 3600, 86400, 86400 * 8]))
        self.maybe_fault()
        try:
            self.e.svc.tick(force_scan=True)
        except HotswapError as x:
            self.e.fd._fail.clear()
            return f"tick -> {x}"
        self.e.fd._fail.clear()
        self.e.svc.run_jobs()
        return "tick"

    def op_reregister(self):
        p = self.local_container()
        if not p:
            return "reregister: nothing"
        r = self.row(p)
        a = self.call("unregister", {"container": r["id"]})
        b = self.call("register", {"path": p})
        return f"unregister/register {os.path.basename(p)} -> {a.get('refused', 'ok')}/{b.get('refused', 'ok')}"

    def op_restart(self):
        self.e.svc.close()
        self.recover()
        return "restart"

    # ---- crash child -----------------------------------------------------------------------------------------
    def child(self, op, cid, extra, point):
        self.e.save_meta()
        self.e.svc.close()
        env = dict(os.environ, PYTHONPATH=ROOT, HOTSWAP_SANDBOX=sandbox_root(), HOTSWAP_CRASH_AT=point)
        env.pop("HOTSWAP_CRASH_TRACE", None)
        args = [sys.executable, "-m", "tests.harness.crash_runner", self.e.root, op, cid, json.dumps(extra)]
        r = subprocess.run(args, cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
        if r.returncode not in (0, -9, 1):
            raise AssertionError(f"child failed: rc {r.returncode}\n{r.stderr[-2000:]}")
        if r.returncode == 1 and "Traceback" in r.stderr and "Refused" not in r.stderr and "Offline" not in r.stderr:
            raise AssertionError(f"child crashed with an exception:\n{r.stderr[-2000:]}")
        return r.returncode, r.stdout

    def recover(self):
        self.e.restart()
        self.e.start()
        self.e.svc.run_jobs()
        self.check_recovered()

    # ---- invariants ------------------------------------------------------------------------------------------
    def check_recovered(self):
        db = self.e.svc.db
        open_tx = [dict(t) for t in db.q("SELECT id, kind, status FROM txns WHERE status='PLANNED' AND kind IN "
                                         "('EVICT','RESTORE')")]
        assert open_tx == [], f"I4 open transactions after recovery: {open_tx}"
        ev = [dict(r) for r in db.q("SELECT container_id, rel FROM files WHERE state='EVICTING'")]
        assert ev == [], f"I4 EVICTING rows after recovery: {ev}"
        stage = os.path.join(self.e.area, ".hotswap-stage")
        left = os.listdir(stage) if os.path.isdir(stage) else []
        assert left == [], f"I4 stale stage after recovery: {left}"

    def check(self):
        e = self.e
        assert e.fd.violations == [], f"I1 {e.fd.violations}"
        assert self._outside_state() == self.sentinel, "I5 the folder outside the area changed"
        objs = e.fd.all_objects()
        for p, files in self.model.items():
            r = self.row(p)
            mode = stat.S_IMODE(os.lstat(p).st_mode)
            if r["state"] == "OFFLOADED":
                assert mode == 0, f"I3 {p} OFFLOADED but mode {mode:o}"
            if r["state"] == "LOCAL" and not r["attention"]:     # a container held for attention stays closed
                if mode == 0:
                    tx = [dict(t) for t in e.svc.db.q("SELECT id, kind, status, summary FROM txns WHERE container_id=? "
                                                       "ORDER BY id DESC LIMIT 4", (r["id"],))]
                    ops = [dict(o) for o in e.svc.db.q("SELECT * FROM oplog WHERE container_id=? ORDER BY id DESC LIMIT 4",
                                                       (r["id"],))]
                    fs = [dict(f) for f in e.svc.db.q("SELECT rel, state FROM files WHERE container_id=?", (r["id"],))]
                    raise AssertionError(f"I3 {p} LOCAL but locked (locked={r['locked']} saved={r['saved_mode']}) "
                                         f"txns {tx} files {fs} oplog {ops}")
            rows = {f["rel"]: f for f in e.svc.db.q("SELECT * FROM files WHERE container_id=?", (r["id"],))}
            for rel, want in files.items():
                full = os.path.join(p, rel)
                if self.accessible(p):
                    if isinstance(want, tuple):
                        if os.path.islink(full):
                            assert os.readlink(full) == want[1], f"I2 {full} link target"
                            continue
                    elif os.path.lexists(full):
                        with open(full, "rb") as fh:
                            assert fh.read() == want, f"I2 {full} has other bytes than the model"
                        continue
                f = rows.get(rel)
                assert f is not None, f"I2 {full} is neither local nor known to the database"
                ok_states = ("EVICTED",) if self.accessible(p) else ("EVICTED", "SYNCED")   # SYNCED: inside the lock
                if r["attention"]:                       # LOST after a listing that missed it: flagged, retried (B55)
                    ok_states += ("LOST",)
                if f["state"] not in ok_states:
                    from hotswap.lock import window
                    with window(p):
                        try:
                            st = os.lstat(full)
                            here = (st.st_size, st.st_mtime_ns, st.st_ino, stat.S_IMODE(st.st_mode),
                                    os.readlink(full) if stat.S_ISLNK(st.st_mode) else None)
                        except OSError as x:
                            here = repr(x)
                    raise AssertionError(f"I2 {full}: row {dict(f)} on disk {here}")
                if isinstance(want, tuple):
                    assert f["state"] in ok_states, f"I2 {full} link missing locally, row {f['state']}"
                    continue
                assert f["state"] in ok_states, f"I2 {full} not readable locally and row is {f['state']}"
                key = f"{e.svc.ctx.area_id}/{r['drive_path']}/{rel}"
                assert objs.get(key) == md5(want), f"I2 {full}: {f['state']} but Drive {key} md5 {objs.get(key)} != model"

    def finish(self):
        e = self.e
        e.fd._fail.clear()
        for p in self.model:
            r = self.row(p)
            if r["state"] != "LOCAL":
                res = self.call("restore", {"container": r["id"], "wait": 60})
                e.svc.run_jobs()
                assert self.row(p)["state"] == "LOCAL", (p, res, dict(self.row(p)))
        self.check()
        for p, files in self.model.items():
            got = e.snapshot_tree(p)
            for dp, dn, _fs in os.walk(p):                # os.walk lists a symlink to a folder under dirnames
                for d in dn:
                    if os.path.islink(os.path.join(dp, d)):
                        got[os.path.relpath(os.path.join(dp, d), p)] = ("link", os.readlink(os.path.join(dp, d)))
            got = {k: v for k, v in got.items() if k not in MARKERS and os.path.basename(k) != ".hotswap-manifest.json"}
            rid = self.row(p)["id"]
            diag = [dict(f) for f in e.svc.db.q("SELECT rel, state, type, link_target, error FROM files WHERE "
                                                 "container_id=?", (rid,)) if f["rel"] in set(files) ^ set(got)]
            assert got == files, f"final tree of {p} differs (rows {diag}): extra {sorted(set(got) - set(files))}, " \
                                 f"missing {sorted(set(files) - set(got))}, " \
                                 f"changed {sorted(k for k in files if k in got and got[k] != files[k])}"
        assert e.fd.violations == []

    OPS = [("op_edit", 3), ("op_add", 2), ("op_delete", 1), ("op_rename", 1), ("op_pin", 1), ("op_offload", 4),
           ("op_restore", 3), ("op_sync", 3), ("op_make_room", 1), ("op_tick", 2), ("op_reregister", 1),
           ("op_restart", 1)]

    def go(self, steps: int):
        names = [n for n, w in self.OPS for _ in range(w)]
        for i in range(steps):
            op = self.rnd.choice(names)
            msg = getattr(self, op)()
            states = " ".join(f"{os.path.basename(p)}:{(self.row(p) or {'state': '?'})['state']}/"
                              f"{stat.S_IMODE(os.lstat(p).st_mode):o}" for p in self.model)
            self.log.append(f"{i:3} {msg}   [{states}]")
            self.check()
        self.finish()


def run_seed(seed: int, steps: int = STEPS):
    r = None
    try:
        r = Run(seed)
        r.go(steps)
    except BaseException as x:
        log = "\n".join(r.log[-int(os.environ.get("HOTSWAP_RANDOM_LOG", "40")):]) if r else ""
        raise AssertionError(f"random ops failed with seed {seed} (reproduce: HOTSWAP_RANDOM_SEED={seed} "
                             f"python3 -m pytest tests/test_random_ops.py -k one)\n{log}\n{type(x).__name__}: {x}") from x
    finally:
        if r is not None:
            try:
                r.e.svc.close()
            except Exception:
                pass


SEED_BASE = int(os.environ.get("HOTSWAP_RANDOM_SEED_BASE", "1000"))


@pytest.mark.parametrize("seed", [SEED_BASE + i for i in range(N_SEEDS)])
def test_random_ops(seed):
    run_seed(seed)


@pytest.mark.skipif(not os.environ.get("HOTSWAP_RANDOM_SEED"), reason="set HOTSWAP_RANDOM_SEED to replay one seed")
def test_one():
    run_seed(int(os.environ["HOTSWAP_RANDOM_SEED"]))
