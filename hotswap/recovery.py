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

from .errors import Offline, Refused, RemoteError, VerifyMismatch
from .lock import SAVED_MODE_XATTR, describe, is_locked, lock_dir, saved_mode_of, unlock_dir, window
from .policy import cleaner_need
from .restore import unplaced
from .sync import MANIFEST, manifest_rel
from .util import gb


class Recovery:
    """Brings the journal, the files and Drive back into agreement after a stop at any point."""
    def __init__(self, ctx, catalog, sync=None):
        self.ctx = ctx
        self.catalog = catalog
        self.sync = sync

    def run(self) -> dict:
        """Recover everything left open; returns what was done."""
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
        self._orphan_plans(rep)
        self._restores(rep)
        self._evictions(rep)
        self._stray_evicting()
        self._stale_flags(rep)                       # first: a cleared reason may uncover an unverified file (below)
        self._unflagged_unverified(rep)
        rep["remote_ops"] = self.recover_remote()
        self.reconcile_locks(rep)
        self._clean_stage(rep)
        self.catalog.detect_moves()
        return rep

    # ---- B57: plan files the database does not know --------------------------------------------------------------------
    def _orphan_plans(self, rep) -> None:
        """The plan file of a transaction is written and fsynced before anything is done. A plan file whose transaction
        the database does not know means the database lost commits it had acknowledged (a disk that lied about a
        flush, a restored backup). For an offload, a file it lists that is gone while its record still says SYNCED
        was deleted by hotswap, not by the user: when the live Drive copy matches the plan, it is recorded as
        offloaded. If Drive cannot be asked, the container gets ATTENTION `journal_mismatch` (nothing propagates a
        deletion or offloads while it is set) and the plan is looked at again at the next start."""
        ctx = self.ctx
        d = ctx.journal.plans_dir
        try:
            names = sorted(n for n in os.listdir(d) if n.endswith(".json") and n[:-5].isdigit())
        except OSError:
            return
        for n in names:
            tid = int(n[:-5])
            if ctx.db.one("SELECT id FROM txns WHERE id=?", (tid,)) is not None:
                continue
            path = os.path.join(d, n)
            try:
                doc = json.load(open(path))
            except (OSError, ValueError):
                continue
            c = ctx.db.one("SELECT * FROM containers WHERE id=?", (doc.get("container"),))
            if doc.get("kind") != "EVICT" or doc.get("dry_run") or c is None:
                self._retire_plan(path)
                continue
            gone = []
            root, is_dir = c["path"], c["kind"] == "dir"
            with window(root) if (is_dir and os.path.isdir(root)) else _nullcm():
                for m in doc.get("files", []):
                    f = ctx.db.one("SELECT * FROM files WHERE container_id=? AND rel=?", (c["id"], m["path"]))
                    if f is None or f["state"] != "SYNCED":
                        continue
                    if not os.path.lexists(os.path.join(root, m["path"]) if is_dir else root):
                        gone.append((f, m))
            if not gone:
                self._retire_plan(path)
                continue
            try:
                if not self._drive_up():
                    raise Offline("Drive is not reachable")
                live = {e.path: e for e in ctx.store.lsjson(c["drive_path"], recursive=True) if not e.is_dir}
            except (RemoteError, Offline):
                ctx.db.update("containers", "id", c["id"], attention="journal_mismatch")
                ctx.notice("journal_mismatch", "urgent", f"{c['name']}: the database lost recent changes; "
                           f"{len(gone)} file(s) an interrupted offload removed are checked against Drive when it "
                           "answers. Nothing is offloaded or deleted from Drive meanwhile.", container_id=c["id"])
                rep["notes"].append(f"orphan plan {tid}: Drive not reachable, container held")
                continue
            fixed = []
            with ctx.db.tx():
                for f, m in gone:
                    e = live.get(m["path"])
                    if f["type"] == "symlink" or (e is not None and e.md5 == m["md5"] and e.size == m["size"]):
                        ctx.journal.set_file_state(f["id"], "EVICTING")
                        ctx.journal.set_file_state(f["id"], "EVICTED")
                        fixed.append(m["path"])
                ctx.journal.recompute_container_state(c["id"])
                if c["attention"] == "journal_mismatch":
                    ctx.db.update("containers", "id", c["id"], attention=None)
            if fixed:
                ctx.notice("journal_mismatch", "urgent", f"{c['name']}: the database had lost recent changes; "
                           f"{len(fixed)} file(s) an interrupted offload had removed are recorded as offloaded again "
                           "(their Drive copies match)", container_id=c["id"], data={"files": fixed[:50]})
                rep["notes"].append(f"orphan plan {tid}: {len(fixed)} file(s) recorded as offloaded")
            self._retire_plan(path)
            ctx.state_changed(c["id"])

    def _retire_plan(self, path: str) -> None:
        """Out of the way of a new transaction that gets the same id; kept for reading."""
        try:
            os.replace(path, f"{path}.orphan-{int(self.ctx.clock.now())}")
        except OSError:
            pass

    # ---- restores: temp files are discarded, the restore is resumed --------------------------------------------------
    def _restores(self, rep) -> None:
        ctx = self.ctx
        for t in ctx.journal.unfinished("RESTORE"):
            cid = t["container_id"]
            shutil.rmtree(os.path.join(ctx.stage_dir, str(t["id"])), ignore_errors=True)
            with ctx.db.tx():
                unplaced(ctx, ctx.row(cid))
                ctx.journal.cancel_rows(t["id"], [p["rel"] for p in ctx.journal.pending_rows(t["id"])], "crash: temp file discarded")
                ctx.journal.finish(t["id"], "CANCELLED", "interrupted by a crash; temp downloads discarded, restore resumed")
                ctx.db.update("containers", "id", cid, state="PARTIAL")
                ctx.journal.recompute_container_state(cid)
            ctx.settle_unverified(cid)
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
                                if f["state"] == "SYNCED":
                                    # B57: the EVICTING mark was lost with the database's last commit (a lost flush),
                                    # the unlink was not: the record must say Drive-only, never "here"
                                    ctx.journal.set_file_state(f["id"], "EVICTING")
                                    ctx.journal.set_file_state(f["id"], "EVICTED")
                                elif f["state"] == "EVICTING":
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

    # ---- Drive history ops: an operation left open between the move and the new object -----------------------------
    def recover_remote(self) -> dict:
        """remote_ops left PLANNED or MOVED: by a crash, or by a transfer or verify that failed (put_file, put_batch
        and put_bytes leave the op open then). The old copy is always safe in history (or still in place). An open op is
        a claim about the past, not an instruction: it is reconciled against what is there now (D67, B78). Then the
        uploads that were written down and never recorded (D70)."""
        out = self._reconcile_ops()
        out["leftovers"] = self._leftover_uploads()
        return out

    def _reconcile_ops(self) -> dict:
        ctx = self.ctx
        ops = ctx.db.q("SELECT * FROM remote_ops WHERE status IN ('PLANNED','MOVED') ORDER BY id")
        out = {"checked": len(ops), "marked_dirty": 0, "cancelled": 0, "done": 0, "deferred": 0, "stale": 0,
               "put_back": 0, "waiting": 0}
        if not ops:
            return out
        if not self._drive_up():
            out["deferred"] = len(ops)
            return out
        for op in ops:
            if op["container_id"] and op["container_id"] in ctx.busy:
                out["deferred"] += 1                 # a job is running on it: its own op may be in flight
                continue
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
                outcome = self._after_move(op)
                if outcome == "waiting":
                    out["waiting"] += 1
                    continue
                ctx.db.update("remote_ops", "id", op["id"], status="DONE")
                out[outcome] = out.get(outcome, 0) + 1
                out["done"] += 1
            except (RemoteError, Offline, Refused, VerifyMismatch):
                out["deferred"] += 1
        return out

    def _after_move(self, op) -> str:
        """What an open op that did move the old copy away means now. Returns the outcome counted in the report.

        The record (`files` row) is compared with the live Drive object, then with the history copy:
          - the file is not SYNCED / EVICTED (NEW, DIRTY, USER_DELETED, LOST, UNVERIFIED, RESTORING, no row): the
            sync, the delete propagation or a restore owns it; nothing to replay
          - the live object holds the recorded bytes: the op is stale (a later upload finished it; B78). Nothing changes
          - nothing live, and the history copy holds the recorded bytes: put back server side (B79). Nothing is read
            from or written into the container folder
          - otherwise Drive does not hold the recorded bytes: in an open LOCAL container the file becomes DIRTY and the
            next sync uploads it (as before). In a locked container nothing is marked: DIRTY there is never synced and
            would make the record lie. The op stays open, with a notice, until the container is open again."""
        ctx = self.ctx
        rel = op["rel"]
        c = ctx.db.one("SELECT * FROM containers WHERE substr(?, 1, length(drive_path) + 1) = drive_path || '/'", (rel,))
        if c is None:
            return "done"
        sub = rel[len(c["drive_path"]) + 1:]
        if sub == MANIFEST:
            ctx.db.update("containers", "id", c["id"], manifest_gen=0)          # rewrite the manifest at the next sync
            # B64: killed between the history move and the rename, Drive has no live manifest. A LOCAL container is
            # synced soon, but a PARTIAL or OFFLOADED one never is, and restore refuses without a manifest: write it
            # now from the database (the op stays open and is retried if this fails).
            if self.sync is not None and ctx.store.stat(rel) is None:
                self.sync.write_manifest(ctx.row(c["id"]))
            return "manifest"
        f = ctx.db.one("SELECT * FROM files WHERE container_id=? AND rel=?", (c["id"], sub))
        if f is None or f["type"] != "file" or f["state"] not in ("SYNCED", "EVICTED"):
            ctx.db.update("containers", "id", c["id"], generation=c["generation"] + 1)
            return "done"
        live = ctx.store.stat(rel)
        if live is not None and live.md5 == f["drive_md5"] and live.size == f["size"]:
            return "stale"
        if live is None and op["history_rel"]:
            h = ctx.store.stat(op["history_rel"])
            if h is not None and h.md5 == f["drive_md5"] and h.size == f["size"]:
                ctx.store.put_back(op["history_rel"], rel, md5=f["drive_md5"], size=f["size"])
                ctx.oplog.record("recovery", "put_back", f"{sub} in {c['name']}: an interrupted Drive replace was "
                                 "undone; the recorded copy is back from history", container_id=c["id"], subject=sub)
                return "put_back"
        is_open = c["state"] == "LOCAL" and not c["locked"] and not (c["kind"] == "dir" and is_locked(c["path"]))
        if f["state"] == "SYNCED" and is_open:
            ctx.journal.set_file_state(f["id"], "DIRTY", error="interrupted Drive replace: re-verify / re-upload")
            ctx.db.update("containers", "id", c["id"], generation=c["generation"] + 1)
            ctx.clear_notice("drive_op_waiting", c["id"])
            return "marked_dirty"
        if f["state"] == "SYNCED":
            msg = ("Nothing is changed inside the locked folder; the file is uploaded again once the container is "
                   "restored.")
        else:
            msg = "No history copy matches the record either: `hotswap history-list` shows the versions there are."
        ctx.notice("drive_op_waiting", "urgent" if f["state"] == "EVICTED" else "info",
                   f"{c['name']}: Drive does not hold the recorded copy of {sub} after an interrupted replace. {msg}",
                   container_id=c["id"], data={"rel": sub})
        return "waiting"

    # ---- uploads interrupted between the transfer and the record (B69, D70) ----------------------------------------
    def _leftover_uploads(self) -> int:
        """Entries of `uploads`: objects hotswap was about to create and never recorded. Returns how many were moved to
        the history. Drive is asked only about an entry no file row names:
          - the row is NEW / DIRTY: the entry stays; the next sync recognises an identical object, or replaces it
          - any other row, no such container, or not under its Drive folder: struck out, Drive is not touched
          - no row: the file was renamed or deleted before it was ever recorded. The object is moved to the history
            when its MD5 and size are the ones written down; anything else at that name is somebody else's and stays
        Never while the container is busy, unmanaged or held, and only in live mode."""
        ctx = self.ctx
        if ctx.observe:
            return 0
        todo: dict[str, list] = {}
        for u in ctx.db.q("SELECT * FROM uploads ORDER BY rel"):
            c = ctx.db.one("SELECT * FROM containers WHERE id=?", (u["container_id"],))
            if c is None or not u["rel"].startswith(c["drive_path"] + "/"):
                ctx.store.upload_settled(u["rel"])
                continue
            if c["id"] in ctx.busy or not c["managed"] or c["attention"] in ("mass_delete", "root_missing", "journal_mismatch"):
                continue
            f = ctx.db.one("SELECT state FROM files WHERE container_id=? AND rel=?",
                           (c["id"], u["rel"][len(c["drive_path"]) + 1:]))
            if f is None:
                todo.setdefault(c["id"], []).append(u)
            elif f["state"] not in ("NEW", "DIRTY"):
                ctx.store.upload_settled(u["rel"])
        if not todo or ctx.dry_run or not self._drive_up():
            return 0
        moved = 0
        for cid, entries in todo.items():
            try:
                moved += self._retire_leftovers(ctx.row(cid), entries)
            except (RemoteError, Offline, Refused, ValueError):
                continue                             # kept: the next tick asks again
        return moved

    def _retire_leftovers(self, c, entries: list) -> int:
        ctx = self.ctx
        base = c["drive_path"] + "/"
        live: dict[str, list] = {}
        for e in ctx.store.lsjson(c["drive_path"], recursive=True):
            if not e.is_dir:
                live.setdefault(e.path, []).append(e)
        named = None
        n = 0
        for u in entries:
            sub = u["rel"][len(base):]
            es = live.get(sub, [])
            ours = len(es) == 1 and es[0].md5 == u["md5"] and es[0].size == u["size"]
            if ours and named is None:
                # A database that lost commits (B57) can hold an entry of an upload that WAS recorded, perhaps even
                # offloaded since: the manifest on Drive names it then, and it is the user's file, not a leftover.
                # No manifest to ask: nothing is moved (RemoteError / ValueError: the entry is kept).
                named = {m["path"] for m in ctx.store.read_json(manifest_rel(c["drive_path"]))["files"]}
            local = os.path.join(c["path"], sub) if c["kind"] == "dir" else c["path"]
            if ours and sub not in named:
                if os.path.lexists(local):
                    continue                         # it is there again: the next scan and sync decide
                if not ctx.store.retire_leftover(u["rel"], md5=u["md5"], size=u["size"], container_id=c["id"]):
                    continue                         # changed since the listing: looked at again
                n += 1
                ctx.oplog.record("recovery", "leftover_upload", f"{sub} in {c['name']}: an interrupted upload had left "
                                 "this object on Drive and no file names it; it was moved to the Drive history",
                                 container_id=c["id"], subject=sub)
            ctx.store.upload_settled(u["rel"])
        return n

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
                    hs = ctx.handles_fn(root)
                    if hs:                       # D45: never closed under a running program; locked once it is gone
                        ctx.notice("lock_in_use", "urgent", f"{c['name']}: was opened from outside and is in use by "
                                   f"{describe(hs)}; it is locked again once that program is closed",
                                   container_id=c["id"], data={"handles": [h.__dict__ for h in hs[:5]]})
                        continue
                    ctx.clear_notice("lock_in_use", container_id=c["id"])
                    # B53: the mode to give back is the one recorded when it was locked; the mode found now is the
                    # daemon's own window (0700, a crash inside it) or someone's chmod, never the folder's real mode.
                    # Recorded before the chmod 000.
                    saved = (c["saved_mode"] if c["locked"] and c["saved_mode"] else None) \
                        or stat.S_IMODE(os.lstat(root).st_mode) or c["saved_mode"] or 0o755
                    ctx.db.update("containers", "id", c["id"], saved_mode=saved)
                    lock_dir(root, saved)
                    ctx.db.update("containers", "id", c["id"], locked=1)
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
            elif c["state"] == "LOCAL" and not c["locked"] and not locked_now and not running and saved_mode_of(root):
                if stat.S_IMODE(os.lstat(root).st_mode) == 0o700:
                    # B58: a crash inside the daemon's window, and the database lost the commit that said it was
                    # locked: the folder itself still carries the mode to give back
                    unlock_dir(root, None)
                    rep["unlocked"].append(c["name"])
                else:                                # a crash between the xattr and the chmod (either way): open, as is
                    try:
                        os.removexattr(root, SAVED_MODE_XATTR, follow_symlinks=False)
                    except OSError:
                        pass

    def _stale_flags(self, rep) -> None:
        """B63: a restore that repaired the last LOST or UNVERIFIED file clears the flag when it returns; killed after
        its done mark, recovery finished it but the flag stayed, with nothing left to repair: the container could never
        be offloaded again and kept reporting missing data. Clear a flag whose cause is gone."""
        ctx = self.ctx
        for c in ctx.db.q("SELECT id, name FROM containers WHERE managed=1 AND attention='lost_files'"):
            if not ctx.db.scalar("SELECT COUNT(*) FROM files WHERE container_id=? AND state='LOST'", (c["id"],), 0):
                ctx.db.update("containers", "id", c["id"], attention=None)
                ctx.clear_notice("lost_files", c["id"])
                ctx.journal.recompute_container_state(c["id"])
                rep.setdefault("flags_cleared", []).append(c["name"])
                left = [r["rel"] for r in ctx.db.q("SELECT rel FROM files WHERE container_id=? AND state='UNVERIFIED'",
                                                   (c["id"],))]
                if left:                         # the reason that stood behind lost_files is shown now
                    ctx.flag_unverified(c["id"], sorted(left), "still not repaired")
        for c in ctx.db.q("SELECT id FROM containers WHERE managed=1 AND attention='unverified_files'"):
            ctx.settle_unverified(c["id"])

    def _unflagged_unverified(self, rep) -> None:
        """B62: a file is marked UNVERIFIED as soon as it is found (during the full verify of an offload, or the re-hash
        of a restore), but the container's ATTENTION and the urgent notice came when the operation returned. A crash
        in between left an UNVERIFIED file in a container with no flag. Flag every such container at start."""
        ctx = self.ctx
        for r in ctx.db.q("SELECT c.id, GROUP_CONCAT(f.rel, char(10)) AS rels FROM containers c JOIN files f ON "
                          "f.container_id=c.id WHERE f.state='UNVERIFIED' AND c.managed=1 AND "
                          "COALESCE(c.attention,'') != 'unverified_files' GROUP BY c.id"):
            c = ctx.row(r["id"])                     # another reason stays shown first; the notice is raised anyway
            rels = sorted(r["rels"].split("\n"))
            ctx.flag_unverified(r["id"], rels, "found by an operation that was interrupted")
            rep.setdefault("unverified_flagged", []).append(c["name"])

    def _verify_local(self, c) -> bool:
        """A LOCAL container found closed: every file the DB expects locally must be there with the same stat."""
        ctx = self.ctx
        # B61: a file the container still lacks (LOST after a listing that missed it) or whose bytes are not proven
        # (UNVERIFIED) keeps it closed and flagged; only a restore (or `resolve`) opens it
        held = ctx.db.scalar("SELECT COUNT(*) FROM files WHERE container_id=? AND state IN ('LOST','UNVERIFIED',"
                             "'EVICTED','EVICTING','RESTORING')", (c["id"],), 0)
        if held:
            return False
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
