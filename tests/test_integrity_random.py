"""Integrity campaign, Stage 5: random operation sequences with faults, and the invariants I1-I9 after EVERY operation.

Built on tests/test_random_ops.py (its model, its crash children killed with kill -9 at crash points, its Drive faults).
Added here: bit rot that keeps size, time and inode; a program holding a file open while an offload is asked for;
the clock jumping back; a stale Drive listing during a restore; `hotswap verify`; a second daemon with another
database (Q2: nothing local is deleted while its heartbeat is fresh); the clock jumping forward (Q4: no automatic
offload in the pause); the manifest deleted by hand and rewritten (Q5); a forward clock fault that stays, its
correction, and a jump across a reboot that cannot be classified (clock offset, D58 to D62); `touch`; a folder
unmarked with 'delete from Drive' (D63); a sync typed while the daemon's own sync of that container runs (B82);
a version put back from the history while it runs (B84), and the file saved again while that waits (B90); a file saved
while the date is ahead (B83); each of the nine other commands that change containers beside that sync (B85 to B89).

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
  I8  no automatic offload picks a container whose TRUE idle time is under idle_days. The harness knows how far it has
      set the wall clock from the time that really passed, so it knows when every stamp was really written.
  I9  no history version is purged before keep_days of TRUE time, no delete grace (a file you deleted, or a whole
      container) ends before delete_grace_hours of TRUE time, and neither happens in a clock pause. Both limits are
      short here (5 days, 72 h) and max_gb is far away, so that only keep_days purges.
  End: rotten files are found (verify reports them), repaired by an offload + restore, and every container's tree
      equals the model exactly.

Default: a few seeds in the normal suite. The campaign (thousands of seeds on every core) is
`python3 -m tests.harness.campaign --seeds 2000 --steps 60 --jobs 20 --out <file.jsonl>`.
Reproduce one seed:  HOTSWAP_IRANDOM_SEED=<seed> HOTSWAP_IRANDOM_STEPS=60 python3 -m pytest tests/test_integrity_random.py -k one
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
import threading

import pytest

from hotswap import faults, golive, heartbeat, safepath, service
from hotswap.config import resolve_paths
from hotswap.errors import HotswapError, Refused
from hotswap.events import Asker, asked_by
from hotswap.lock import SAVED_MODE_XATTR, is_locked, window
from hotswap.service import Service
from hotswap.util import parse_ts_name
from tests.harness.overlap import AUTO, POINTS as OVERLAP_POINTS, RESTORE_POINTS, TYPED, Pair
from tests.test_random_ops import Run, md5

DAY = 86400
NINE = ("scan", "rebuild", "hook", "keep", "unkeep", "undo", "unregister", "resolve", "register")
SIGNALS = ("registered_at", "last_launch", "last_active", "last_edit", "last_git", "last_touch", "last_restore_end")
SLACK_DAYS = 0.05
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
                     ("op_verify", 1), ("op_second_daemon", 1), ("op_clock_forward", 1), ("op_lose_manifest", 1),
                     ("op_use", 2), ("op_clock_fault", 1), ("op_clock_correct", 1), ("op_clock_unclassified", 1),
                     ("op_drop_container", 1), ("op_leftover", 1), ("op_overlap_sync", 2),
                     ("op_overlap_restore", 2), ("op_future_save", 1), ("op_overlap_command", 3),
                     ("op_restore_save", 2), ("op_planned_use", 2), ("op_ack", 1), ("op_client_gone", 2),
                     ("op_restore_held", 2)]
    ENV_CFG = {"history": {"keep_days": 5.0}, "sync": {"delete_grace_hours": 72.0}}

    def __init__(self, seed: int):
        super().__init__(seed)
        self.rotten: dict[str, dict[str, bytes]] = {p: {} for p in self.model}
        self.modes = {p: stat.S_IMODE(os.lstat(p).st_mode) for p in self.model}
        self.eras = [(float("-inf"), 0.0)]     # (true time it began, wall minus true)
        self.seen: dict = {}                   # (container, signal) -> (stamp, true time it was written)
        self.early: list = []                  # I8 violations
        self.faults: list = []                 # forward faults not yet corrected
        self.n_mtime = 0
        self.born: dict = {}                   # history object -> true time it was moved there
        self.due: dict = {}                    # a deletion on record -> true time its grace began
        self.removed_early: list = []          # I9 violations
        self.n_purged = self.n_expired = self.n_whole = self.n_drop = 0
        self._note()
        self._watch()
        self._watch_drive()

    # ---- Drive removals by age (I9) -----------------------------------------------------------------------------
    def _written(self, key: str) -> float:
        return self._truth(parse_ts_name(key.split("/.history/", 1)[1].split("/", 1)[0]))

    def _check_removal(self, what: str, since: float, limit: float):
        waited = self._true_now() - since
        if waited < limit - SLACK_DAYS * DAY:
            self.removed_early.append((what, f"after {waited / DAY:.2f} d of {limit / DAY:.2f} d"))
        if self.e.svc.ctx.clock_guard.paused():
            self.removed_early.append((what, "in a clock pause"))

    def _check_expiry(self, history_key: str):
        """A move into history that is a REMOVAL (not a replace) is a delete grace ending."""
        db = self.e.svc.db
        op = db.one("SELECT * FROM remote_ops WHERE history_rel=?", (history_key.split("/", 1)[1],))
        if op is None or op["kind"] != "REMOVE":
            return
        self._note()
        rel = op["rel"]
        since = None
        for t in self.e.svc.ctx.journal.unfinished("REMOTE_DELETE"):
            params = json.loads(t["params_json"] or "{}")
            if params.get("whole_container") and rel.startswith(params["drive_path"] + "/"):
                since = self.due[("txn", t["id"])]
                self.n_whole += 1
        if since is None:
            c = db.one("SELECT * FROM containers WHERE substr(?, 1, length(drive_path) + 1) = drive_path || '/'", (rel,))
            f = db.one("SELECT * FROM files WHERE container_id=? AND rel=?", (c["id"], rel[len(c["drive_path"]) + 1:]))
            assert f["state"] == "USER_DELETED", f"a removal of {rel}, whose row is {f['state']}"
            since = self.due[("file", f["id"], f["deleted_at"])]
        self.n_expired += 1
        self._check_removal(f"delete grace of {rel}", since, self.e.cfg.sync.delete_grace_hours * 3600)

    def _watch_drive(self):
        fd = self.e.fd                                        # the same object over every restart
        move, trash = fd.moveto, fd.trash

        def moveto(src, dst):
            if "/.history/" in dst:
                try:
                    self._check_expiry(dst)
                except Exception as x:                        # noqa: BLE001 - never lost inside the daemon
                    self.removed_early.append(("could not be judged", dst, repr(x)))
            move(src, dst)
            if "/.history/" in dst:
                self.born[dst] = self._true_now()

        def trash_(path):
            if "/.history/" in path:
                born = self.born.get(path)
                self.n_purged += 1
                self._check_removal(f"purge of {path}", self._written(path) if born is None else born,
                                    self.e.cfg.history.keep_days * DAY)
            trash(path)

        fd.moveto, fd.trash = moveto, trash_

    # ---- the true time (I8) -------------------------------------------------------------------------------------
    def _true_now(self) -> float:
        return self.e.clock.now() - self.eras[-1][1]

    def _truth(self, stamp: float) -> float:
        """When a stamp was really written: the newest stretch of the clock that could have produced it."""
        for i in range(len(self.eras) - 1, -1, -1):
            start, delta = self.eras[i]
            end = self.eras[i + 1][0] if i + 1 < len(self.eras) else self._true_now()
            if start - 1 <= stamp - delta <= end + 1:
                return stamp - delta
        return min(self._true_now(), stamp - self.eras[-1][1])

    def _note(self):
        for r in self.e.svc.db.q("SELECT * FROM containers"):
            for col in SIGNALS:
                v = r[col]
                if v is not None and self.seen.get((r["id"], col), (None,))[0] != v:
                    self.seen[(r["id"], col)] = (v, self._truth(v))
        for f in self.e.svc.db.q("SELECT id, deleted_at FROM files WHERE state='USER_DELETED' AND deleted_at IS NOT NULL"):
            key = ("file", f["id"], f["deleted_at"])
            if key not in self.due:
                self.due[key] = self._truth(f["deleted_at"])
        for t in self.e.svc.db.q("SELECT id, created_at FROM txns WHERE kind='REMOTE_DELETE'"):
            if ("txn", t["id"]) not in self.due:
                self.due[("txn", t["id"])] = self._truth(t["created_at"])

    def _true_idle(self, cid: str) -> float:
        self._note()
        r = self.e.svc.db.one("SELECT * FROM containers WHERE id=?", (cid,))
        used = [self.seen[(cid, col)][1] for col in SIGNALS if r[col] is not None]
        return (self._true_now() - max(used)) / DAY

    def _watch(self):
        engine = self.e.svc.offload_engine
        real = engine.offload

        def offload(cid, files=None, **kw):
            if kw.get("who") == "auto" and kw.get("rules") != "crash_recovery":   # the cleaner's own pick
                idle = self._true_idle(cid)
                if idle < self.e.cfg.eviction.idle_days - SLACK_DAYS:
                    self.early.append((self.e.svc.ctx.row(cid)["name"], round(idle, 2), kw.get("rules")))
            return real(cid, files, **kw)

        engine.offload = offload

    def recover(self):
        super().recover()
        self._watch()

    def settle(self):
        """Past the quiet window. Not by moving `last_change_seen` back as the base does: that can put it into a stretch
        the wall clock skipped over, a value the daemon never writes (and reads as "just changed")."""
        self.e.svc.db.exec("UPDATE containers SET last_change_seen = NULL")
        self.e.clock.advance(minutes=11)

    def _wall_step(self, seconds: float):
        """The wall clock alone is set (a fault, or its correction): no time passes."""
        self._note()
        at, delta = self._true_now(), self.eras[-1][1] + seconds
        self.e.clock.step(seconds=seconds)
        self.eras.append((at, delta))

    def _pass_tick(self, *, low: bool = False):
        """A minute passes and the daemon ticks; `low`: the area is full, so the cleaner takes what it may."""
        extra = self.e.space.extra
        if low:
            self.e.space.extra = self.e.capacity
        try:
            self.e.clock.advance(seconds=61)
            self.e.svc.tick(force_scan=True)
            self.e.svc.run_jobs()
        finally:
            self.e.space.extra = extra

    # ---- files carry the wall clock's time, as on a real system ------------------------------------------------
    def _stamp_file(self, msg: str):
        if ": nothing" not in msg:
            name, rel = msg.split(" ", 1)[1].split("/", 1)
            self.n_mtime += 1
            ns = int(self.e.clock.now() * 1e9) + self.n_mtime
            os.utime(os.path.join(self.e.area, "Games", name, rel), ns=(ns, ns))
        return msg

    def op_edit(self):
        return self._stamp_file(super().op_edit())

    def op_add(self):
        return self._stamp_file(super().op_add())

    def op_use(self):
        p = self.some_container()
        res = self.call("touch", {"container": self.row(p)["id"]})
        return f"touch {os.path.basename(p)} -> {res.get('refused', 'ok')}"

    def op_drop_container(self):
        """A folder outside the model is registered, synced and unmarked with 'delete from Drive' (D22's grace)."""
        self.n_drop += 1
        p = os.path.join(self.e.area, "Games", f"drop{self.n_drop}")
        os.makedirs(p)
        full = os.path.join(p, "d.bin")
        with open(full, "wb") as fh:
            fh.write(self.rnd.randbytes(100))
        ns = int(self.e.clock.now() * 1e9)
        os.utime(full, ns=(ns, ns))
        res = self.call("register", {"path": p})
        if "refused" in res:
            return f"drop: register -> {res['refused']}"
        cid = res["container"]["id"]
        self.settle()
        self.call("sync", {"container": cid, "force": True})
        self.e.svc.run_jobs()
        res = self.call("unregister", {"container": cid, "delete_from_drive": True})
        if "refused" not in res:                              # the user then deletes the local folder
            for name in os.listdir(p):
                os.unlink(os.path.join(p, name))
            os.rmdir(p)
        return f"drop drop{self.n_drop} -> {res.get('refused', 'ok')}"

    # ---- an interrupted upload whose file is gone before the next scan (B69, D70) -------------------------------------
    def op_leftover(self):
        p = self.local_container()
        if not p or self.row(p)["attention"]:
            return "leftover: nothing"
        r = self.row(p)
        self.n_new += 1
        rel = f"left{self.n_new}.bin"
        full = os.path.join(p, rel)
        data = self.rnd.randbytes(self.rnd.randint(1, 4000))
        with open(full, "wb") as fh:
            fh.write(data)
        self._stamp_file(f"add {os.path.basename(p)}/{rel}")
        self.settle()
        point = self.rnd.choice(["upload.after_planned", "upload.after_transfer", "sync.after_upload"]) + "#1"
        key = f"{self.e.svc.ctx.area_id}/{r['drive_path']}/{rel}"      # before the child: it closes our database
        rc, _out = self.child("sync", r["id"], {}, point)
        was = self.e.fd.all_objects().get(key)
        new = os.path.join(p, f"kept{self.n_new}.bin") if self.rnd.random() < 0.5 else \
            os.path.join(self.e.root, f"gone{self.n_new}.bin")
        os.rename(full, new)                                   # renamed, or taken out of the area: deleted for hotswap
        what = "renamed" if new.startswith(p) else "deleted"
        if what == "renamed":
            self.model[p][os.path.basename(new)] = data
        self.recover()
        for _ in range(2):
            self.e.clock.advance(seconds=61)
            self.e.svc.tick(force_scan=True)
            self.e.svc.run_jobs()
        msg = f"leftover {os.path.basename(p)}/{rel}, killed at {point} -> rc {rc}, {what}"
        row = self.row(p)
        f = self.e.svc.db.one("SELECT state FROM files WHERE container_id=? AND rel=?", (r["id"], rel))
        if f is not None or row["attention"]:                  # it had been recorded after all, or the container is held
            return msg + f" ({f['state'] if f is not None else row['attention']})"
        objs = self.e.fd.all_objects()
        assert key not in objs, f"B69 {msg}: the object is still on Drive and nothing names it"
        assert not self.e.svc.db.q("SELECT * FROM uploads WHERE rel=?", (key.split("/", 1)[1],)), f"B69 {msg}: entry left"
        if was == md5(data):
            assert any("/.history/" in k and k.endswith("/" + rel) and v == was for k, v in objs.items()), f"B69 {msg}: lost"
            msg += " (cleared)"
        return msg

    # ---- a sync typed while the daemon syncs, and the other way round (B82) -------------------------------------------
    def op_overlap_sync(self):
        p = self.local_container()
        files = [r for r, v in self.model.get(p, {}).items() if not isinstance(v, tuple) and r not in self.rotten[p]
                 and os.path.lexists(os.path.join(p, r))] if p else []
        if not files:
            return "overlap: nothing"
        rel, name = self.rnd.choice(files), os.path.basename(p)

        def edit():
            data = self.rnd.randbytes(self.rnd.randint(1, 5000))
            with open(os.path.join(p, rel), "wb") as fh:
                fh.write(data)
            self.model[p][rel] = data
            self._stamp_file(f"edit {name}/{rel}")
        edit()
        self.settle()
        first, point = self.rnd.choice([AUTO, TYPED]), self.rnd.choice(OVERLAP_POINTS)
        self.call("scan", {})
        self.maybe_fault()
        twins = set(self.e.fd.duplicates)
        pair = Pair(self.e, self.row(p)["id"], first=first, point=point, patience=0.05)
        try:
            pair.run(edit)
        finally:
            pair.undo()
            self.e.fd._fail.clear()
        msg = f"overlap {name}/{rel}, the {first} sync first, {'held at' if pair.was_held else 'never at'} {point}"
        assert pair.syncs["most"] <= 1, f"B82 {msg}: {pair.syncs['most']} syncs of one container at once"
        assert self.e.fd.duplicates == twins, f"B82 {msg}: two objects of one name: {self.e.fd.duplicates - twins}"
        objs = set(self.e.fd.all_objects().values())
        gone = {k: m - objs for k, m in pair.live.items() if not k.endswith(".hotswap-manifest.json") and m - objs}
        assert not gone, f"B82 {msg}: live on Drive during it, and now neither live nor in the history: {gone}"
        self.e.svc.run_jobs()
        return msg

    # ---- history-restore while the daemon syncs, and the other way round (B84) ------------------------------------------
    def op_overlap_restore(self):
        p = self.local_container()
        r = self.row(p) if p else None
        olds = [v for v in self.call("history-list", {"container": r["id"]}).get("versions", [])
                if isinstance(self.model[p].get(v["path"][len(r["drive_path"]) + 1:]), bytes)] if p else []
        olds = [v for v in olds if v["path"][len(r["drive_path"]) + 1:] not in self.rotten[p]
                and os.path.lexists(os.path.join(p, v["path"][len(r["drive_path"]) + 1:]))]
        if not olds:
            return "overlap-restore: nothing"
        v, name = self.rnd.choice(olds), os.path.basename(p)
        rel = v["path"][len(r["drive_path"]) + 1:]
        old = self.e.fd.peek(next(k for k, m in self.e.fd.all_objects().items() if m == v["md5"]))
        new, full = self.rnd.randbytes(self.rnd.randint(1, 5000)), os.path.join(p, rel)
        with open(full, "wb") as fh:
            fh.write(new)
        self.model[p][rel] = new
        self._stamp_file(f"edit {name}/{rel}")
        self.settle()
        self.call("scan", {})
        self.maybe_fault()
        first = self.rnd.choice([AUTO, TYPED])
        point = self.rnd.choice(OVERLAP_POINTS if first == AUTO else RESTORE_POINTS)
        twins = set(self.e.fd.duplicates)
        pair = Pair(self.e, r["id"], first=first, point=point, patience=0.05, typed=lambda: self.e.svc.handle(
            "history-restore", {"container": r["id"], "path": rel, "version": v["version"], "replace_local": True}))
        saved = self.rnd.randbytes(self.rnd.randint(1, 5000)) if first == AUTO and self.rnd.random() < 0.5 else None
        typed, sign = threading.Event(), self.e.svc._local_sign

        def sign_(*a):
            try:
                return sign(*a)
            finally:
                typed.set()

        def save():                                            # B90: while the restore waits, not before it was typed
            nonlocal saved
            while pair.was_held and not typed.wait(0.01) and TYPED not in pair.out:
                pass
            if saved is None or not pair.was_held:
                saved = None
                return
            with open(full, "wb") as fh:
                fh.write(saved)
        self.e.svc._local_sign = sign_
        try:
            pair.run(lambda: None, then=save)
        finally:
            del self.e.svc._local_sign
            pair.undo()
            self.e.fd._fail.clear()
        if saved is not None:
            self._stamp_file(f"edit {name}/{rel}")
        with open(full, "rb") as fh:
            now = fh.read()
        res = pair.out[TYPED]
        msg = f"overlap-restore {name}/{rel}, the {first} one first, {'held at' if pair.was_held else 'never at'} {point} -> " \
              f"{res.get('local_outcome') or res.get('raised')}"
        if saved is not None:
            msg += ", saved while it waited"
            assert now == saved, f"B90 {msg}: the save is gone"
        else:
            assert now == old if res.get("local_outcome") == "placed" else now in (old, new), f"B84 {msg}: other bytes on the disk"
        self.model[p][rel] = now
        refused = first == AUTO and "Refused" in str(res.get("raised"))          # an answer at once is not running beside it
        assert refused or not (pair.was_held and pair.overtook), f"B84 {msg}: one ran beside the other"
        assert self.e.fd.duplicates == twins, f"B84 {msg}: two objects of one name: {self.e.fd.duplicates - twins}"
        objs = set(self.e.fd.all_objects().values())
        gone = {k: m - objs for k, m in pair.live.items() if not k.endswith(".hotswap-manifest.json") and m - objs}
        assert not gone, f"B84 {msg}: live on Drive during it, and now neither live nor in the history: {gone}"
        self.e.svc.run_jobs()
        if "raised" in res:                                    # cut short between the move and the copy: the operation stays
            opened = "SELECT * FROM remote_ops WHERE status IN ('PLANNED','MOVED') AND rel=?"          # open, and the next
            self._pass_tick()                                  # tick puts the recorded copy back or uploads it (D67, B79)
            assert not self.e.svc.db.q(opened, (v["path"],)), f"B84 {msg}: the next tick did not finish the operation"
        return msg

    # ---- the nine other commands beside the daemon's sync (B85 to B89) ---------------------------------------------------
    def op_overlap_command(self):
        p = self.local_container()
        if not p:
            return "overlap-command: nothing"
        what, first = self.rnd.choice(NINE), self.rnd.choice([AUTO, TYPED])
        svc, r, name = self.e.svc, self.row(p), os.path.basename(p)
        cid, after = r["id"], []
        files = [x for x, v in self.model[p].items() if not isinstance(v, tuple) and x not in self.rotten[p]
                 and os.path.lexists(os.path.join(p, x))]
        if files:                                              # so that the sync has something to do
            rel, data = self.rnd.choice(files), self.rnd.randbytes(self.rnd.randint(1, 5000))
            with open(os.path.join(p, rel), "wb") as fh:
                fh.write(data)
            self.model[p][rel] = data
            self._stamp_file(f"edit {name}/{rel}")
        self.settle()
        self.call("scan", {})
        between = lambda: None                                 # noqa: E731
        args, inside = {"container": cid}, (svc.ctx, "state_changed")
        if what == "scan":
            args, inside = {}, (svc.catalog, "detect_moves")
        elif what == "rebuild":
            args, inside = {}, (svc.catalog, "check_names")
        elif what == "hook":
            hk = svc.ctx.hooks
            os.makedirs(hk.dir_for(cid), exist_ok=True)
            with open(hk.script_path(cid, "onboard"), "w") as fh:
                fh.write(f"#!/bin/sh\n# {self.rnd.random()}\n")      # never approved, so it never runs
            args, inside = {"op": "upload", "container": cid}, (hk, "upload_meta")
        elif what == "undo":
            os.rename(p, p + "-x")
            self.call("scan", {})
            e = svc.db.one("SELECT id FROM oplog WHERE kind='rename' AND container_id=? ORDER BY id DESC", (cid,))
            args, inside = {"id": e["id"]}, (svc.catalog, "move_back")

            def back():
                now = svc.ctx.row(cid)["path"]
                if now != p:
                    os.rename(now, p)
                    self.call("scan", {})
            after.append(back)
        elif what == "unregister":
            def again():
                if not svc.ctx.row(cid)["managed"]:
                    res = self.call("register", {"path": p})
                    assert "refused" not in res, f"{p} cannot be registered again: {res}"
            after.append(again)
        elif what == "resolve":
            if r["attention"]:
                return f"overlap-command resolve {name}: nothing"
            args = {"container": cid, "action": "clear"}

            def flag():
                svc.db.update("containers", "id", cid, attention="mass_delete")
            between = flag
            if first == TYPED:
                flag()
                between = lambda: None                         # noqa: E731
            inside = (svc.ctx.oplog, "record")

            def unflag():
                if svc.ctx.row(cid)["attention"] == "mass_delete":
                    self.call("resolve", args)
            after.append(unflag)
        elif what == "register":
            self.n_drop += 1
            q = os.path.join(self.e.area, "Games", f"drop{self.n_drop}")
            os.makedirs(q)
            with open(os.path.join(q, "d.bin"), "wb") as fh:
                fh.write(self.rnd.randbytes(100))
            args, inside = {"path": q}, (svc.catalog, "collection_for")

            def drop():
                c = svc.db.one("SELECT id FROM containers WHERE path=?", (q,))
                if c is None:
                    return
                self.settle()
                self.call("sync", {"container": c["id"], "force": True})
                svc.run_jobs()
                if "refused" not in self.call("unregister", {"container": c["id"]}):
                    for n in os.listdir(q):
                        os.unlink(os.path.join(q, n))
                    os.rmdir(q)
            after.append(drop)
        point = self.rnd.choice(OVERLAP_POINTS)
        obj, method = inside
        real = getattr(obj, method)
        if first == TYPED:
            point = "campaign.inside"

            def passing(*a, **kw):
                faults.crashpoint(point)
                return real(*a, **kw)
            setattr(obj, method, passing)
        self.maybe_fault()
        twins = set(self.e.fd.duplicates)
        pair = Pair(self.e, cid, first=first, point=point, patience=0.05, typed=lambda: svc.handle(what, args))
        try:
            pair.run(between)
        finally:
            pair.undo()
            if first == TYPED:
                delattr(obj, method)
            self.e.fd._fail.clear()
        res = pair.out[TYPED]
        msg = f"overlap-command {what} {name}, the {first} one first, {'held at' if pair.was_held else 'never at'} {point} -> " \
              f"{str(res.get('raised', 'ok'))[:60]}"
        assert "IntegrityError" not in str(pair.out), f"B85 {msg}: {pair.out}"
        refused = first == AUTO and "Refused" in str(res.get("raised"))          # an answer at once is not running beside it
        same = first == AUTO and res.get("unchanged")                           # keep / unkeep with nothing to change
        assert refused or same or not (pair.was_held and pair.overtook), f"B85-B89 {msg}: one ran beside the other: {pair.out}"
        assert self.e.fd.duplicates == twins, f"B87 {msg}: two objects of one name: {self.e.fd.duplicates - twins}"
        objs = set(self.e.fd.all_objects().values())
        gone = {k: m - objs for k, m in pair.live.items() if not k.endswith(".hotswap-manifest.json") and m - objs}
        assert not gone, f"{msg}: live on Drive during it, and now neither live nor in the history: {gone}"
        svc.run_jobs()
        for f in after:
            f()
        assert self.row(p) is not None and self.row(p)["id"] == cid and self.row(p)["managed"], f"{msg}: not the same container"
        return msg

    # ---- saved while a history-restore is at work (B91) -------------------------------------------------------------------
    def op_restore_save(self):
        p = self.local_container()
        r = self.row(p) if p else None
        olds = [(v, v["path"][len(r["drive_path"]) + 1:]) for v in
                self.call("history-list", {"container": r["id"]}).get("versions", [])] if p else []
        olds = [(v, rel) for v, rel in olds if isinstance(self.model[p].get(rel), bytes) and rel not in self.rotten[p]
                and os.path.lexists(os.path.join(p, rel))]
        if not olds:
            return "restore-save: nothing"
        (v, rel), name, svc = self.rnd.choice(olds), os.path.basename(p), self.e.svc
        full, was, saved = os.path.join(p, rel), self.model[p][rel], self.rnd.randbytes(self.rnd.randint(1, 5000))
        old = self.e.fd.peek(next(k for k, m in self.e.fd.all_objects().items() if m == v["md5"]))
        moment, renamed, done = self.rnd.choice(["before", "during", "replace"]), self.rnd.random() < 0.5, []
        self.maybe_fault()

        def save():
            if done:
                return
            done.append(1)
            if renamed:
                tmp = os.path.join(self.e.root, "save.tmp")
                with open(tmp, "wb") as fh:
                    fh.write(saved)
                os.replace(tmp, full)
            else:
                with open(full, "wb") as fh:
                    fh.write(saved)
        obj, method = (safepath, "md5_at") if moment == "replace" else (svc.ctx.store, "download")
        real = getattr(obj, method)

        def passing(*a, **kw):
            if moment == "before":
                save()
            out = real(*a, **kw)
            save()
            return out
        setattr(obj, method, passing)
        try:
            res = self.call("history-restore", {"container": r["id"], "path": rel, "version": v["version"], "replace_local": True})
        finally:
            if obj is safepath:
                safepath.md5_at = real
            else:
                delattr(obj, method)
            self.e.fd._fail.clear()
        if done:
            self._stamp_file(f"edit {name}/{rel}")
        with open(full, "rb") as fh:
            now = fh.read()
        msg = f"restore-save {name}/{rel}, {moment}, {'saved' if done else 'not saved'} -> {res.get('refused') or res.get('local_outcome')}"
        assert now == saved if done else now in (old, was), f"B91 {msg}: the save is gone"
        self.model[p][rel] = now
        svc.run_jobs()
        if "refused" in res:                                   # cut short by a fault: the next tick finishes the operation
            self._pass_tick()
        return msg

    # ---- a program holds the file while a history-restore is at work (B96) ---------------------------------------------
    def op_restore_held(self):
        """The program opens the file when the command is typed, or while the older version is fetched, keeps it open, and
        writes its save through what it holds once the command has answered. That save must be the file at the name."""
        p = self.local_container()
        r = self.row(p) if p else None
        olds = [(v, v["path"][len(r["drive_path"]) + 1:]) for v in
                self.call("history-list", {"container": r["id"]}).get("versions", [])] if p else []
        olds = [(v, rel) for v, rel in olds if isinstance(self.model[p].get(rel), bytes) and rel not in self.rotten[p]
                and os.path.lexists(os.path.join(p, rel))]
        if not olds:
            return "restore-held: nothing"
        (v, rel), name, svc = self.rnd.choice(olds), os.path.basename(p), self.e.svc
        full, saved = os.path.join(p, rel), self.rnd.randbytes(self.rnd.randint(1, 5000))
        moment, held = self.rnd.choice(["typed", "before", "during", "replace"]), []
        self.maybe_fault()

        def grab():
            if not held:
                held.append(open(full, "r+b"))
                self.e.handles.open(full)
        if moment == "typed":
            grab()
        obj, method = (safepath, "md5_at") if moment == "replace" else (svc.ctx.store, "download")
        real = getattr(obj, method)

        def passing(*a, **kw):
            if moment == "before":
                grab()
            out = real(*a, **kw)
            if moment != "typed":
                grab()
            return out
        setattr(obj, method, passing)
        try:
            res = self.call("history-restore", {"container": r["id"], "path": rel, "version": v["version"], "replace_local": True})
        finally:
            if obj is safepath:
                safepath.md5_at = real
            else:
                delattr(obj, method)
            self.e.fd._fail.clear()
        if held:                                               # the program saves into what it holds, and closes it
            held[0].seek(0)
            held[0].write(saved)
            held[0].truncate()
            held[0].close()
        self.e.handles.clear()
        if held:
            self._stamp_file(f"edit {name}/{rel}")
        with open(full, "rb") as fh:
            now = fh.read()
        msg = f"restore-held {name}/{rel}, {moment}, {'held' if held else 'not held'} -> {res.get('refused') or res.get('local_outcome')}"
        assert now == saved if held else True, f"B96 {msg}: the program's save went into a file that is no longer at the name"
        self.model[p][rel] = now
        svc.run_jobs()
        if "refused" in res:                                   # in use, or cut short by a fault: the next tick finishes it
            self._pass_tick()
        return msg

    # ---- touched or started while the cleaner has it in its plan (B92) ---------------------------------------------------
    def op_planned_use(self):
        svc, seen, names = self.e.svc, {}, {}
        cmd = self.rnd.choice(["touch", "launch"])
        point = self.rnd.choice(["planned", "evict.plan_committed", "evict.after_lock", "evict.after_evicting_marks",
                                 "evict.after_verify_all"])
        self.settle()
        self.e.clock.advance(days=31)
        real = svc._execute_plan

        def use(cid):
            if not seen:
                seen[cid] = {f["rel"] for f in svc.ctx.file_rows(cid) if f["state"] in ("SYNCED", "EVICTING")}
                names[cid] = svc.ctx.row(cid)["name"]
                svc.handle(cmd, {"container": cid})

        def plan_(plan, **kw):
            ids = [a.container_id for a in plan.actions if a.kind == "evict"]
            if ids and point == "planned":
                use(self.rnd.choice(ids))
            return real(plan, **kw)

        def hook(name):
            if name == point and len(svc.ctx.busy) == 1:
                use(next(iter(svc.ctx.busy)))
        svc._execute_plan = plan_
        faults.set_hook(hook)
        try:
            self._pass_tick(low=True)
        finally:
            faults.set_hook(None)
            del svc._execute_plan
        if not seen:
            return "planned-use: nothing"
        (cid, had), = seen.items()
        gone = {f["rel"] for f in svc.ctx.file_rows(cid) if f["state"] == "EVICTED"} & had
        msg = f"planned-use {cmd} {names[cid]} at {point}"
        assert not gone, f"B92 {msg}: offloaded all the same: {sorted(gone)[:5]}"
        return msg

    # ---- a notice that arrives while the others are marked as read (B93) -------------------------------------------------
    def op_ack(self):
        db, text, done = self.e.svc.db, f"campaign {self.rnd.random()}", []
        real = db.q

        def q(sql, args=()):
            out = real(sql, args)
            if "FROM notices WHERE delivered=0" in sql and not done:
                done.append(1)
                self.e.svc.ctx.notice("campaign", "info", text)
            return out
        db.q = q
        try:
            shown = {n["message"] for n in self.call("notices", {"ack": True})["notices"]}
        finally:
            del db.q
        left = {n["message"] for n in self.call("notices", {})["notices"]}
        assert text not in shown and left == {text}, f"B93 ack: shown {shown}, left {left}"
        return "ack"

    # ---- the one who asked goes away while the command waits (B94) -------------------------------------------------------
    def op_client_gone(self):
        p = self.local_container()
        if not p:
            return "client-gone: nothing"
        svc, cid, left, out = self.e.svc, self.row(p)["id"], threading.Event(), []
        cmd = self.rnd.choice(["keep", "unkeep", "unregister", "sync", "scan"])
        if cmd in ("keep", "unkeep") and bool(self.row(p)["pinned"]) == (cmd == "keep"):
            cmd = "unkeep" if cmd == "keep" else "keep"        # so that there is something to do, and it waits
        tables = ("containers", "files", "oplog")

        def rows():
            return [tuple(r) for t in tables for r in svc.db.q(f"SELECT * FROM {t} ORDER BY id")]

        def run():
            with asked_by(Asker(left.is_set)):
                try:
                    out.append(svc.handle(cmd, {} if cmd == "scan" else {"container": cid}))
                except HotswapError as x:
                    out.append(x)
        look, service.CLIENT_LOOK_S = service.CLIENT_LOOK_S, self.rnd.choice([0.005, 30])
        try:
            with svc._work:
                before, objs = rows(), self.e.fd.all_objects()
                t = threading.Thread(target=run, daemon=True)
                t.start()
                t.join(0.02)
                left.set()
            t.join(30)
        finally:
            service.CLIENT_LOOK_S = look
        msg = f"client-gone {cmd} {os.path.basename(p)}"
        assert not t.is_alive(), f"B94 {msg}: it still waits"
        assert isinstance(out[0], Refused) and out[0].code == "client_gone", f"B94 {msg}: {out}"
        assert rows() == before and self.e.fd.all_objects() == objs, f"B94 {msg}: it ran for nobody"
        return msg

    # ---- the date is ahead while a file is saved, and is then corrected (B83) ------------------------------------------
    def op_future_save(self):
        p = self.local_container()
        if not p or self.row(p)["attention"]:
            return "future-save: nothing"
        self._pass_tick()
        ahead = self.rnd.choice([7200, 8 * DAY, 40 * DAY])
        self._wall_step(ahead)
        self.n_new += 1
        rel, data = f"ahead{self.n_new}.bin", self.rnd.randbytes(self.rnd.randint(1, 5000))
        with open(os.path.join(p, rel), "wb") as fh:
            fh.write(data)
        self.model[p][rel] = data
        self._stamp_file(f"add {os.path.basename(p)}/{rel}")
        self._pass_tick()
        self._wall_step(-ahead)
        self.clock_back_s = getattr(self, "clock_back_s", 0) + ahead
        self.e.clock.advance(minutes=31)                       # past any back-off of an earlier failure
        self._pass_tick()
        self._pass_tick()
        r = self.row(p)
        msg = f"future-save {os.path.basename(p)}/{rel}, {ahead / DAY:.1f} d ahead"
        if r["state"] != "LOCAL" or r["attention"]:
            return msg + f" ({r['state']}, {r['attention']})"
        on_drive = self.e.fd.all_objects().get(f"{self.e.svc.ctx.area_id}/{r['drive_path']}/{rel}")
        assert on_drive == md5(data), f"B83 {msg}: not uploaded although the date is right again"
        return msg + ", uploaded"

    # ---- the clock offset ----------------------------------------------------------------------------------------
    def op_clock_fault(self):
        """The date is wrong from here on."""
        self._pass_tick()
        jump = self.rnd.choice([2, 8, 40]) * DAY
        self._wall_step(jump)
        self._pass_tick(low=True)
        assert self.e.svc.clock_hold, "a forward fault did not pause"
        self.faults.append(jump)
        self._pass_tick(low=True)
        return f"clock-fault +{jump // DAY} d, left wrong"

    def op_clock_correct(self):
        if not self.faults:
            return "clock-correct: nothing"
        jump = self.faults.pop(self.rnd.randrange(len(self.faults)))
        self._pass_tick()
        self._wall_step(-jump)
        self.clock_back_s = getattr(self, "clock_back_s", 0) + jump
        self._pass_tick(low=True)
        self._pass_tick(low=True)
        return f"clock-correct -{jump // DAY} d"

    def op_clock_unclassified(self):
        """Off for days and booted again (that time is real), sometimes with a wrong date on top."""
        self._pass_tick()
        self._note()
        self.e.svc.close()
        off = self.rnd.choice([2, 8, 40]) * DAY
        self.e.clock.reboot(off_seconds=off)
        wrong = self.rnd.choice([0, 0, 40 * DAY])
        if wrong:
            self.eras.append((self._true_now(), self.eras[-1][1] + wrong))
            self.e.clock.step(seconds=wrong)
        self.recover()
        guard = self.e.svc.ctx.clock_guard
        evicted = self._evicted()
        self._pass_tick(low=True)
        assert guard.pending() and self.e.svc.clock_hold, "an unclassifiable jump did not pause"
        res = self.call("make-room", {"bytes": 10 ** 9, "absolute": False, "wait": 60})
        self.e.svc.run_jobs()
        assert res.get("refused") == "clock_hold", f"make-room with the clock unconfirmed: {res}"
        assert not self._evicted() - evicted, "an automatic offload ran with the clock unconfirmed"
        if wrong:                                            # the user puts the date right before confirming it
            self._wall_step(-wrong)
            self.clock_back_s = getattr(self, "clock_back_s", 0) + wrong
            self._pass_tick(low=True)
            assert guard.pending(), "correcting the date alone confirmed it"
        how = self.rnd.choice(["clock-ok", "a day", "left"])
        if how == "clock-ok":
            res = self.call("resolve", {"action": "clock-ok"})
            assert res.get("confirmed"), res
        elif how == "a day":
            for _ in range(150):
                self.e.clock.advance(seconds=600)
                self.e.svc.tick()
                self.e.svc.run_jobs()
                if not guard.pending():
                    break
            assert not guard.pending(), "a day of sane ticks did not confirm the clock"
        if how != "left":
            self._pass_tick(low=True)
        return f"reboot after {off // DAY} d{f', date +{wrong // DAY} d wrong' if wrong else ''}, {how}"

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
        self._wall_step(-back)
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

    # ---- Q2: a second daemon with another database --------------------------------------------------------------
    def _second(self) -> Service:
        st = os.path.join(self.e.root, "second")
        c = self.e.cfg.with_changes(paths={"db": os.path.join(st, "state.db"), "state_dir": os.path.join(st, "state")})
        s = Service(c, resolve_paths(c), self.e.fd, clock=self.e.clock, space_fn=self.e.space,
                    handles_fn=self.e.handles, ismount_fn=lambda p: self.e.mounted)
        s.db.set_json(golive.RECORD_KEY, golive.make_record(c, self.e.clock.now()))
        return s

    def _evicted(self) -> set:
        return {(r["container_id"], r["rel"]) for r in
                self.e.svc.db.q("SELECT container_id, rel FROM files WHERE state IN ('EVICTED','EVICTING')")}

    def _on_disk(self) -> set:
        out = set()
        for p, files in self.model.items():
            cid = self.row(p)["id"]
            with window(p) if is_locked(p) else _Null():
                out |= {(cid, rel) for rel in files if os.path.lexists(os.path.join(p, rel))}
        return out

    def op_second_daemon(self):
        self.settle()
        beat = os.path.join(self.e.area, heartbeat.NAME)
        assert self.e.svc.ctx.heartbeat.beat() is None, "Q2 our own daemon sees a foreign heartbeat"
        s2 = self._second()
        try:
            how = self.rnd.choice(["start", "offload", "offload-mid", "make-room"])
            if how == "start":
                before = open(beat, "rb").read()
                try:
                    s2.start()
                    raise AssertionError("Q2 a second daemon started next to a fresh heartbeat")
                except Refused as x:
                    assert x.code == "other_daemon", x
                assert open(beat, "rb").read() == before, "Q2 the refused daemon changed the heartbeat"
                return "second-daemon start -> refused"
            here = self._on_disk()
            gone: list = []                                 # what was already evicted when the heartbeat appeared

            def takeover(point=None):
                if not gone and (point is None or point == at):
                    os.unlink(beat)
                    assert s2.ctx.heartbeat.beat() is None
                    gone.append(self._evicted())

            p = self.some_container()
            r = self.row(p)
            at = self.rnd.choice(["evict.after_lock", "evict.after_verify_all", "evict.after_batch_done"])
            batch = self.e.svc.offload_engine.batch_files
            if how == "offload-mid":
                self.e.svc.offload_engine.batch_files = 1
                faults.set_hook(takeover)
            else:
                takeover()
            try:
                if how == "make-room":
                    res = self.call("make-room", {"bytes": 10 ** 9, "absolute": False, "wait": 60})
                else:
                    res = self.call("offload", {"container": r["id"], "force": True, "wait": 60})
                self.e.svc.run_jobs()
            finally:
                faults.set_hook(None)
                self.e.svc.offload_engine.batch_files = batch
            if gone:
                deleted = (here - gone[0]) - self._on_disk()
                assert not deleted, f"Q2 local files deleted while another daemon's heartbeat was fresh ({how}): {deleted}"
                assert not self._evicted() - gone[0], f"Q2 rows evicted next to a foreign heartbeat ({how})"
                self.e.clock.advance(seconds=181)           # the other one is gone: ours again
                assert self.e.svc.ctx.heartbeat.beat() is None
            where = f" at {at}" if how == "offload-mid" else ""
            return f"second-daemon {how}{where} -> {res.get('refused') or res.get('state')} (took over: {bool(gone)})"
        finally:
            s2.close()

    # ---- Q4: the clock jumps forward ----------------------------------------------------------------------------
    def op_clock_forward(self):
        self.e.svc.tick(force_scan=True)                    # a reference tick
        self.e.svc.run_jobs()
        jump = self.rnd.choice([2, 8, 40]) * 86400
        evicted, here = self._evicted(), self._on_disk()
        extra = self.e.space.extra
        self.e.space.extra = self.e.capacity                # the cleaner would want everything it can get
        try:
            self._wall_step(jump)
            rep = self.e.svc.tick(force_scan=True)
            self.e.svc.run_jobs()
            assert self.e.svc.clock_hold, "Q4 a forward jump did not pause"
            assert rep.get("cleaner") in (None, {"skipped": "clock_hold"}), f"Q4 cleaner ran in the pause: {rep}"
            res = self.call("make-room", {"bytes": 10 ** 9, "absolute": False, "wait": 60})
            self.e.svc.run_jobs()
            assert res.get("refused") == "clock_hold", f"Q4 make-room in the pause: {res}"
            assert not self._evicted() - evicted, "Q4 an automatic offload ran during a clock-fault pause"
            assert not here - self._on_disk(), "Q4 files deleted during a clock-fault pause"
        finally:
            self.e.space.extra = extra
        back = self.rnd.random() < 0.5
        if back:                                            # the user corrects the clock
            self._wall_step(-jump)
            self.clock_back_s = getattr(self, "clock_back_s", 0) + jump
            self.e.svc.tick(force_scan=True)
            self.e.svc.run_jobs()
        if not back:
            self.faults.append(jump)
        self.e.clock.advance(seconds=61)
        self.e.svc.tick(force_scan=True)
        self.e.svc.run_jobs()
        guard = self.e.svc.ctx.clock_guard
        assert not guard.hold or guard.pending(), "Q4 the pause did not end at a sane tick"
        return f"clock-forward {jump // 86400} d{' and back' if back else ''}"

    # ---- Q5: the manifest is deleted on Drive by hand ------------------------------------------------------------
    def _rewrite(self, r):
        ask = {"container": r["id"], "action": "rewrite_manifest"}
        res = self.call("resolve", ask)
        left = ""
        if res.get("refused") == "listing_mismatch":
            # the one legitimate cause here: a leftover upload (a sync killed after the transfer, then the file renamed
            # or deleted before the next scan). It must be no file of the user's; the user takes it out and runs again
            prefix = f"{self.e.svc.ctx.area_id}/{r['drive_path']}/"
            known = {f["rel"] for f in self.e.svc.ctx.file_rows(r["id"])} | {".hotswap-manifest.json"}
            extra = [k for k in self.e.fd.all_objects() if k.startswith(prefix) and k[len(prefix):] not in known
                     and not k.endswith(".hotswap-tmp")]
            assert extra, f"Q5 rewrite_manifest of {r['name']} refused with nothing unknown on Drive: {res}"
            mine = {k[len(prefix):] for k in extra} & set(self.model[r["path"]])
            assert not mine, f"Q5 files of the user's are unknown to the database: {mine}"
            # D70: what was written down before its transfer is recovery's to clear; only an object whose bytes were
            # never written down (a corrupted or changed-under-us transfer) can still be here
            objs = self.e.fd.all_objects()
            ours = {u["rel"] for u in self.e.svc.db.q("SELECT * FROM uploads")
                    if objs.get(f"{self.e.svc.ctx.area_id}/{u['rel']}") == u["md5"]}
            assert not ours & {k.split("/", 1)[1] for k in extra}, f"B69 leftovers of ours were not cleared: {ours}"
            for k in extra:
                self.e.fd.delete_raw(k)
            left = f" after {len(extra)} leftover(s)"
            res = self.call("resolve", ask)
        assert "refused" not in res, f"Q5 rewrite_manifest of {r['name']} ({r['state']}) refused: {res}"
        return left

    def op_lose_manifest(self):
        cands = []
        for p in self.model:
            r = self.row(p)
            if r["state"] in ("OFFLOADED", "PARTIAL") and not r["attention"]:
                key = f"{self.e.svc.ctx.area_id}/{r['drive_path']}/.hotswap-manifest.json"
                if key in self.e.fd.all_objects():
                    cands.append((p, r, key))
        if not cands:
            return "manifest-delete: nothing"
        p, r, key = self.rnd.choice(cands)
        self.e.fd.delete_raw(key)
        res = self.call("restore", {"container": r["id"], "wait": 60})
        self.e.svc.run_jobs()
        assert res.get("refused") == "manifest_missing", f"Q5 restore without a manifest: {res}"
        assert key not in self.e.fd.all_objects(), "Q5 restore wrote the manifest on its own"
        if self.rnd.random() < 0.3:
            return f"manifest-delete {os.path.basename(p)}, left flagged"
        left = self._rewrite(self.row(p))
        return f"manifest-delete {os.path.basename(p)}, rewritten{left}"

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
        self._note()
        assert not self.early, f"I8 automatic offload of a container used recently: {self.early}"
        for key in self.e.fd.all_objects():                   # versions made by a crash child
            if "/.history/" in key and key not in self.born:
                self.born[key] = self._written(key)
        assert not self.removed_early, f"I9 removed from Drive too early: {self.removed_early}"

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
        if self.e.svc.ctx.clock_guard.pending():          # the date is right by now: the user says so
            self.call("resolve", {"action": "clock-ok"})
        # past every clock jump back (a change "in the future" is active) and then past the idle threshold
        self.e.clock.advance(seconds=getattr(self, "clock_back_s", 0) + 2 * 86400)
        for seconds in (61, 6 * DAY):                     # past both limits: the purge and the graces run (I9)
            self.e.clock.advance(seconds=seconds)
            self.e.svc.tick(force_scan=True)
            self.e.svc.run_jobs()
        self._forget_healed()
        for p in self.model:                              # Q5: the user writes the missing manifests again
            r = self.row(p)
            if r["attention"] == "manifest_missing":
                self._rewrite(r)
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
        left = [p for p in self.model if self.row(p)["attention"] == "manifest_missing"]
        assert not left, f"Q5 containers stuck without a manifest: {left}"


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
