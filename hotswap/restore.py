"""The restore transaction (DESIGN.md "Restore transaction, in order").

 1. compute the missing files and bytes from the manifest                      (prepare)
 2. make room first if free space is short                                      (service, via policy + offload)
 3. reserve the bytes, write RESTORE plan rows (one commit)
 4. each file: download to a staging name, check size + MD5 against the manifest, fsync, atomic rename   [invariant 4]
 5. recreate folders, modes and symlinks, then unlock - always last                                      [invariant 5]
 6. files already present are re-hashed against the manifest before they are trusted

D7: the downloads go to `<mount>/.hotswap-stage/<txn>/` (same filesystem, so the rename is atomic) and the
container root is opened for the length of one rename only.
"""
from __future__ import annotations

import errno
import json
import os
import shutil
import stat
import time

from .errors import DiskFull, DuplicateName, Offline, Refused, RemoteError, VerifyMismatch
from .events import CancelToken, Stopped, stop_when
from .faults import crashpoint
from .lock import unlock_dir, window
from .safepath import UnsafePath, fsync_at, lstat_at, open_dir, place, split_rel
from .sync import manifest_rel
from .util import apply_xattrs, fsync_dir, gb, md5_file, punch_zero_holes

KEPT_DIR = ".hotswap-kept"


def _xjson(x) -> str | None:
    return json.dumps(x, sort_keys=True) if x else None         # D40: local bytes a restore replaced; never deleted by hotswap


class Prep:
    """What a restore will fetch and what it cannot."""
    def __init__(self):
        self.manifest: dict = {}
        self.download: list = []          # manifest entries to fetch (dicts with path,size,md5,mode,type...)
        self.symlinks: list = []
        self.lost: list = []              # (rel, note)
        self.corrupt: list = []           # present files failing the re-hash
        self.needed_bytes = 0
        self.kept_dirty: list = []        # present, changed after the sync: your edit wins, never overwritten

    def to_dict(self) -> dict:
        """The summary as an API reply."""
        return {"needed_bytes": self.needed_bytes, "files": len(self.download), "symlinks": len(self.symlinks),
                "lost": self.lost, "corrupt": self.corrupt, "kept_dirty": self.kept_dirty}


class _Nullcm:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def unplaced(ctx, c) -> None:
    """A restore stops: where its unfinished files go. EVICTED, except for a file that is still there exactly as it
    was recorded (a present file that failed its re-hash and was not replaced yet). As EVICTED, the next restore would
    take the rotten bytes for your edit (B45); as SYNCED (the B45 fix) it would be a lying record (B47). It is
    UNVERIFIED: flagged, locked, never uploaded or evicted, and the next restore repairs it."""
    is_dir = c["kind"] == "dir"
    rows = ctx.db.q("SELECT * FROM files WHERE container_id=? AND state='RESTORING'", (c["id"],))
    if not rows:
        return
    bad = []
    with window(c["path"]) if is_dir and os.path.isdir(c["path"]) else _Nullcm():
        for r in rows:
            try:
                st = os.lstat(os.path.join(c["path"], r["rel"]) if is_dir else c["path"])
                same = stat.S_ISREG(st.st_mode) and (st.st_size, st.st_mtime_ns, st.st_ino) == \
                    (r["size"], r["mtime_ns"], r["inode"])
            except OSError:
                same = False
            ctx.journal.set_file_state(r["id"], "UNVERIFIED" if same else "EVICTED",
                                       **({"error": "a repair from Drive did not finish"} if same else {}))
            if same:
                bad.append(r["rel"])
    ctx.flag_unverified(c["id"], bad, "a restore stopped before it could repair them")


def kept_path(ctx, tid: int, rel: str) -> str:
    """Where the local bytes of a file a restore replaces are kept (D40): `<area>/.hotswap-kept/<time>-txn<id>/<rel>`."""
    return os.path.join(ctx.mount, KEPT_DIR, f"{time.strftime('%Y%m%d-%H%M%S', time.gmtime(ctx.clock.now()))}-txn{tid}", rel)


