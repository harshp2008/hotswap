"""Crash recovery, run first at every start (DESIGN.md "Crash recovery" table, plus the Drive history ops).

| Found on disk                 | Journal says        | Action                                                        |
| File absent, Drive matches    | PLANNED             | DONE + EVICTED (the crash came between delete and mark)       |
| File present, still verified  | PLANNED             | continue the plan if free space is below target, else CANCELLED |
| File present but changed      | PLANNED             | DIRTY + CANCELLED (your edit wins)                            |
| Temp download file            | RESTORE PLANNED     | delete the temp file, re-download (the restore is resumed)     |
| File absent, state SYNCED     | no row              | USER_DELETED (done by the scan, called at the end)            |
| Container root absent         | no row              | hold (ATTENTION), ask (done by detect_moves)                  |

Steps that need Drive wait until Drive answers (`recover_remote()` is retried by the daemon tick).
"""
from __future__ import annotations

import json
import os
import shutil
import stat

from .errors import Offline, RemoteError
from .lock import is_locked, lock_dir, unlock_dir, window
from .policy import cleaner_need
from .sync import MANIFEST
from .util import gb


class Recovery:
    def __init__(self, ctx, catalog):
        self.ctx = ctx
        self.catalog = catalog

    def run(self) -> dict:
        ctx = self.ctx
        rep = {"area_ok": True, "evict_done": 0, "evict_cancelled": 0, "evict_dirty": 0, "evict_deferred": 0,
               "resume_evict": [], "resume_restore": [], "stage_cleaned": 0, "relocked": [], "unlocked": [],
               "remote_ops": {}, "notes": []}
        st = ctx.area.check()
        if not st.ok:
            rep["area_ok"] = False
            rep["notes"].append(f"AREA_UNMOUNTED: {st.detail}")
            return rep
        if ctx.observe:                              # D8: observe changes nothing; the journal keeps the work for later
            n = len(ctx.journal.unfinished())
            rep["notes"].append(f"observe mode: {n} unfinished transaction(s) left as they are")
            rep["observe_unfinished"] = n
            return rep
        self.catalog.detect_moves()                  # B14: follow renames made while the daemon was down, by id/inode
        self._restores(rep)
        self._evictions(rep)
        self._stray_evicting()
        rep["remote_ops"] = self.recover_remote()
        self.reconcile_locks(rep)
        self._clean_stage(rep)
        self.catalog.detect_moves()
        return rep

    # ---- restores: temp files are discarded, the restore is resumed --------------------------------------------------
    def _restores(self, rep) -> None:
        ctx = self.ctx
        for t in ctx.journal.unfinished("RESTORE"):
            cid = t["container_id"]
            shutil.rmtree(os.path.join(ctx.stage_dir, str(t["id"])), ignore_errors=True)
            with ctx.db.tx():
                for r in ctx.db.q("SELECT id FROM files WHERE container_id=? AND state='RESTORING'", (cid,)):
                    ctx.journal.set_file_state(r["id"], "EVICTED")
                ctx.journal.cancel_rows(t["id"], [p["rel"] for p in ctx.journal.pending_rows(t["id"])], "crash: temp file discarded")
                ctx.journal.finish(t["id"], "CANCELLED", "interrupted by a crash; temp downloads discarded, restore resumed")
                ctx.db.update("containers", "id", cid, state="PARTIAL")
                ctx.journal.recompute_container_state(cid)
            rep["resume_restore"].append(cid)

    # ---- evictions ----------------------------------------------------------------------------------------------------
    def _evictions(self, rep) -> None:
        ctx = self.ctx
        drive_ok = None
        for t in ctx.journal.unfinished("EVICT"):
            cid = t["container_id"]
            c = ctx.row(cid)
            root, is_dir = c["path"], c["kind"] == "dir"
            rows = ctx.journal.pending_rows(t["id"])
            live: dict | None = None
            deferred = False
            cont: list = []
            with window(root) if (is_dir and os.path.isdir(root)) else _nullcm():
                for p in rows:
                    f = ctx.db.one("SELECT * FROM files WHERE container_id=? AND rel=?", (cid, p["rel"]))
                    if f is None:
                        ctx.journal.cancel_rows(t["id"], [p["rel"]], "file row gone")
                        continue
                    path = os.path.join(root, p["rel"]) if is_dir else root
                    try:
                        st = os.lstat(path)
                    except FileNotFoundError:
                        st = None
                    if st is None:                                   # row 1: absent
                        if live is None:
                            if drive_ok is None:
                                drive_ok = self._drive_up()
                            if not drive_ok:
                                deferred = True
                                continue
                            try:
                                live = {e.path: e for e in ctx.store.lsjson(c["drive_path"], recursive=True) if not e.is_dir}
                            except (RemoteError, Offline):
                                deferred = True
                                continue
                        e = live.get(p["rel"])
                        if f["type"] == "symlink" or (e is not None and e.md5 == p["md5"] and e.size == p["size"]):
                            with ctx.db.tx():
                                if f["state"] == "EVICTING":
                                    ctx.journal.set_file_state(f["id"], "EVICTED")
                                ctx.journal.mark_done(t["id"], [p["rel"]])
                            rep["evict_done"] += 1
                        else:
                            with ctx.db.tx():                        # gone locally and Drive cannot vouch for it
                                if f["state"] == "EVICTING":
                                    ctx.journal.set_file_state(f["id"], "SYNCED")
                                ctx.journal.cancel_rows(t["id"], [p["rel"]], "absent locally, Drive copy does not match")
                            rep["evict_cancelled"] += 1
                            rep["notes"].append(f"{p['rel']}: absent and Drive does not match; the scan decides")
                        continue
                    if f["type"] == "symlink":                       # B21: a link is compared by its target
                        try:
                            same = stat.S_ISLNK(st.st_mode) and os.readlink(path) == f["link_target"]
                        except OSError:
                            same = False
                    else:
                        same = (st.st_size, st.st_mtime_ns, st.st_ino) == (f["size"], f["mtime_ns"], f["inode"])
                    if not same:                                     # row 3: your edit wins
                        with ctx.db.tx():
                            if f["state"] == "EVICTING":
                                ctx.journal.set_file_state(f["id"], "DIRTY", error="changed during an interrupted offload")
                            ctx.journal.cancel_rows(t["id"], [p["rel"]], "changed")
                        rep["evict_dirty"] += 1
                    else:
                        cont.append((f, p))
            if deferred:
                rep["evict_deferred"] += 1
                continue                                             # Drive needed: txn stays PLANNED, container locked
            if cont:                                                 # row 2: present and still verified
                _size, free = ctx.space()
                need = cleaner_need(free, gb(ctx.cfg.eviction.low_free_gb), gb(ctx.cfg.eviction.target_free_gb))
                with ctx.db.tx():
                    for f, p in cont:
                        if f["state"] == "EVICTING":
                            ctx.journal.set_file_state(f["id"], "SYNCED")
                        ctx.journal.cancel_rows(t["id"], [p["rel"]], "crash: plan continued in a new transaction" if need > 0
                                                else "crash: free space is fine now, plan cancelled")
                if need > 0:
                    rep["resume_evict"].append({"container": cid, "files": [p["rel"] for _f, p in cont],
                                                "need": need, "from_txn": t["id"]})
                else:
                    rep["evict_cancelled"] += len(cont)
            done = ctx.db.scalar("SELECT COUNT(*) FROM plan WHERE txn_id=? AND status='DONE'", (t["id"],), 0)
            with ctx.db.tx():
                ctx.journal.finish(t["id"], "DONE" if done else "CANCELLED", "finished by crash recovery")
                ctx.journal.recompute_container_state(cid)
            ctx.state_changed(cid)

    def _stray_evicting(self) -> None:
        """EVICTING with no PLANNED plan row behind it can only be a leftover: back to SYNCED."""
        ctx = self.ctx
        for f in ctx.db.q("SELECT f.id, f.container_id, f.rel FROM files f WHERE f.state='EVICTING'"):
            behind = ctx.db.scalar("SELECT COUNT(*) FROM plan p JOIN txns t ON t.id=p.txn_id WHERE t.container_id=? "
                                   "AND p.rel=? AND p.status='PLANNED' AND t.status='PLANNED'", (f["container_id"], f["rel"]), 0)
            if not behind:
                ctx.journal.set_file_state(f["id"], "SYNCED")

    def _drive_up(self) -> bool:
        try:
            return self.ctx.store.reachable()
        except Exception:
            return False

    # ---- Drive history ops: a crash between the move and the new upload --------------------------------------------------
    def recover_remote(self) -> dict:
        """remote_ops left PLANNED or MOVED. The old copy is always safe in history (or still in place); the file
        is simply marked DIRTY so the next sync verifies / re-uploads it (put_file skips an identical object)."""
        ctx = self.ctx
        ops = ctx.db.q("SELECT * FROM remote_ops WHERE status IN ('PLANNED','MOVED') ORDER BY id")
        out = {"checked": len(ops), "marked_dirty": 0, "cancelled": 0, "done": 0, "deferred": 0}
        if not ops:
            return out
        if not self._drive_up():
            out["deferred"] = len(ops)
            return out
        for op in ops:
            try:
                status = op["status"]
                if status == "PLANNED":
                    moved = bool(op["history_rel"]) and ctx.store.stat(op["history_rel"]) is not None
                    live = ctx.store.stat(op["rel"]) is not None
                    status = "MOVED" if moved or (op["history_rel"] is None and not live) else "NOT_MOVED"
                if status == "NOT_MOVED":
                    ctx.db.update("remote_ops", "id", op["id"], status="CANCELLED")
                    out["cancelled"] += 1
                    continue
                self._after_move(op)
                ctx.db.update("remote_ops", "id", op["id"], status="DONE")
                out["marked_dirty"] += 1
                out["done"] += 1
            except (RemoteError, Offline):
                out["deferred"] += 1
        return out

    def _after_move(self, op) -> None:
        ctx = self.ctx
        rel = op["rel"]
        c = ctx.db.one("SELECT * FROM containers WHERE substr(?, 1, length(drive_path) + 1) = drive_path || '/'", (rel,))
        if c is None:
            return
        sub = rel[len(c["drive_path"]) + 1:]
        if sub == MANIFEST:
            ctx.db.update("containers", "id", c["id"], manifest_gen=0)          # rewrite the manifest at the next sync
            return
        f = ctx.db.one("SELECT * FROM files WHERE container_id=? AND rel=?", (c["id"], sub))
        if f and f["state"] == "SYNCED":
            ctx.journal.set_file_state(f["id"], "DIRTY", error="interrupted Drive replace: re-verify / re-upload")
        ctx.db.update("containers", "id", c["id"], generation=c["generation"] + 1)

    # ---- locks ------------------------------------------------------------------------------------------------------------
    def reconcile_locks(self, rep=None) -> None:
        """PARTIAL / OFFLOADED / RESTORING must be 0000; a LOCAL container at 0000 with no transaction is a crash
        leftover: verify against the DB and unlock."""
        ctx = self.ctx
        rep = rep if rep is not None else {"relocked": [], "unlocked": []}
        if ctx.observe:                              # D8: no chmod in observe mode
            return
        for c in ctx.db.q("SELECT * FROM containers WHERE managed=1 AND kind='dir'"):
            root = c["path"]
            if not os.path.isdir(root) or c["id"] in ctx.busy:
                continue
            running = ctx.db.scalar("SELECT COUNT(*) FROM txns WHERE container_id=? AND status='PLANNED' AND kind IN "
                                    "('EVICT','RESTORE')", (c["id"],), 0)
            locked_now = is_locked(root)
            if c["state"] in ("PARTIAL", "OFFLOADED", "RESTORING"):
                if not locked_now:
                    saved = stat.S_IMODE(os.lstat(root).st_mode)
                    lock_dir(root)
                    ctx.db.update("containers", "id", c["id"], locked=1, saved_mode=saved or c["saved_mode"] or 0o755)
                    rep["relocked"].append(c["name"])
                    ctx.notice("lock_restored", "info", f"{c['name']}: lock was changed from outside and has been restored",
                               container_id=c["id"])
                elif not c["locked"]:
                    ctx.db.update("containers", "id", c["id"], locked=1)
            elif c["state"] == "LOCAL" and locked_now and not running:
                if self._verify_local(c):
                    unlock_dir(root, c["saved_mode"] or 0o755)
                    ctx.db.update("containers", "id", c["id"], locked=0)
                    rep["unlocked"].append(c["name"])
            elif c["state"] == "LOCAL" and c["locked"] and not locked_now and not running:
                # B22: a crash inside the daemon's window (0700) of a transaction that recovery then cancelled: the
                # container is LOCAL and open, but the database still says locked. Put the saved mode back.
                if stat.S_IMODE(os.lstat(root).st_mode) == 0o700 and c["saved_mode"]:
                    unlock_dir(root, c["saved_mode"])
                ctx.db.update("containers", "id", c["id"], locked=0)
                rep["unlocked"].append(c["name"])

    def _verify_local(self, c) -> bool:
        """A LOCAL container found closed: every file the DB expects locally must be there with the same stat."""
        ctx = self.ctx
        with window(c["path"]):
            for f in ctx.db.q("SELECT * FROM files WHERE container_id=? AND state IN ('NEW','DIRTY','SYNCED')", (c["id"],)):
                try:
                    st = os.lstat(os.path.join(c["path"], f["rel"]))
                except OSError:
                    return False
                if f["state"] == "SYNCED" and f["type"] == "file" and (st.st_size, st.st_mtime_ns) != (f["size"], f["mtime_ns"]):
                    return False
        return True

    def _clean_stage(self, rep) -> None:
        ctx = self.ctx
        if not os.path.isdir(ctx.stage_dir):
            return
        live_txns = {str(t["id"]) for t in ctx.journal.unfinished("RESTORE")}
        for name in os.listdir(ctx.stage_dir):
            if name not in live_txns:
                shutil.rmtree(os.path.join(ctx.stage_dir, name), ignore_errors=True)
                rep["stage_cleaned"] = rep.get("stage_cleaned", 0) + 1


class _nullcm:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False
