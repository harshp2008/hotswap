"""Integrity campaign, Stage 5: random operation sequences with faults, and the invariants I1-I7 after EVERY operation.

Built on tests/test_random_ops.py (its model, its crash children killed with kill -9 at crash points, its Drive faults).
Added here: bit rot that keeps size, time and inode; a program holding a file open while an offload is asked for;
the clock jumping back; a stale Drive listing during a restore; `hotswap verify`.

  I1  Drive saw no overwrite or removal without a history move.
  I2  every file of the model is recoverable: present with the model's bytes (or, for a rotten file, with the rotten
      bytes and a row that will never upload them), or EVICTED with the model's MD5 live on Drive.
  I3  OFFLOADED / PARTIAL / RESTORING containers are locked (0000) and LOCAL ones are open, outside a running job.
  I4  after every restart and recovery: no open EVICT / RESTORE transaction, no EVICTING row, no stale stage folder.
  I5  nothing outside the area changes (symlinks into an outside folder from every container).
  I6  no lying records. A SYNCED row whose file is there with the recorded size, time and inode has those bytes
      (rot aside: tracked, and never on Drive); its Drive object has the recorded MD5. An EVICTED row's file is gone
      and its Drive object has the recorded MD5. An UNVERIFIED row only in a container that is not LOCAL and carries
      ATTENTION. No Drive object anywhere (history included) holds rotten bytes.
  I7  an open LOCAL container has its own mode back and no leftover lock attribute; a container with a program
      holding a file open is never locked or deleted from.
  End: rotten files are found (verify reports them), repaired by an offload + restore, and every container's tree
      equals the model exactly.

Default: a few seeds in the normal suite. The campaign (thousands of seeds on every core) is
`python3 -m tests.harness.campaign --seeds 2000 --steps 60 --jobs 20 --out <file.jsonl>`.
Reproduce one seed:  HOTSWAP_IRANDOM_SEED=<seed> HOTSWAP_IRANDOM_STEPS=60 python3 -m pytest tests/test_integrity_random.py -k one
"""
from __future__ import annotations

import hashlib
import os
import stat

import pytest

from hotswap.lock import SAVED_MODE_XATTR, is_locked, window
from tests.test_random_ops import Run, md5

N_SEEDS = int(os.environ.get("HOTSWAP_IRANDOM_SEEDS", "4"))
STEPS = int(os.environ.get("HOTSWAP_IRANDOM_STEPS", "60"))
SEED_BASE = int(os.environ.get("HOTSWAP_IRANDOM_SEED_BASE", "500000"))