def _kept_any(keep: str) -> bool:
    d, b = os.path.dirname(keep), os.path.basename(keep)
    try:
        return any(n == b or n.startswith(b + ".") for n in os.listdir(d))
    except OSError:
        return False


class RestoreEngine:
    """Restore a container: fetch to a stage folder, verify, then move each file into place."""
    def __init__(self, ctx, sync):
        self.ctx = ctx
        self.sync = sync

    # ---- step 1 ---------------------------------------------------------------------------------------------------
    def prepare(self, cid: str, *, include_user_deleted: bool = False) -> Prep:
        """Read the manifest and the local files and decide what to fetch."""
        ctx = self.ctx
        c = ctx.row(cid)
        p = Prep()
        try:
            man = ctx.store.read_json(manifest_rel(c["drive_path"]))
        except RemoteError as e:
            if isinstance(e, (Offline,)) or getattr(e, "code", "") in ("offline", "auth_broken", "rate_limited"):
                raise
            ctx.db.update("containers", "id", cid, attention="manifest_missing")
            hint = f"`hotswap resolve {c['name']} --action rewrite_manifest` writes it again from the database"
            ctx.notice("manifest_missing", "urgent", f"{c['name']}: the manifest on Drive is missing or unreadable. If it "
                       f"was deleted there, {hint}.", container_id=cid, data={"error": str(e)})
            raise Refused(f"the manifest on Drive is missing; cannot restore. {hint}.", code="manifest_missing")
        if man.get("container_id") != cid:
            raise Refused("the manifest on Drive belongs to a different container", code="manifest_mismatch")
        p.manifest = man
        try:
            live = {e.path: e for e in ctx.store.lsjson(c["drive_path"], recursive=True) if not e.is_dir}
        except DuplicateName:
            raise
        rows = {r["rel"]: r for r in ctx.db.q("SELECT * FROM files WHERE container_id=?", (cid,))}
        is_dir = c["kind"] == "dir"
        newly_unverified: list = []
        for m in man["files"]:
            rel = m["path"]
            r = rows.get(rel)
            if r is None and c["generation"] > (man.get("generation") or 0):
                continue      # B20: the catalog is newer than this manifest and dropped the row (a propagated deletion)
            if r is None:                                          # rebuilt catalog: the row comes from the manifest
                ctx.db.exec("INSERT INTO files(container_id,rel,state,type,size,mtime_ns,inode,mode,drive_md5,link_target,"
                            "xattrs,sparse) VALUES(?,?,'EVICTED',?,?,?,0,?,?,?,?,?)",
                            (cid, rel, m["type"], m["size"], m["mtime_ns"], m["mode"], m["md5"], m.get("target"),
                             _xjson(m.get("xattrs")), int(bool(m.get("sparse")))))
                r = ctx.db.one("SELECT * FROM files WHERE container_id=? AND rel=?", (cid, rel))
            st = r["state"]
            # B55: LOST is retried: a listing that missed a file once (stale, partial, a Drive hiccup) must not keep
            # a good Drive copy from ever being restored. If it is still missing it simply stays LOST.
            need = st in ("EVICTED", "RESTORING", "LOST") or (include_user_deleted and st == "USER_DELETED")
            if m["type"] == "symlink":
                if need:
                    p.symlinks.append(m)
                continue
            if need:
                e = live.get(rel)
                if e is None:
                    p.lost.append((rel, self._where_in_trash(c, rel)))
                    continue
                if e.md5 != m["md5"] or e.size != m["size"]:
                    p.lost.append((rel, "Drive copy differs from the manifest"))
                    continue
                p.download.append(m)
                p.needed_bytes += m["size"]
            elif st in ("SYNCED", "DIRTY", "NEW", "UNVERIFIED") and c["locked"] and m["type"] == "file" and not ctx.observe:
                # step 6: a present file is re-hashed against the manifest before it is trusted
                path = os.path.join(c["path"], rel) if is_dir else c["path"]
                with window(c["path"]) if is_dir else _Nullcm():
                    try:
                        ok = md5_file(path) == m["md5"]
                        st1 = os.lstat(path)
                        edited = (st1.st_size, st1.st_mtime_ns, st1.st_ino) != (r["size"], r["mtime_ns"], r["inode"])
                    except OSError:
                        ok, edited = False, False
                if ok and st == "UNVERIFIED":
                    ctx.journal.set_file_state(r["id"], "SYNCED", error=None)       # it reads back right now
                elif not ok and st == "UNVERIFIED":
                    e = live.get(rel)                                   # repaired from Drive, the local bytes kept aside
                    if e is not None and e.md5 == m["md5"]:
                        p.corrupt.append(rel)
                        p.download.append(m)
                        p.needed_bytes += m["size"]
                    else:
                        p.lost.append((rel, "local copy unverified and no good copy on Drive"))
                elif not ok and edited and st == "SYNCED":
                    # B22: the file changed since it was recorded: that is an edit, not corruption. It is never
                    # replaced with the older Drive copy; it becomes DIRTY and is synced once the container is local.
                    ctx.journal.set_file_state(r["id"], "DIRTY", size=st1.st_size, mtime_ns=st1.st_mtime_ns,
                                               inode=st1.st_ino, error="changed while the container was locked")
                    p.kept_dirty.append(rel)
                elif not ok:
                    if st == "SYNCED":
                        # B47: the bytes are not the verified ones; record that now, before any transfer can fail
                        ctx.journal.set_file_state(r["id"], "UNVERIFIED", error="failed its re-hash before a restore")
                        newly_unverified.append(rel)
                        e = live.get(rel)
                        if e is not None and e.md5 == m["md5"]:
                            p.corrupt.append(rel)
                            p.download.append(m)
                            p.needed_bytes += m["size"]
                        else:
                            p.lost.append((rel, "local copy corrupt and no good copy on Drive"))
                    else:
                        p.kept_dirty.append(rel)                  # your unsynced edit wins
        ctx.flag_unverified(cid, newly_unverified, "they failed their re-hash before a restore")
        ctx.settle_unverified(cid)
        return p

    def _where_in_trash(self, c, rel) -> str:
        fn = getattr(self.ctx.remote, "find_in_trash", None)
        if fn:
            try:
                hits = fn(self.ctx.store.p(f"{c['drive_path']}/{rel}"))
                if hits:
                    return "missing on Drive; found in the Drive trash (restore it there)"
            except Exception:
                pass
        return "missing on Drive (and not found in the trash)"

    # ---- steps 3-5 ---------------------------------------------------------------------------------------------------
    def run(self, cid: str, prep: Prep, *, who: str, reason: str, cancel: CancelToken | None = None,
            oplog_kind: str = "restore") -> dict:
        """Carry out a prepared restore."""
        ctx = self.ctx
        cancel = cancel or CancelToken()
        c = ctx.row(cid)
        if cid in ctx.busy and ctx.busy[cid] != "restore":
            raise Refused(f"{c['name']} is busy ({ctx.busy[cid]})", code="busy")
        ctx.busy[cid] = "restore"
        try:
            return self._run(c, prep, who, reason, cancel, oplog_kind)
        finally:
            ctx.busy.pop(cid, None)

    def _run(self, c, prep: Prep, who, reason, cancel, oplog_kind) -> dict:
        ctx = self.ctx
        cid, root = c["id"], c["path"]
        is_dir = c["kind"] == "dir"
        man = prep.manifest
        # B45: corrupt files first, so that a stop never leaves only them to do (which would read as a LOCAL container)
        work = sorted(prep.download, key=lambda m: m["path"] not in prep.corrupt)
        plan = [(m["path"], m["size"], m["md5"]) for m in work]
        if not work and not prep.symlinks and not prep.lost and not prep.corrupt:
            return {"container": c["name"], "files": 0, "bytes": 0, "state": c["state"], "noop": True}
        if not c["managed"]:                   # B10: a job queued before an unmark must not run afterwards
            raise Refused(f"{c['name']} is no longer managed", code="not_managed")
        if is_dir and not os.path.isdir(root):
            raise Refused("the container folder does not exist; cannot restore into nothing", code="root_missing")
        if c["kind"] == "file" and os.path.lexists(root) and prep.download:
            raise Refused(f"{root} already exists; a restore never overwrites an existing name", code="name_exists")
        if ctx.dry_run:
            ctx.oplog.record(who, oplog_kind, f"dry-run: would restore {len(work)} file(s), {prep.needed_bytes} bytes of "
                             f"{c['name']}: {reason}", container_id=cid, after={"dry_run": True})
            tid = ctx.journal.begin_txn("RESTORE", cid, who=who, reason=reason, rules="restore", rows=plan, dry_run=True)
            return {"container": c["name"], "dry_run": True, "txn": tid, "files": len(work), "bytes": prep.needed_bytes}
        # a restore that was interrupted earlier (network drop, crash): close its txn, we start from the DB truth
        for t in ctx.journal.unfinished("RESTORE"):
            if t["container_id"] == cid:
                ctx.journal.cancel_rows(t["id"], [r["rel"] for r in ctx.journal.pending_rows(t["id"])], "superseded")
                ctx.journal.finish(t["id"], "CANCELLED", "superseded by a new restore")
                self._clean_stage(t["id"])
        tid = ctx.journal.begin_txn("RESTORE", cid, who=who, reason=reason, rules="restore", rows=plan)
        ctx.journal.reserve(tid, prep.needed_bytes)                  # the cleaner may not take these bytes
        was_locked = bool(c["locked"])
        saved = c["saved_mode"] or man.get("root_mode") or 0o755
        with ctx.db.tx():
            for m in work:
                r = ctx.db.one("SELECT id,state FROM files WHERE container_id=? AND rel=?", (cid, m["path"]))
                if r["state"] in ("EVICTED", "USER_DELETED", "SYNCED", "UNVERIFIED", "LOST"):
                    ctx.journal.set_file_state(r["id"], "RESTORING")
            ctx.db.update("containers", "id", cid, state="RESTORING", restore_progress_at=ctx.clock.now(),
                          **({"saved_mode": saved} if was_locked else {}))
        crashpoint("restore.after_plan_marks")
        stage = os.path.join(ctx.stage_dir, str(tid))
        try:
            os.makedirs(stage, exist_ok=True)
        except OSError as e:
            # B56: the files are marked RESTORING and the container too; a stage folder that cannot be made (full,
            # read-only, no permission) must park the restore like any other failure, not leave it "restoring"
            self._park(c, tid, failed=True)
            if e.errno == errno.ENOSPC:
                ctx.notice("disk_full", "urgent", f"{c['name']}: the area is full; the restore could not start",
                           container_id=cid)
                raise DiskFull(f"no space left while restoring {c['name']}") from e
            raise
        done = 0
        done_bytes = 0
        conflicts: list = []
        kept: list = []
        self._fidelity = []                                   # (rel, what could not be given back as it was)

        def stop() -> bool:                                   # B44: cancelled, revoked, or reloaded out of live
            return cancel.cancelled or ctx.dry_run

        def stopped(rest):
            return self._cancelled(c, tid, rest, done, "" if cancel.cancelled else "no longer in live mode")

        i = 0
        try:
            for i0, chunk in self._chunks(work):
                i = i0
                if stop():
                    return stopped(work[i0:])
                # one rclone call for the whole chunk (D29); every file is still checked on its own below
                with stop_when(stop):                         # B46: also in the middle of the transfer
                    fetched, failure = self._fetch_chunk(c, chunk, os.path.join(stage, f"b{i0}")) if is_dir else ({}, None)
                missing = False
                for i, m in enumerate(chunk, start=i0):
                    if stop():                                # B46: between files, not only between batches
                        return stopped(work[i:])
                    tmp = fetched.get(m["path"])
                    if tmp is not None:
                        crashpoint("restore.after_download")
                    if tmp is None or not self._accept(tmp, m):
                        if failure is not None:                       # no new transfers after the batch failed
                            missing = True
                            continue
                        tmp = os.path.join(stage, f"{i}.part")
                        with stop_when(stop):
                            self._fetch(c, m, tmp)
                    crashpoint("restore.after_verify")
                    base, frel = (root, m["path"]) if is_dir else (os.path.dirname(root), os.path.basename(root))
                    with window(root) if is_dir else _Nullcm():
                        # invariant 4: final name only after the hash matched. Never over an existing entry (B9) unless
                        # it is a present file that failed its re-hash in a locked container; never through a symlink (B8).
                        # B49: in a container that was locked nobody could have written a file at this name, so a
                        # different file there is not an edit: it is replaced, its bytes kept aside (D40). In an open
                        # container the entry at the name stays and wins (B12).
                        keep = kept_path(ctx, tid, m["path"]) if (m["path"] in prep.corrupt or was_locked) else None
                        outcome, st = place(tmp, base, frel, want_md5=m["md5"], replace=False, keep=keep)
                        if keep and outcome == "placed" and _kept_any(keep):
                            kept.append((m["path"], keep))
                    crashpoint("restore.after_rename")
                    row = ctx.db.one("SELECT id FROM files WHERE container_id=? AND rel=?", (cid, m["path"]))
                    now = ctx.clock.now()
                    with ctx.db.tx():
                        if outcome in ("placed", "same"):
                            ctx.journal.set_file_state(row["id"], "SYNCED", size=st.st_size, mtime_ns=st.st_mtime_ns,
                                                       inode=st.st_ino, local_md5=m["md5"], drive_md5=m["md5"], verified_at=now,
                                                       error=None, deleted_at=None)
                            ctx.journal.mark_done(tid, [m["path"]])
                        elif outcome == "conflict":                    # the entry at the name is kept: the user's version wins
                            cols = dict(size=st.st_size, mtime_ns=st.st_mtime_ns, inode=st.st_ino) if stat.S_ISREG(st.st_mode) else {}
                            ctx.journal.set_file_state(row["id"], "DIRTY", error="restore: kept the entry already at this name",
                                                       deleted_at=None, **cols)
                            ctx.journal.cancel_rows(tid, [m["path"]], "conflict: an entry already exists at the name")
                            conflicts.append((m["path"], "an entry already exists at this name; it was kept"))
                        else:                                          # unsafe: the path leaves the container now
                            ctx.journal.set_file_state(row["id"], "USER_DELETED", deleted_at=now,
                                                       error="restore skipped: the path goes through a symlink")
                            ctx.journal.cancel_rows(tid, [m["path"]], "unsafe path (symlinked folder)")
                            conflicts.append((m["path"], "its folder is a symlink now; nothing was written"))
                        ctx.db.update("containers", "id", cid, restore_progress_at=now)
                    crashpoint("restore.after_done_mark")
                    if outcome in ("placed", "same"):
                        done += 1
                        done_bytes += m["size"]
                    ctx.events.emit("progress", op="restore", container=cid, done=done, total=len(work),
                                    bytes_done=done_bytes, bytes_total=prep.needed_bytes)
                if missing:                   # the files that did arrive whole are in place; now report the failure
                    raise failure
        except Stopped:
            return stopped(work[i:])                           # whatever was half-way in the stage folder is discarded
        except (Offline, RemoteError):
            # network dropped (or Drive failed): finished files stay, the container stays locked; caller parks the job
            self._park(c, tid)
            raise
        except OSError as e:
            self._park(c, tid, failed=True)
            if e.errno == errno.ENOSPC:
                ctx.notice("disk_full", "urgent", f"{c['name']}: the area is full during the restore", container_id=cid)
                raise DiskFull(f"no space left while restoring {c['name']}") from e
            raise
        except BaseException:
            raise
        # ---- step 5: folders, modes, symlinks, then unlock last ----------------------------------------------------
        crashpoint("restore.before_finish")
        with window(root) if is_dir else _Nullcm():
            if is_dir:
                self._rebuild_tree(c, man, prep)
        for m in prep.symlinks:
            r = ctx.db.one("SELECT id,state FROM files WHERE container_id=? AND rel=?", (cid, m["path"]))
            if r and r["state"] in ("EVICTED", "USER_DELETED"):
                ctx.journal.set_file_state(r["id"], "RESTORING")
                ctx.journal.set_file_state(r["id"], "SYNCED", verified_at=ctx.clock.now())
        for rel, note in prep.lost:
            r = ctx.db.one("SELECT id,state FROM files WHERE container_id=? AND rel=?", (cid, rel))
            if r and r["state"] == "EVICTED":
                ctx.journal.set_file_state(r["id"], "LOST", error=note)
        remaining = ctx.db.scalar("SELECT COUNT(*) FROM files WHERE container_id=? AND state IN "
                                  "('EVICTED','RESTORING','LOST','UNVERIFIED')", (cid,), 0)
        ctx.db.update("containers", "id", cid, state="PARTIAL")        # not RESTORING any more; recomputed below
        now = ctx.clock.now()
        if remaining == 0 and not prep.lost:
            if is_dir and was_locked:
                unlock_dir(root, saved)
                ctx.db.update("containers", "id", cid, locked=0)
            ctx.db.update("containers", "id", cid, last_restore_end=now, restore_progress_at=None,
                          last_error=None, **({"attention": None} if ctx.row(cid)["attention"] in
                                              ("mass_delete", "root_missing", "lost_files", "unverified_files") else {}))
            ctx.clear_notice("unverified_files", cid)
            ctx.journal.recompute_container_state(cid)
            status = "DONE"
        elif not prep.lost and remaining == ctx.db.scalar(
                "SELECT COUNT(*) FROM files WHERE container_id=? AND state='UNVERIFIED'", (cid,), 0):
            # only unverified files are left (their repair failed): they stay flagged, the container stays locked
            ctx.journal.recompute_container_state(cid)
            left = [r["rel"] for r in ctx.db.q("SELECT rel FROM files WHERE container_id=? AND state='UNVERIFIED'", (cid,))]
            ctx.flag_unverified(cid, left, "they could not be repaired")
            status = "DONE"
        else:
            ctx.journal.recompute_container_state(cid)
            ctx.db.update("containers", "id", cid, attention="lost_files")
            ctx.notice("lost_files", "urgent", f"{c['name']}: {len(prep.lost)} file(s) are missing on Drive (data loss): "
                       f"{prep.lost[0][0]} - {prep.lost[0][1]}. Container stays locked.", container_id=cid,
                       data={"lost": prep.lost})
            status = "DONE"
        if kept:
            ctx.notice("restore_kept", "info", f"{c['name']}: {len(kept)} local file(s) did not match their verified copy "
                       f"and were replaced from Drive; the old bytes are kept in {os.path.dirname(kept[0][1])}",
                       container_id=cid, data={"kept": kept[:50]})
        if self._fidelity:
            ctx.notice("restore_fidelity", "urgent", f"{c['name']}: {len(self._fidelity)} entr(y/ies) came back with the right "
                       f"bytes but not exactly as recorded: {self._fidelity[0][0]} - {self._fidelity[0][1]}",
                       container_id=cid, data={"entries": self._fidelity[:50]})
        if conflicts:
            ctx.notice("restore_conflict", "urgent", f"{c['name']}: {len(conflicts)} file(s) were not restored: "
                       f"{conflicts[0][0]} - {conflicts[0][1]}", container_id=cid, data={"conflicts": conflicts[:50]})
        ctx.journal.finish(tid, status, f"{done} file(s), {done_bytes} bytes restored")
        self._clean_stage(tid)
        ctx.oplog.record(who, oplog_kind, f"{c['name']}: {done} file(s), {done_bytes} bytes restored ({reason})",
                         container_id=cid, txn_id=tid, undo={"op": "offload", "container": cid},
                         before={"state": c["state"]}, after={"state": ctx.row(cid)["state"]})
        ctx.events.emit("job", op="restore", container=cid, state="done", txn=tid)
        ctx.state_changed(cid)
        return {"container": c["name"], "txn": tid, "files": done, "bytes": done_bytes,
                "state": ctx.effective_state(ctx.row(cid)), "lost": prep.lost, "conflicts": conflicts, "kept": kept}

    # ---- pieces ---------------------------------------------------------------------------------------------------------
    def _chunks(self, work):
        """(start index, files) groups for one transfer call each; a crash or a dead network costs at most one group."""
        cfg = self.ctx.cfg.sync
        start, size = 0, 0
        for i, m in enumerate(work):
            size += m["size"]
            if i + 1 - start >= cfg.batch_files or size >= gb(cfg.batch_gb):
                yield start, work[start:i + 1]
                start, size = i + 1, 0
        if start < len(work):
            yield start, work[start:]

    def _fetch_chunk(self, c, chunk, into: str):
        """Download a group into the staging folder. Returns ({rel: staged path}, the error that ended it or None).
        Nothing here is trusted: each staged file is checked against the manifest before it gets its name."""
        rels = []
        for m in chunk:
            try:                                  # a manifest path must never lead outside the staging folder
                split_rel(m["path"])
            except UnsafePath:
                continue
            if "\n" not in m["path"] and "\r" not in m["path"]:
                rels.append(m["path"])
        os.makedirs(into, exist_ok=True)
        failure = None
        try:
            self.ctx.store.download_batch(c["drive_path"], into, rels, nbytes=sum(m["size"] for m in chunk))
        except (Offline, RemoteError, OSError) as e:
            failure = e
        return {r: os.path.join(into, r) for r in rels if os.path.isfile(os.path.join(into, r))}, failure

    def _accept(self, tmp: str, m) -> bool:
        """True when the staged file is exactly the manifest's (size + MD5). It then gets back what Drive does not
        keep (Stage 2): its holes (a sparse file), its extended attributes, its mode and, last, its mtime; and it is
        fsynced. The MD5 is checked after the holes are punched, so the bytes that get the name are the checked ones."""
        try:
            ok = not os.path.islink(tmp) and os.path.getsize(tmp) == m["size"]
            if ok and m.get("sparse"):
                if not punch_zero_holes(tmp):
                    self._fidelity.append((m["path"], "sparse: restored whole (the filesystem cannot punch holes)"))
            ok = ok and md5_file(tmp) == m["md5"]
        except OSError:
            ok = False
        if not ok:
            self._rm(tmp)
            return False
        failed = apply_xattrs(tmp, m.get("xattrs"))     # before the mode: a read-only file takes no attribute
        if failed:
            self._fidelity.append((m["path"], f"extended attributes not set: {', '.join(failed[:3])}"))
        fd = os.open(tmp, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.chmod(tmp, m.get("mode") or 0o644)
        except OSError:
            pass
        if m.get("mtime_ns") is not None:
            try:
                os.utime(tmp, ns=(m["mtime_ns"], m["mtime_ns"]))
            except OSError:
                self._fidelity.append((m["path"], "modification time not set"))
        return True

    def _fetch(self, c, m, tmp) -> None:
        """Download one file to `tmp` and verify size + MD5 against the manifest (one retry on a bad transfer)."""
        ctx = self.ctx
        src = f"{c['drive_path']}/{m['path']}"
        last = None
        for _attempt in range(2):
            try:
                ctx.store.download(src, tmp)
            except (OSError, Offline, RemoteError):
                self._rm(tmp)
                raise
            crashpoint("restore.after_download")
            if self._accept(tmp, m):
                return
            last = VerifyMismatch(f"downloaded {m['path']} does not match the manifest MD5", data={"rel": m["path"]})
        raise last

    @staticmethod
    def _rm(p: str) -> None:
        try:
            os.unlink(p)
        except OSError:
            pass

    def _clean_stage(self, tid: int) -> None:
        shutil.rmtree(os.path.join(self.ctx.stage_dir, str(tid)), ignore_errors=True)

    def _park(self, c, tid, failed: bool = False) -> None:
        """Interrupted restore: unfinished files back to EVICTED (finished ones stay), container stays locked."""
        ctx = self.ctx
        with ctx.db.tx():
            unplaced(ctx, c)
            ctx.journal.cancel_rows(tid, [p["rel"] for p in ctx.journal.pending_rows(tid)], "interrupted")
            ctx.journal.finish(tid, "FAILED" if failed else "CANCELLED", "interrupted; finished files stay, container stays locked")
            ctx.db.update("containers", "id", c["id"], state="PARTIAL")
            ctx.journal.recompute_container_state(c["id"])
        ctx.settle_unverified(c["id"])
        self._clean_stage(tid)
        ctx.state_changed(c["id"])

    def _cancelled(self, c, tid, rest, done, why: str = "") -> dict:
        ctx = self.ctx
        self._park(c, tid)
        because = f" ({why})" if why else ""
        ctx.oplog.record("auto", "restore", f"{c['name']}: restore cancelled after {done} file(s){because}; the container "
                         "stays PARTIAL and locked", container_id=c["id"], txn_id=tid)
        return {"container": c["name"], "cancelled": True, "files": done, "txn": tid, "state": ctx.row(c["id"])["state"]}

    def _rebuild_tree(self, c, man, prep) -> None:
        """Folders, symlinks and folder modes from the manifest. Nothing is created, chmod'ed or linked through a
        symlinked component (B8): such entries are skipped."""
        root = c["path"]
        for d in sorted(man.get("dirs", []), key=lambda d: d["path"].count("/")):
            try:
                os.close(open_dir(root, split_rel(d["path"]), create=True))
            except OSError:
                continue
        for m in prep.symlinks:
            try:
                parts = split_rel(m["path"])
                pfd = open_dir(root, parts[:-1], create=True)
            except OSError:
                continue
            try:
                os.symlink(m.get("target") or "", parts[-1], dir_fd=pfd)
                fsync_at(pfd)                              # B54: durable before the restore is recorded as done
            except FileExistsError:
                pass                                       # an existing entry is never replaced
            except OSError:
                self._fidelity.append((m["path"], "symlink not created"))
            try:
                st = lstat_at(pfd, parts[-1])
                if stat.S_ISLNK(st.st_mode) and os.readlink(parts[-1], dir_fd=pfd) == (m.get("target") or "") \
                        and m.get("mtime_ns") is not None:
                    os.utime(parts[-1], ns=(m["mtime_ns"], m["mtime_ns"]), dir_fd=pfd, follow_symlinks=False)
                elif not (stat.S_ISLNK(st.st_mode) and os.readlink(parts[-1], dir_fd=pfd) == (m.get("target") or "")):
                    self._fidelity.append((m["path"], "another entry holds this name; the symlink was not made"))
            except OSError:
                pass
            finally:
                os.close(pfd)
        # deepest first: attributes, then the mode (a read-only folder takes no attribute), then the time, which
        # every change inside it (files placed, symlinks made, sub-folders) moved
        for d in sorted(man.get("dirs", []), key=lambda d: -d["path"].count("/")):
            try:
                parts = split_rel(d["path"])
                pfd = open_dir(root, parts[:-1])
            except OSError:
                continue
            try:
                if stat.S_ISDIR(lstat_at(pfd, parts[-1]).st_mode):
                    if "xattrs" in d or d.get("mtime_ns") is not None:
                        dfd = os.open(parts[-1], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=pfd)
                        try:
                            failed = apply_xattrs(dfd, d.get("xattrs"))
                            if failed:
                                self._fidelity.append((d["path"] + "/", f"extended attributes not set: {', '.join(failed[:3])}"))
                        finally:
                            os.close(dfd)
                    os.chmod(parts[-1], d.get("mode") or 0o755, dir_fd=pfd)
                    if d.get("mtime_ns") is not None:
                        os.utime(parts[-1], ns=(d["mtime_ns"], d["mtime_ns"]), dir_fd=pfd, follow_symlinks=False)
            except OSError:
                self._fidelity.append((d["path"] + "/", "folder mode or time not set"))
            finally:
                os.close(pfd)
        if man.get("root_mtime_ns") is not None:             # the container folder itself, last of all
            try:
                os.utime(root, ns=(man["root_mtime_ns"], man["root_mtime_ns"]), follow_symlinks=False)
            except OSError:
                self._fidelity.append(("./", "folder time not set"))
        # B54: modes and times of the folders are durable before the database says the restore is done
        for d in man.get("dirs", []):
            try:
                dfd = open_dir(root, split_rel(d["path"]))
            except OSError:
                continue
            try:
                fsync_at(dfd)
            except OSError:
                pass
            finally:
                os.close(dfd)
        try:
            fsync_dir(root)
        except OSError:
            pass
