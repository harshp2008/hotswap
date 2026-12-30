"""Upload side: the sync loop for one container, the manifest, and propagation of the user's own deletions.

Nothing is overwritten or removed on Drive except through DriveStore (history move first).
A file becomes SYNCED only after BOTH the upload verified (Drive size + MD5 == local) AND the local stat did
not change during the upload; a container is evictable only when all of its files are SYNCED.
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field

from .clockguard import BACK_S
from .errors import AuthBroken, DuplicateName, Offline, RateLimited, Refused, RemoteError, VerifyMismatch
from .faults import crashpoint
from .util import DAY, gb, md5_file

MANIFEST = ".hotswap-manifest.json"
MAX_BACKOFF_S = 30 * 60


def manifest_rel(drive_path: str) -> str:
    """Where a container's manifest lives on Drive."""
    return f"{drive_path}/{MANIFEST}"


@dataclass
class SyncResult:
    """What one sync did."""
    uploaded: int = 0
    bytes: int = 0
    deferred: str | None = None
    errors: list = field(default_factory=list)
    skipped_overwrite: int = 0
    manifest_written: bool = False
    changed_during_upload: int = 0

    def to_dict(self) -> dict:
        """The result as an API reply."""
        return dict(self.__dict__)


class SyncEngine:
    """Uploads new and changed files and writes each container's manifest."""
    def __init__(self, ctx):
        self.ctx = ctx

    # ---- manifest ----------------------------------------------------------------------------------------------
    def build_manifest(self, c) -> dict:
        """The manifest the database says Drive should have."""
        ctx = self.ctx
        rows = ctx.db.q("SELECT * FROM files WHERE container_id=? AND state IN "
                        "('SYNCED','EVICTING','EVICTED','RESTORING','USER_DELETED','LOST','UNVERIFIED') ORDER BY rel",
                        (c["id"],))
        col = ctx.db.one("SELECT name FROM collections WHERE id=?", (c["collection_id"],))
        root_mode = None
        try:
            root_mode = c["saved_mode"] if c["locked"] else (os.lstat(c["path"]).st_mode & 0o7777)
        except OSError:
            root_mode = c["saved_mode"]
        return {
            "version": 1, "container_id": c["id"], "name": c["name"], "collection": col["name"] if col else None,
            "kind": c["kind"], "area_id": ctx.area_id, "drive_path": c["drive_path"], "generation": c["generation"],
            "written_at": ctx.clock.now(), "root_mode": root_mode,
            **({"root_mtime_ns": c["root_mtime_ns"]} if c["root_mtime_ns"] is not None else {}),
            "files": [{"path": r["rel"], "size": r["size"], "mode": r["mode"], "mtime_ns": r["mtime_ns"],
                       "md5": r["drive_md5"] if r["type"] == "file" else None, "type": r["type"],
                       "target": r["link_target"],
                       **({"xattrs": json.loads(r["xattrs"])} if r["xattrs"] else {}),
                       **({"sparse": True} if r["sparse"] else {})} for r in rows],
            "dirs": [{"path": d[0], "mode": d[1],
                      **({"mtime_ns": d[2]} if len(d) > 2 and d[2] is not None else {}),
                      **({"xattrs": json.loads(d[3])} if len(d) > 3 and d[3] else {})}
                     for d in json.loads(c["dirs_json"] or "[]")],
        }

    def write_manifest(self, c, *, verify: bool = False) -> str:
        """Write the manifest from the database; returns the MD5 of the bytes written. `verify` reads the object's size
        and MD5 back from Drive and changes nothing in the database unless they match."""
        ctx = self.ctx
        c = ctx.row(c["id"])
        gen = c["generation"]
        data = json.dumps(self.build_manifest(c), indent=1, sort_keys=True).encode()
        ctx.store.put_bytes(manifest_rel(c["drive_path"]), data, container_id=c["id"])
        md5 = hashlib.md5(data).hexdigest()
        if verify:
            e = ctx.store.stat(manifest_rel(c["drive_path"]))
            if e is None or e.size != len(data) or e.md5 != md5:
                raise VerifyMismatch(f"{c['name']}: the manifest on Drive does not match what was written "
                                     f"({'missing' if e is None else f'{e.size} bytes, md5 {e.md5}'}; expected "
                                     f"{len(data)} bytes, md5 {md5}). Nothing else was changed.")
        ctx.db.update("containers", "id", c["id"], manifest_gen=gen)
        if c["attention"] == "manifest_missing":           # B64: the flag's cause is gone once a manifest is written
            ctx.db.update("containers", "id", c["id"], attention=None)
            ctx.clear_notice("manifest_missing", c["id"])
            self._reflag(c["id"], c["name"])
            ctx.state_changed(c["id"])
        return md5

    def _reflag(self, cid: str, name: str) -> None:
        """One reason is shown at a time: clearing one must show what was standing behind it (B63's lesson)."""
        ctx = self.ctx
        rels = {s: [r["rel"] for r in ctx.db.q("SELECT rel FROM files WHERE container_id=? AND state=? ORDER BY rel",
                                               (cid, s))] for s in ("LOST", "UNVERIFIED")}
        if rels["LOST"]:
            ctx.db.update("containers", "id", cid, attention="lost_files")
            ctx.notice("lost_files", "urgent", f"{name}: {len(rels['LOST'])} file(s) are missing on Drive (data loss): "
                       f"{rels['LOST'][0]}. Container stays locked.", container_id=cid, data={"lost": rels["LOST"][:50]})
        if rels["UNVERIFIED"]:
            ctx.flag_unverified(cid, rels["UNVERIFIED"], "still not repaired")

    def live_manifest(self, c) -> dict | None:
        """The manifest now on Drive, or None."""
        try:
            return self.ctx.store.read_json(manifest_rel(c["drive_path"]))
        except (RemoteError, ValueError):
            return None

    # ---- retry / backoff -----------------------------------------------------------------------------------------
    def _fail(self, c, msg: str) -> None:
        ctx = self.ctx
        n = c["retry_count"] + 1
        delay = min(2 ** (n - 1) * 60, MAX_BACKOFF_S)      # 1, 2, 4 ... minutes, capped at 30
        ctx.db.update("containers", "id", c["id"], retry_count=n, next_retry_at=ctx.clock.now() + delay, last_error=msg[:300])

    def _ok(self, c) -> None:
        self.ctx.db.update("containers", "id", c["id"], retry_count=0, next_retry_at=None, last_error=None)

    def _daily_budget(self) -> int:
        ctx = self.ctx
        day = int(ctx.clock.now() // DAY)
        d = ctx.db.get_json("upload_day", {"day": day, "bytes": 0})
        if d["day"] != day:
            d = {"day": day, "bytes": 0}
        return gb(ctx.cfg.sync.daily_upload_cap_gb) - d["bytes"]

    def _add_uploaded(self, n: int) -> None:
        day = int(self.ctx.clock.now() // DAY)
        d = self.ctx.db.get_json("upload_day", {"day": day, "bytes": 0})
        if d["day"] != day:
            d = {"day": day, "bytes": 0}
        d["bytes"] += n
        self.ctx.db.set_json("upload_day", d)

    # ---- the sync of one container -------------------------------------------------------------------------------
    def sync_container(self, cid: str, *, force: bool = False) -> SyncResult:
        """Bring one local container's Drive copy up to date."""
        ctx = self.ctx
        res = SyncResult()
        c = ctx.row(cid)
        if c["state"] != "LOCAL" or c["locked"]:
            res.deferred = "not_local"
            return res
        if not c["managed"]:
            res.deferred = "not_managed"
            return res
        if ctx.busy.get(cid) not in (None, "sync"):        # B10: never next to an offload/restore of the same container
            res.deferred = "busy"
            return res
        if ctx.observe:                                  # D8: observe uploads nothing (it only reports)
            res.deferred = "observe"
            return res
        now = ctx.clock.now()
        if not force:
            # B83 (D77): a stamp from the future was written while the date was ahead. It does not hold an upload back until
            # the date catches up: nothing local is deleted by one, and a file that is still being written is found by the
            # stat before and after. Only here: the cleaner reads the same stamp as "just changed" (D63).
            if c["next_retry_at"] and 0 < c["next_retry_at"] - now <= MAX_BACKOFF_S + BACK_S:
                res.deferred = "backoff"
                return res
            if c["last_change_seen"] and -BACK_S <= now - c["last_change_seen"] < ctx.settle_s():
                res.deferred = "settling"
                return res
            if ctx.handles_fn(c["path"]) and c["kind"] == "dir":
                res.deferred = "active"
                return res
        if not ctx.area.check().ok:
            res.deferred = "area_unmounted"
            return res
        if not ctx.store.reachable():
            res.deferred = "offline"
            return res
        todo = ctx.db.q("SELECT * FROM files WHERE container_id=? AND state IN ('NEW','DIRTY') ORDER BY rel", (cid,))
        files = []
        for f in todo:
            if f["type"] == "symlink":                   # no Drive object: the manifest carries it
                ctx.journal.set_file_state(f["id"], "SYNCED", verified_at=now)
                ctx.db.update("containers", "id", cid, generation=ctx.row(cid)["generation"] + 1)
                continue
            files.append(f)
        # a folder container goes in batches (D29); a file-mode container is one file
        units = self._batches(c, files, res) if c["kind"] == "dir" else files
        for unit in units:
            in_unit = [u[0] for u in unit] if c["kind"] == "dir" else [unit]
            try:
                if c["kind"] == "dir":
                    self._upload_batch(c, unit, res)
                else:
                    self._upload_one(c, unit, res)
            except (Offline, AuthBroken) as e:
                res.deferred = "offline" if isinstance(e, Offline) else "auth_broken"
                res.errors.append(str(e))
                self._fail(ctx.row(cid), str(e))
                if isinstance(e, AuthBroken):
                    ctx.notice("auth_broken", "urgent", "Google Drive login is broken: no uploads or offloads until "
                               "`rclone config reconnect gdrive:` is run", data={"error": str(e)})
                return res
            except RateLimited as e:
                res.deferred = "rate_limited"
                res.errors.append(str(e))
                self._halve_tps()
                self._fail(ctx.row(cid), str(e))
                return res
            except DuplicateName as e:
                res.errors.append(str(e))
                ctx.db.update("containers", "id", cid, attention="duplicate_names")
                ctx.notice("duplicate_names", "urgent", f"{c['name']}: duplicate names on Drive; sync stopped",
                           container_id=cid, data={"error": str(e)})
                return res
            except (RemoteError, VerifyMismatch) as e:
                for f in in_unit:
                    res.errors.append(f"{f['rel']}: {e}")
                    ctx.db.update("files", "id", f["id"], error=str(e)[:300])
                self._fail(ctx.row(cid), str(e))
                continue
            except OSError as e:                         # file vanished / unreadable while hashing: next scan decides
                res.errors.append(f"{in_unit[0]['rel']}: {e}")
                continue
            if res.deferred and c["kind"] != "dir":
                return res
        if res.deferred:
            return res
        c = ctx.row(cid)
        pending = ctx.db.scalar("SELECT COUNT(*) FROM files WHERE container_id=? AND state IN ('NEW','DIRTY')", (cid,), 0)
        if not res.errors and pending == 0:
            if c["generation"] > c["manifest_gen"] or not self._manifest_ok(c):
                try:
                    self.write_manifest(c)
                    res.manifest_written = True
                except Refused as e:                     # D8: dry-run never overwrites the manifest; only planned
                    if e.code not in ("dry_run", "observe_mode"):
                        raise
                    res.skipped_overwrite += 1
                    return res
                except (RemoteError, Offline) as e:
                    res.errors.append(f"manifest: {e}")
                    self._fail(ctx.row(cid), str(e))
                    return res
            ctx.db.update("containers", "id", cid, last_verified=now)
            self._ok(ctx.row(cid))
            ctx.clear_notice("drive_missing", cid)       # D72: every file of it is on Drive again
        return res

    def _manifest_ok(self, c) -> bool:
        try:
            return self.ctx.store.stat(manifest_rel(c["drive_path"])) is not None
        except RemoteError:
            return False

    def _halve_tps(self) -> None:
        ctx = self.ctx
        ctx.db.set_json("tps_halved_until", ctx.clock.now() + 3600)
        if hasattr(ctx.remote, "tpslimit"):
            ctx.remote.tpslimit = max(0.5, ctx.cfg.sync.tpslimit / 2)

    def _hash_one(self, path: str, res: SyncResult, budget: int):
        """(stat, md5) of a file that held still while it was hashed, or None."""
        crashpoint("sync.before_upload")
        st1 = os.lstat(path)
        if st1.st_size > budget:
            res.deferred = "upload_limit"
            return None
        md5 = md5_file(path)
        st_h = os.lstat(path)
        if (st1.st_size, st1.st_mtime_ns, st1.st_ino) != (st_h.st_size, st_h.st_mtime_ns, st_h.st_ino):
            res.changed_during_upload += 1                # changed while hashing: stays DIRTY, retried when quiet
            return None
        return st1, md5

    def _batches(self, c, files, res: SyncResult):
        """Hash and group the files for one rclone call each. Stops (deferred) at the daily upload limit."""
        cfg = self.ctx.cfg.sync
        batch, size, budget = [], 0, self._daily_budget()
        for f in files:
            try:
                got = self._hash_one(os.path.join(c["path"], f["rel"]), res, budget - size)
            except OSError as e:
                res.errors.append(f"{f['rel']}: {e}")
                continue
            if res.deferred:
                break
            if got is None:
                continue
            batch.append((f, got[0], got[1]))
            size += got[0].st_size
            if len(batch) >= cfg.batch_files or size >= gb(cfg.batch_gb):
                limit, res.deferred = res.deferred, None
                yield batch
                res.deferred = res.deferred or limit
                batch, size, budget = [], 0, self._daily_budget()
        if batch:
            limit, res.deferred = res.deferred, None
            yield batch
            res.deferred = res.deferred or limit

    def _upload_batch(self, c, batch, res: SyncResult) -> None:
        ctx = self.ctx
        out = ctx.store.put_batch(c["path"], c["drive_path"], [(f["rel"], md5, st.st_size) for f, st, md5 in batch],
                                  container_id=c["id"])
        failed = None
        for f, st1, md5 in batch:
            got = out[f["rel"]]
            if got is None:
                self._overwrite_planned(c, f, res)
            elif isinstance(got, VerifyMismatch):
                failed = got
                res.errors.append(f"{f['rel']}: {got}")
                ctx.db.update("files", "id", f["id"], error=str(got)[:300])
            else:
                crashpoint("sync.after_upload")
                try:
                    self._record_uploaded(c, f, st1, md5, got, res)
                except OSError as e:
                    res.errors.append(f"{f['rel']}: {e}")
        if failed is not None:
            self._fail(ctx.row(c["id"]), str(failed))

    def _overwrite_planned(self, c, f, res: SyncResult) -> None:
        res.skipped_overwrite += 1                        # D8: Drive overwrites are only planned in dry-run
        self.ctx.notice("dry_run_overwrite", "info", f"dry-run: would move the old Drive copy of {f['rel']} to "
                        "history and upload the new one", container_id=c["id"])

    def _upload_one(self, c, f, res: SyncResult) -> None:
        ctx = self.ctx
        path = os.path.join(c["path"], f["rel"]) if c["kind"] == "dir" else c["path"]
        got = self._hash_one(path, res, self._daily_budget())
        if got is None:
            return
        st1, md5 = got
        rel = f"{c['drive_path']}/{f['rel']}"
        if ctx.dry_run:
            cur = ctx.store.stat(rel)
            if cur is not None and cur.md5 != md5:
                self._overwrite_planned(c, f, res)
                return
        entry = ctx.store.put_file(path, rel, md5=md5, size=st1.st_size, container_id=c["id"])
        crashpoint("sync.after_upload")
        self._record_uploaded(c, f, st1, md5, entry, res)

    def _record_uploaded(self, c, f, st1, md5, entry, res: SyncResult) -> None:
        """The Drive copy is verified; SYNCED only if the local file did not change meanwhile."""
        ctx = self.ctx
        path = os.path.join(c["path"], f["rel"]) if c["kind"] == "dir" else c["path"]
        st2 = os.lstat(path)
        now = ctx.clock.now()
        if (st1.st_size, st1.st_mtime_ns, st1.st_ino) != (st2.st_size, st2.st_mtime_ns, st2.st_ino):
            res.changed_during_upload += 1                # the file changed during the upload: not proven, stays DIRTY
            ctx.db.update("files", "id", f["id"], size=st2.st_size, mtime_ns=st2.st_mtime_ns, inode=st2.st_ino,
                          error="changed during upload")
            if f["state"] not in ("NEW", "DIRTY"):
                ctx.journal.set_file_state(f["id"], "DIRTY")
            ctx.db.update("containers", "id", c["id"], last_change_seen=now)
            return
        with ctx.db.tx():                                 # D70: the entry goes in the commit that names the object
            ctx.journal.set_file_state(f["id"], "SYNCED", local_md5=md5, drive_md5=entry.md5, verified_at=now, error=None,
                                       size=st1.st_size, mtime_ns=st1.st_mtime_ns, inode=st1.st_ino)
            ctx.db.update("containers", "id", c["id"], generation=ctx.row(c["id"])["generation"] + 1)
            ctx.store.upload_settled(f"{c['drive_path']}/{f['rel']}")
        self._add_uploaded(st1.st_size)
        res.uploaded += 1
        res.bytes += st1.st_size
        ctx.events.emit("progress", op="sync", container=c["id"], file=f["rel"], bytes=st1.st_size)

    # ---- user deletions: after the grace period the Drive copy goes to history --------------------------------------
    def propagate_user_deletes(self) -> list:
        """Move files the user deleted to history, after the grace time."""
        ctx = self.ctx
        guard = ctx.clock_guard
        grace = ctx.cfg.sync.delete_grace_hours * 3600
        out = []
        if guard.holds_removals():                       # D64
            return out
        for c in ctx.db.q("SELECT * FROM containers WHERE managed=1 AND attention IS NULL"):
            rows = [r for r in ctx.db.q("SELECT * FROM files WHERE container_id=? AND state='USER_DELETED' AND "
                                        "deleted_at IS NOT NULL", (c["id"],))
                    if guard.age(r["deleted_at"]) >= grace]               # D63: time that passed, not the date
            if not rows or c["id"] in ctx.busy:
                continue
            if guard.holds_removals():                   # a jump since the ages were measured
                break
            plan = [(r["rel"], r["size"], r["drive_md5"]) for r in rows]
            if ctx.dry_run:
                ctx.journal.begin_txn("REMOTE_DELETE", c["id"], who="auto", rules="user_deleted+grace",
                                      reason=f"{len(rows)} file(s) deleted by you more than {ctx.cfg.sync.delete_grace_hours:g}h ago",
                                      rows=plan, dry_run=True)
                continue
            if not ctx.store.reachable():
                continue
            tid = ctx.journal.begin_txn("REMOTE_DELETE", c["id"], who="auto", rules="user_deleted+grace",
                                        reason=f"{len(rows)} file(s) deleted by you more than {ctx.cfg.sync.delete_grace_hours:g}h ago",
                                        rows=plan)
            done = []
            for r in rows:
                local = os.path.join(c["path"], r["rel"]) if c["kind"] == "dir" else c["path"]
                if os.path.lexists(local):               # B17: it came back since the scan: the next scan decides
                    continue
                try:
                    ctx.store.remove(f"{c['drive_path']}/{r['rel']}", container_id=c["id"])
                except RemoteError:
                    continue
                crashpoint("remote_delete.after_history_move")
                done.append(r)
            with ctx.db.tx():
                for r in done:
                    ctx.db.exec("DELETE FROM files WHERE id=?", (r["id"],))
                ctx.journal.mark_done(tid, [r["rel"] for r in done])
                ctx.db.update("containers", "id", c["id"], generation=c["generation"] + 1)
                ctx.journal.finish(tid, "DONE" if len(done) == len(rows) else "CANCELLED",
                                   f"{len(done)} Drive object(s) moved to history")
            ctx.oplog.record("user", "user_delete", f"{len(done)} file(s) you deleted were removed from Drive "
                             "(moved to history)", container_id=c["id"], txn_id=tid)
            if done:                                     # B20: a locked container is never synced, so its manifest
                try:                                     # would keep listing the removed files until a restore
                    self.write_manifest(ctx.row(c["id"]))
                except (RemoteError, Refused):
                    pass                                 # the generation stays ahead; restore skips dropped rows
            out.append((c["id"], len(done)))
        return out

    def process_remote_deletes(self) -> list:
        """Whole-container 'Delete from Drive' requests whose grace period ended (D22)."""
        ctx = self.ctx
        guard = ctx.clock_guard
        out = []
        if guard.holds_removals():                       # D64
            return out
        for t in ctx.journal.unfinished("REMOTE_DELETE"):
            params = json.loads(t["params_json"] or "{}")
            grace = (t["due_at"] or t["created_at"]) - t["created_at"]       # the grace in force when it was asked
            if not params.get("whole_container") or guard.age(t["created_at"]) < grace or ctx.dry_run:
                continue
            if not ctx.store.reachable():
                continue
            if guard.holds_removals():                   # a jump since the age was measured
                break
            n = ctx.store.remove_tree(params["drive_path"], container_id=t["container_id"])
            ctx.journal.mark_done(t["id"], [r["rel"] for r in ctx.journal.pending_rows(t["id"])])
            ctx.journal.finish(t["id"], "DONE", f"{n} Drive object(s) moved to history")
            ctx.oplog.record("user", "user_delete", f"Drive copy of unmarked container removed into history ({n} objects)",
                             container_id=t["container_id"], txn_id=t["id"])
            out.append(t["id"])
        return out