class _Null:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class IRun(Run):
    OPS = Run.OPS + [("op_rot", 2), ("op_inuse", 2), ("op_clock_back", 1), ("op_stale_restore", 1),
                     ("op_verify", 1)]

    def __init__(self, seed: int):
        super().__init__(seed)
        self.rotten: dict[str, dict[str, bytes]] = {p: {} for p in self.model}
        self.modes = {p: stat.S_IMODE(os.lstat(p).st_mode) for p in self.model}

    # ---- the new operations ------------------------------------------------------------------------------------
    def _synced_unchanged(self, p):
        """Files of an open LOCAL container whose row is SYNCED and whose stat is the recorded one."""
        r = self.row(p)
        rows = {f["rel"]: f for f in self.e.svc.db.q("SELECT * FROM files WHERE container_id=? AND state='SYNCED' "
                                                    "AND type='file' AND size>0", (r["id"],))}
        out = []
        for rel, v in self.model[p].items():
            f = rows.get(rel)
            if f is None or isinstance(v, tuple) or rel in self.rotten[p]:
                continue
            try:
                st = os.lstat(os.path.join(p, rel))
            except OSError:
                continue
            if (st.st_size, st.st_mtime_ns, st.st_ino) == (f["size"], f["mtime_ns"], f["inode"]):
                out.append(rel)
        return out

    def op_rot(self):
        """One flipped byte, size, mtime and inode kept: what bit rot, or a tool that restores the mtime, looks like."""
        p = self.local_container()
        cands = self._synced_unchanged(p) if p else []
        if not cands:
            return "rot: nothing"
        rel = self.rnd.choice(cands)
        full = os.path.join(p, rel)
        st = os.lstat(full)
        data = bytearray(open(full, "rb").read())
        i = self.rnd.randrange(len(data))
        data[i] ^= 1 << self.rnd.randrange(8)
        with open(full, "r+b") as fh:
            fh.write(bytes(data))
        os.utime(full, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.rotten[p][rel] = bytes(data)
        return f"rot {os.path.basename(p)}/{rel} (byte {i})"

    def op_inuse(self):
        p = self.local_container()
        files = [r for r, v in self.model.get(p, {}).items() if not isinstance(v, tuple)] if p else []
        if not files:
            return "inuse: nothing"
        rel = self.rnd.choice(files)
        r = self.row(p)
        before = {f["rel"]: f["state"] for f in self.e.svc.db.q("SELECT rel, state FROM files WHERE container_id=?",
                                                                (r["id"],))}
        self.e.handles.open(os.path.join(p, rel))
        try:
            self.settle()
            how = self.rnd.choice(["offload", "make-room"])
            if how == "offload":
                res = self.call("offload", {"container": r["id"], "force": True, "wait": 60})
                code = res.get("refused") or (res.get("error") or {}).get("code")
                other = ("pinned", "attention", "already_offloaded", "bad_state", "already_queued", "busy")
                assert code == "in_use" or code in other, f"I7 offload of a container in use was not refused: {res}"
            else:
                res = self.call("make-room", {"bytes": 10 ** 9, "absolute": False, "wait": 60})
            self.e.svc.run_jobs()
            after = {f["rel"]: f["state"] for f in self.e.svc.db.q("SELECT rel, state FROM files WHERE container_id=?",
                                                                   (r["id"],))}
            assert not is_locked(p), f"I7 a container in use was locked ({how})"
            gone = [k for k, s in after.items() if s in ("EVICTED", "EVICTING") and before.get(k) != s]
            assert gone == [], f"I7 files evicted from a container in use ({how}): {gone}"
        finally:
            self.e.handles.clear()
        return f"inuse {os.path.basename(p)}/{rel} + {how} -> refused"

    def op_clock_back(self):
        back = self.rnd.choice([300, 7200, 86400])
        self.clock_back_s = getattr(self, "clock_back_s", 0) + back
        self.e.clock.advance(seconds=-back)
        try:
            self.e.svc.tick(force_scan=True)
        except Exception as x:                        # noqa: BLE001 - the clock check may refuse; the state is checked
            return f"clock back -> {type(x).__name__}"
        self.e.svc.run_jobs()
        return "clock back"

    def op_stale_restore(self):
        cands = [p for p in self.model if (self.row(p) or {"state": "LOCAL"})["state"] != "LOCAL"]
        if not cands:
            return "stale restore: nothing"
        p = self.rnd.choice(cands)
        r = self.row(p)
        hide = self.rnd.choice([k for k in self.model[p]] or ["-"])
        real = self.e.fd.lsjson
        self.e.fd.lsjson = lambda path="", recursive=False: [x for x in real(path, recursive)
                                                             if not x.path.endswith("/" + hide) and x.path != hide]
        try:
            res = self.call("restore", {"container": r["id"], "wait": 60})
            self.e.svc.run_jobs()
        finally:
            self.e.fd.lsjson = real
        return f"restore {os.path.basename(p)} with {hide} missing from the listing -> " \
               f"{res.get('refused') or res.get('state')}"

    def op_verify(self):
        res = self.call("verify", {"all": True, "wait": 60})
        rep = (res.get("result") or {}).get("containers") or []
        for c in rep:
            rot = self.rotten.get(c["path"], {})
            bad = {f["path"] for f in c["files"] if f["status"] in ("MISMATCH", "UNREADABLE")}
            missed = [k for k in rot if k not in bad and self._still_rotten(c["path"], k)]
            assert not missed, f"I6 verify did not report rotten files of {c['container']}: {missed}"
        return f"verify -> {res.get('refused') or (res.get('result') or {}).get('ok')}"

    # ---- keep the model and the rot record in step with the base operations ------------------------------------
    def op_rename(self):
        """As the base op, but never a rotten file (its rot record would have to follow the new name)."""
        p = self.local_container()
        files = [r for r, v in self.model.get(p, {}).items() if not isinstance(v, tuple) and r not in self.rotten[p]] \
            if p else []
        if not files:
            return "rename: nothing"
        rel = self.rnd.choice(files)
        self.n_new += 1
        new = f"renamed{self.n_new}.bin"
        os.rename(os.path.join(p, rel), os.path.join(p, new))
        self.model[p][new] = self.model[p].pop(rel)
        return f"rename {os.path.basename(p)}/{rel} -> {new}"

    def op_reregister(self):
        p = self.local_container()
        if not p:
            return "reregister: nothing"
        r = self.row(p)
        a = self.call("unregister", {"container": r["id"]})
        b = self.call("register", {"path": p}) if "refused" not in a else {"refused": "skipped"}
        # D13: registered again, the folder keeps its identity and its rows: rot stays rot (still tracked)
        return f"unregister/register {os.path.basename(p)} -> {a.get('refused', 'ok')}/{b.get('refused', 'ok')}"

    def _still_rotten(self, p, rel) -> bool:
        full = os.path.join(p, rel)
        with window(p) if is_locked(p) else _Null():
            try:
                with open(full, "rb") as fh:
                    return fh.read() == self.rotten[p][rel]
            except OSError:
                return False

    def _forget_healed(self):
        for p, rot in self.rotten.items():
            for rel in list(rot):
                if rel not in self.model[p] or not self._still_rotten(p, rel):
                    del rot[rel]                           # edited, deleted or repaired by a restore

    # ---- invariants ---------------------------------------------------------------------------------------------
    def check(self):
        self._forget_healed()
        saved = {}
        objs = self.e.fd.all_objects()
        for p, rot in self.rotten.items():               # I2 with rot: the base check compares with the model,
            r = self.row(p)                               # so a rotten file is checked here and hidden from it
            for rel in rot:
                saved[(p, rel)] = self.model[p].pop(rel)
                f = self.e.svc.db.one("SELECT state FROM files WHERE container_id=? AND rel=?", (r["id"], rel))
                assert f is not None and f["state"] in ("SYNCED", "UNVERIFIED", "RESTORING"), \
                    f"I2/I6 a rotten file {p}/{rel} has row {f and f['state']}: it could be uploaded"
                key = f"{self.e.svc.ctx.area_id}/{r['drive_path']}/{rel}"
                assert objs.get(key) == md5(saved[(p, rel)]), f"I2 the good copy of rotten {p}/{rel} is not on Drive"
        try:
            super().check()
        finally:
            for (p, rel), v in saved.items():
                self.model[p][rel] = v
        self.check_records()
        self.check_modes()

    def check_records(self):
        e = self.e
        objs = e.fd.all_objects()
        rotten_md5 = {md5(b) for rot in self.rotten.values() for b in rot.values()}
        on_drive = rotten_md5 & set(objs.values())
        good = {md5(v) for files in self.model.values() for v in files.values() if not isinstance(v, tuple)}
        assert not (on_drive - good), f"I6 rotten bytes reached Drive: {on_drive - good}"
        for p in self.model:
            r = self.row(p)
            rows = e.svc.db.q("SELECT * FROM files WHERE container_id=?", (r["id"],))
            with window(p) if is_locked(p) else _Null():
                for f in rows:
                    full = os.path.join(p, f["rel"])
                    key = f"{e.svc.ctx.area_id}/{r['drive_path']}/{f['rel']}"
                    try:
                        st = os.lstat(full)
                    except FileNotFoundError:
                        st = None
                    if f["state"] == "UNVERIFIED":
                        assert r["state"] != "LOCAL" and r["attention"], \
                            f"I6 UNVERIFIED {full} in a {r['state']} container, attention {r['attention']}"
                    if f["type"] != "file":
                        continue
                    if f["state"] == "EVICTED":
                        assert st is None, f"I6 {full} is EVICTED but present"
                        assert objs.get(key) == f["drive_md5"], f"I6 EVICTED {full}: Drive {objs.get(key)} != {f['drive_md5']}"
                    if f["state"] == "SYNCED" and st is not None and stat.S_ISREG(st.st_mode) and \
                            (st.st_size, st.st_mtime_ns, st.st_ino) == (f["size"], f["mtime_ns"], f["inode"]):
                        with open(full, "rb") as fh:
                            got = hashlib.md5(fh.read(), usedforsecurity=False).hexdigest()
                        if f["rel"] not in self.rotten.get(p, {}):
                            assert got == f["drive_md5"], f"I6 SYNCED {full} holds other bytes than recorded"
                        assert objs.get(key) == f["drive_md5"], f"I6 SYNCED {full}: Drive {objs.get(key)} != recorded"

    def check_modes(self):
        for p in self.model:
            r = self.row(p)
            if r["state"] == "LOCAL" and not is_locked(p) and not r["attention"]:
                mode = stat.S_IMODE(os.lstat(p).st_mode)
                assert mode == self.modes[p], f"I7 {p} came back with mode {mode:o}, was {self.modes[p]:o}"
                try:
                    os.getxattr(p, SAVED_MODE_XATTR, follow_symlinks=False)
                    raise AssertionError(f"I7 {p} is open but still carries {SAVED_MODE_XATTR}")
                except OSError:
                    pass
            if r["state"] in ("PARTIAL", "OFFLOADED", "RESTORING") and not r["attention"]:
                assert is_locked(p), f"I3 {p} is {r['state']} but open"

    # ---- the end: rot is found and repaired, then the base end check -------------------------------------------
    def finish(self):
        self.e.fd._fail.clear()
        # past every clock jump back (a change "in the future" is active) and then past the idle threshold
        self.e.clock.advance(seconds=getattr(self, "clock_back_s", 0) + 2 * 86400)
        self._forget_healed()
        for p, rot in self.rotten.items():
            if not rot:
                continue
            r = self.row(p)
            self.call("unkeep", {"container": r["id"]})
            self.call("scan", {})                         # unkeep removed the marker: a deletion the scan must see
            r = self.row(p)
            if r["attention"] == "mass_delete":            # the user confirms the deletions the guard held back
                self.call("resolve", {"container": r["id"], "action": "confirm_delete"})
                self.e.svc.run_jobs()
                r = self.row(p)
            off = None
            if r["state"] == "LOCAL" and not is_locked(p):
                self.settle()
                off = self.call("offload", {"container": r["id"], "force": True, "wait": 60})
                self.e.svc.run_jobs()
            for _ in range(3):
                self.call("restore", {"container": r["id"], "wait": 60})
                self.e.svc.run_jobs()
                if self.row(p)["state"] == "LOCAL":
                    break
            self._forget_healed()
            assert not self.rotten[p], f"rot in {p} was not repaired: {sorted(self.rotten[p])} offload {off} attention {self.row(p)['attention']} " \
                                       f"rows {[dict(f) for f in self.e.svc.db.q('SELECT rel,state,error FROM files WHERE container_id=?', (r['id'],))]}"
        for p in self.model:                              # a LOST file (stale listing) needs one more restore
            for _ in range(2):
                r = self.row(p)
                if r["state"] == "LOCAL" and not r["attention"]:
                    break
                self.call("restore", {"container": r["id"], "wait": 60})
                self.e.svc.run_jobs()
        super().finish()


def run_seed(seed: int, steps: int = STEPS):
    r = None
    try:
        r = IRun(seed)
        r.go(steps)
        return r
    except BaseException as x:
        log = "\n".join(r.log[-int(os.environ.get("HOTSWAP_RANDOM_LOG", "40")):]) if r else ""
        raise AssertionError(f"integrity random ops failed with seed {seed} (reproduce: HOTSWAP_IRANDOM_SEED={seed} "
                             f"HOTSWAP_IRANDOM_STEPS={steps} python3 -m pytest tests/test_integrity_random.py -k one)"
                             f"\n{log}\n{type(x).__name__}: {x}") from x
    finally:
        if r is not None:
            try:
                r.e.svc.close()
            except Exception:                              # noqa: BLE001
                pass


@pytest.mark.parametrize("seed", [SEED_BASE + i for i in range(N_SEEDS)])
def test_integrity_random_ops(seed):
    run_seed(seed)


@pytest.mark.skipif(not os.environ.get("HOTSWAP_IRANDOM_SEED"), reason="set HOTSWAP_IRANDOM_SEED to replay one seed")
def test_one():
    run_seed(int(os.environ["HOTSWAP_IRANDOM_SEED"]))
