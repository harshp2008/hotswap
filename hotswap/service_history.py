"""Going back: the operation log and `undo`, and bringing an older version back from Drive history.

Part of `Service` (see `service.py`).
"""

from __future__ import annotations

import json
import os

from .errors import Offline, Refused, RemoteError, VerifyMismatch
from .lock import describe, window
from .oplog import UNDOABLE_OPS
from .safepath import UnsafePath, place, sign, split_rel
from .service_common import Job, _Null, _parse_age
from .sync import manifest_rel
from .util import gb, md5_file


class HistoryCommands:
    """`Service`'s `log`, `undo`, `history-list` and `history-restore` commands."""

    # ---- log, undo -----------------------------------------------------------------------------------------------------------------------
    def cmd_log(self, args, who) -> dict:
        """`log`: the operation log, optionally with transactions."""
        ctx = self.ctx
        since = args.get("since")
        if isinstance(since, str):
            since = self.clock.now() - _parse_age(since)
        cid = ctx.resolve(args["container"], managed=False)["id"] if args.get("container") else None
        entries = ctx.oplog.list(since=since, container_id=cid, kind=args.get("kind"), who=args.get("who"),
                                 limit=int(args.get("limit", 200)))
        out = {"entries": entries}
        if args.get("txns"):
            out["txns"] = [dict(t) for t in ctx.db.q("SELECT * FROM txns ORDER BY id DESC LIMIT ?", (int(args.get("limit", 200)),))]
        return out

    def cmd_undo(self, args, who) -> dict:
        """`undo`: take back one log entry."""
        ctx = self.ctx
        e = ctx.oplog.get(int(args["id"]))
        if e is None:
            raise Refused("no such log entry", code="not_found")
        if e["undone_by"] is not None:
            raise Refused(f"entry {e['id']} was already undone by entry {e['undone_by']}", code="already_undone")
        if not e["undo_json"]:
            raise Refused("this entry cannot be undone", code="not_undoable")
        r = json.loads(e["undo_json"])
        op = r["op"]
        if op not in UNDOABLE_OPS:
            raise Refused(f"cannot undo '{op}'", code="not_undoable")
        cid = r.get("container")
        if op in ("offload", "restore"):
            if op == "restore":
                m = self.ctx.db.one("SELECT 1 FROM containers WHERE id=?", (cid,))
                if not m:
                    raise Refused("unknown container", code="not_found")
                # the Drive copy must still be there (history retention may have removed what the undo needs)
                try:
                    ctx.store.read_json(manifest_rel(ctx.row(cid)["drive_path"]))
                except RemoteError:
                    raise Refused("the Drive copy is no longer available (history retention passed?)", code="undo_unavailable")
            inner = {"container": cid, "_undo_of": e["id"], "force": True, "confirm_large": True, "wait": args.get("wait")}
            res = self.cmd_offload(inner, who) if op == "offload" else self.cmd_restore(inner, who)
            return {"undone": e["id"], "async": True, **res}
        # what runs on this thread takes its turn (B89); the two above are jobs, and who holds the turn must not wait for a job
        if cid and op in ("unmark", "mark", "move"):
            self._refuse_if_queued(cid)
        with self._turn(f"entry {e['id']} was not undone", area=op not in ("pin", "unpin")):
            return self._undo_now(e["id"], who)

    def _undo_now(self, entry: int, who) -> dict:
        """The undo itself; the caller has the turn. Asked again: the entry may have been undone during the wait."""
        ctx = self.ctx
        e = ctx.oplog.get(entry)
        if e["undone_by"] is not None:
            raise Refused(f"entry {e['id']} was already undone by entry {e['undone_by']}", code="already_undone")
        r = json.loads(e["undo_json"])
        op, cid = r["op"], r.get("container")
        if cid and op in ("unmark", "mark", "move"):
            self._refuse_if_queued(cid)
        if op == "unmark":
            self.catalog.unregister(cid, who=who, log=False)
            inverse = {"op": "mark", "container": cid}
            summary = f"undo of #{e['id']}: container unmarked"
        elif op == "mark":
            self.catalog.remanage(cid, who, log=False)
            inverse = {"op": "unmark", "container": cid}
            summary = f"undo of #{e['id']}: container marked again"
        elif op == "pin":
            self.catalog.keep(cid, who, log=False)
            inverse = {"op": "unpin", "container": cid}
            summary = f"undo of #{e['id']}: pinned"
        elif op == "unpin":
            self.catalog.unkeep(cid, who, log=False)
            inverse = {"op": "pin", "container": cid}
            summary = f"undo of #{e['id']}: unpinned"
        elif op == "move":
            cur = ctx.row(cid)["path"]
            self.catalog.move_back(cid, r["to"], who)
            inverse = {"op": "move", "container": cid, "to": cur}
            summary = f"undo of #{e['id']}: moved back to {r['to']}"
        else:
            raise Refused(f"cannot undo '{op}'", code="not_undoable")
        nid = ctx.oplog.record(who, "undo", summary, container_id=cid, undo=inverse, undoes=e["id"])
        ctx.db.update("oplog", "id", e["id"], undone_by=nid)
        ctx.state_changed(cid)
        return {"undone": e["id"], "entry": nid, "summary": summary}

    def _link_undo(self, job: Job) -> None:
        """An undo that ran as a job (offload / restore reversal): link its log entry to the one it undid."""
        ctx = self.ctx
        oid = job.args["undo_of"]
        txn = (job.result or {}).get("txn")
        if not txn:
            return
        e = ctx.db.one("SELECT id FROM oplog WHERE txn_id=? AND kind='undo' ORDER BY id DESC", (txn,))
        if e:
            ctx.db.update("oplog", "id", e["id"], undoes=oid)
            ctx.db.update("oplog", "id", oid, undone_by=e["id"])

    # ---- Drive history ------------------------------------------------------------------------------------------------------------------------
    def cmd_history_list(self, args, who) -> dict:
        """`history-list`: the old versions Drive still has."""
        ctx = self.ctx
        self._need_area()
        prefix = path = None
        if args.get("container"):
            c = ctx.resolve(args["container"], managed=False)
            prefix = c["drive_path"] + "/"
            if args.get("path"):
                path, prefix = f"{c['drive_path']}/{args['path']}", None
        elif args.get("path"):
            path = args["path"]
        vs = ctx.store.versions(path=path, prefix=prefix)
        usage = sum(v.size for v in ctx.store.versions())
        return {"versions": [v.to_dict() for v in vs], "usage_bytes": usage, "max_bytes": gb(self.cfg.history.max_gb),
                "keep_days": self.cfg.history.keep_days, "auto_purge": self.cfg.history.auto_purge}

    def cmd_history_restore(self, args, who) -> dict:
        """Put a version from the history back on Drive (and on the disk). Runs on the caller's thread, but never beside the
        worker (B84): both would move the live copy to the history and write the same name. What can be refused is refused
        at once; after the wait for its turn everything is looked up and asked again."""
        ctx = self.ctx
        self._need_area()
        at = args.get("at")
        if isinstance(at, str):                            # before the wait: "30s" counts from the moment it was typed
            at = self.clock.now() - _parse_age(at) if at.endswith(("d", "h", "m", "s")) and at[:-1].replace(".", "").isdigit() else float(at)
        c, f, rel, path = self._history_target(args)
        asked = self._local_sign(c, rel)                     # B90: what the user said may be replaced
        if args.get("replace_local") and (asked is not None or f is not None and f["state"] in ("SYNCED", "DIRTY", "NEW")):
            self._refuse_if_held(c, rel, "when it was typed")    # B96: before the wait, and in dry-run too
        if ctx.dry_run:
            return {"dry_run": True, "message": "dry-run: the current Drive copy would move to history and the chosen "
                    "version would be put back", "path": path}
        with self._turn(f"{rel} in {c['name']}: nothing was restored"):
            return self._history_restore(args, who, at, self._refuse_if_changed(c["id"], rel, asked))

    def _local_sign(self, c, rel: str):
        """The `sign` of the file at that name. None: no file (or a locked folder)."""
        try:
            return sign(os.lstat(os.path.join(c["path"], rel) if c["kind"] == "dir" else c["path"]))
        except OSError:
            return None

    def _refuse_if_changed(self, cid: str, rel: str, asked):
        """B90: a `history-restore` that has its turn now, perhaps after a long wait. Another file at that name than when it was
        typed, or none any more: the user confirmed replacing something else. Gone because hotswap offloaded it meanwhile
        (verified on Drive first) is no change of the user's. Returns the sign of the file that may be replaced."""
        ctx = self.ctx
        c = ctx.row(cid)
        now = self._local_sign(c, rel)
        if now == asked:
            if now is None and c["locked"] and c["kind"] == "dir":      # only the daemon can look into it
                with window(c["path"]):
                    return self._local_sign(c, rel)
            return now
        if now is None:
            f = ctx.db.one("SELECT state FROM files WHERE container_id=? AND rel=?", (cid, rel))
            if c["locked"] or f is not None and f["state"] == "EVICTED":
                with window(c["path"]) if c["kind"] == "dir" else _Null():
                    return self._local_sign(c, rel)
        raise Refused(f"{rel} in {c['name']}: the file changed meanwhile, while this waited for its turn. Nothing was restored, "
                      "uploaded or moved. Ask again if you still want the older version.", code="file_changed",
                      data={"path": rel})

    def _holders(self, c, rel: str) -> list:
        """B96 (D85): the programs that hold the file at `rel` itself: open, mapped or run from it. A working folder in the
        container, or another file of it, does not count. Found by the path /proc shows, or for a program in another mount
        namespace by the inode (D47)."""
        path = os.path.join(c["path"], rel) if c["kind"] == "dir" else c["path"]
        real = os.path.realpath(path)
        try:
            ino = os.lstat(path).st_ino
        except OSError:                                      # a locked folder: the inode the database knows
            r = self.ctx.db.one("SELECT inode FROM files WHERE container_id=? AND rel=?", (c["id"], rel))
            ino = r["inode"] if r else 0
        return [h for h in self.ctx.handles_fn(c["path"])
                if h.kind != "cwd" and (h.target == real or ino and h.ino == ino)]

    def _refuse_if_held(self, c, rel: str, when: str) -> None:
        """B96 (D85): refuse while a program holds the file that would be replaced, and name it, as an offload does."""
        hs = self._holders(c, rel)
        if hs:
            raise Refused(f"{rel} in {c['name']} is open in {describe(hs)}: nothing was restored. A program that keeps the "
                          "file open would write its next save into the old file, and that save would be lost. Close the "
                          f"program, then ask again (checked {when}).", code="in_use",
                          data={"path": rel, "handles": [h.__dict__ for h in hs[:5]]})

    def _history_target(self, args):
        """(container, file record or None, path inside the container, path on Drive) of a history-restore, or Refused."""
        ctx = self.ctx
        if not isinstance(args.get("path"), str):
            raise Refused("path is required", code="bad_request")
        try:
            split_rel(args["path"])                       # B18: no '..', '.', empty or absolute components
        except UnsafePath:
            raise Refused(f"not a plain relative path: {args['path']!r}", code="bad_request")
        if args.get("container"):
            c = ctx.resolve(args["container"], managed=False)
            rel = args["path"]
            path = f"{c['drive_path']}/{rel}"
        else:
            path = args["path"]
            c = ctx.db.one("SELECT * FROM containers WHERE substr(?, 1, length(drive_path) + 1) = drive_path || '/'", (path,))
            if c is None:
                raise Refused("that path does not belong to a known container", code="not_found")
            rel = path[len(c["drive_path"]) + 1:]
        self._refuse_if_queued(c["id"])
        f = ctx.db.one("SELECT * FROM files WHERE container_id=? AND rel=?", (c["id"], rel))
        if f and f["state"] in ("SYNCED", "DIRTY", "NEW") and not args.get("replace_local"):
            if c["locked"]:
                raise Refused("the container is locked with this file still present; confirm with replace_local",
                              code="needs_confirmation")
            raise Refused(f"{rel} exists locally in {c['name']}; the local file would be replaced. Confirm with replace_local.",
                          code="needs_confirmation", data={"path": rel})
        return c, f, rel, path

    def _history_restore(self, args, who, at, seen) -> dict:
        """The restore itself; the caller has the turn. `seen`: the sign of the local file that may be replaced."""
        ctx = self.ctx
        c, f, rel, path = self._history_target(args)
        local_present = bool(f and f["state"] in ("SYNCED", "DIRTY", "NEW") and not c["locked"])
        confirmed = bool(args.get("replace_local"))
        if confirmed and seen is not None:
            self._refuse_if_held(c, rel, "when its turn came")   # B96: before anything on Drive moves
        held: list = []

        def busy():                                          # B96: the last look at /proc, right before the rename
            held[:] = self._holders(c, rel)
            return bool(held)
        v = ctx.store.restore_version(path, version=args.get("version"), at=at, container_id=c["id"])
        entry = ctx.store.stat(path)
        with ctx.db.tx():
            if f is None:
                ctx.db.exec("INSERT INTO files(container_id,rel,state,type,size,mtime_ns,inode,mode,drive_md5) "
                            "VALUES(?,?,?,?,?,?,0,420,?)", (c["id"], rel, "EVICTED" if c["state"] != "LOCAL" else "NEW",
                                                            "file", entry.size, 0, entry.md5))
                f = ctx.db.one("SELECT * FROM files WHERE container_id=? AND rel=?", (c["id"], rel))
            else:
                ctx.db.update("files", "id", f["id"], size=entry.size, drive_md5=entry.md5)
            ctx.db.update("containers", "id", c["id"], generation=c["generation"] + 1)
        replaced_local = False
        local_outcome = None
        if local_present or confirmed and f["state"] in ("SYNCED", "DIRTY", "NEW"):
            local_outcome = self._replace_local(c, f, entry, replace=confirmed, seen=seen, busy=busy)
        elif f["state"] == "NEW" and c["state"] == "LOCAL":
            local_outcome = self._replace_local(c, f, entry, replace=False)
        elif c["state"] == "LOCAL" and f["state"] in ("USER_DELETED",):
            local_outcome = self._replace_local(c, f, entry, replace=False)
        replaced_local = local_outcome in ("placed", "same")
        if local_outcome in ("changed", "in_use"):
            self._kept_the_save(c, f, rel, v, entry, who, held if local_outcome == "in_use" else None)
        self.sync.write_manifest(ctx.row(c["id"]))
        ctx.oplog.record(who, "history_restore", f"{rel} in {c['name']} put back from history version {v.version}",
                         container_id=c["id"], subject=rel, after={"version": v.version, "md5": entry.md5})
        return {"restored": rel, "version": v.version, "container": c["name"], "replaced_local": replaced_local,
                "local_outcome": local_outcome, "next_restore_downloads_it": not replaced_local and c["state"] != "LOCAL"}

    def _kept_the_save(self, c, f, rel: str, v, entry, who, held=None) -> None:
        """B91: the file was saved (or deleted) while the older version was fetched, so nothing on the disk was replaced. On
        Drive the older version is live by now and the copy before it is in the history; the next sync uploads the save and
        moves the older version back to the history. DIRTY at once: a save that keeps size and date is not seen by a scan.
        B96: the same when a program opened the file meanwhile (`held`: the handles found by the last look)."""
        ctx = self.ctx
        why = (f"{describe(held)} opened the file while version {v.version} was fetched" if held else
               f"the file changed while version {v.version} was fetched")
        with ctx.db.tx():
            if ctx.db.one("SELECT state FROM files WHERE id=?", (f["id"],))["state"] == "SYNCED":
                ctx.journal.set_file_state(f["id"], "DIRTY")
            ctx.oplog.record(who, "history_restore", f"{rel} in {c['name']}: {why}, so the local file was kept; the next sync "
                             "uploads it", container_id=c["id"],
                             subject=rel, after={"version": v.version, "md5": entry.md5, "kept_local": True})
        try:
            self.sync.write_manifest(ctx.row(c["id"]))
        except (RemoteError, Offline):
            pass                                             # the generation is ahead of it: the next tick writes it
        if held:
            raise Refused(f"{rel} in {c['name']}: {describe(held)} opened the file while the older version was being fetched. "
                          "Your file was kept and nothing on this computer was replaced. The next sync puts your file on Drive; "
                          "the older version stays in the history. Close the program, then ask again if you still want the "
                          "older version.", code="in_use",
                          data={"path": rel, "kept_local": True, "handles": [h.__dict__ for h in held[:5]]})
        raise Refused(f"{rel} in {c['name']}: the file changed while the older version was being fetched. Your file was kept and "
                      "nothing on this computer was replaced. The next sync puts your file on Drive; the older version stays "
                      "in the history. Close the program that writes the file, then ask again if you still want the older "
                      "version.", code="file_changed", data={"path": rel, "kept_local": True})

    def _replace_local(self, c, f, entry, *, replace: bool, seen=None, busy=None) -> str:
        """Download the restored Drive version to the local name (stage, verified, then placed). An existing local
        file is replaced only when the user confirmed it (`replace`); otherwise a file that appeared since the last
        scan is kept (B9), and nothing is written through a symlinked folder (B8). `seen`: the sign of the file that was
        confirmed; any other one is kept too (B91). `busy`: asked right before the rename whether a program holds the file
        (B96). Returns the place() outcome."""
        ctx = self.ctx
        stage = os.path.join(ctx.stage_dir, "hist")
        os.makedirs(stage, exist_ok=True)
        tmp = os.path.join(stage, f"{f['id']}.part")
        ctx.store.download(f"{c['drive_path']}/{f['rel']}", tmp)
        if md5_file(tmp) != entry.md5:
            os.unlink(tmp)
            raise VerifyMismatch("downloaded history version does not match")
        base, rel = (c["path"], f["rel"]) if c["kind"] == "dir" else (os.path.dirname(c["path"]), os.path.basename(c["path"]))
        with window(c["path"]) if c["kind"] == "dir" else _Null():
            outcome, st = place(tmp, base, rel, want_md5=entry.md5, replace=replace,
                                **({"expect": seen, "busy": busy} if replace else {}))
        if outcome in ("changed", "in_use"):
            return outcome
        if outcome not in ("placed", "same"):
            ctx.notice("restore_conflict", "urgent", f"{c['name']}: {f['rel']} was not replaced locally ("
                       f"{'an entry appeared at that name' if outcome == 'conflict' else 'its folder is a symlink'}); "
                       "the Drive copy holds the restored version", container_id=c["id"])
            return outcome
        ctx.db.update("files", "id", f["id"], size=st.st_size, mtime_ns=st.st_mtime_ns, inode=st.st_ino,
                      local_md5=entry.md5, drive_md5=entry.md5, verified_at=ctx.clock.now(), error=None, deleted_at=None)
        cur = ctx.db.one("SELECT state FROM files WHERE id=?", (f["id"],))["state"]
        if cur != "SYNCED":
            ctx.db.update("files", "id", f["id"], state="SYNCED")      # content now equals Drive by construction
        return outcome
