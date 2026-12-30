"""The offload transaction (DESIGN.md "Offload transaction, in order").

 1. choose container + files (policy or the user)           -> caller
 2. write txn + every plan row in ONE commit (+ plan file)   -> journal.begin_txn           [invariant 1, 8]
 3. take the suspend/shutdown delay inhibitor
 4. lock the container root (0000), no open handle allowed   -> else cancel + unlock
 5. per file re-verify: stat equal to the record, local MD5 recomputed, LIVE Drive size + MD5 equal,
    stat read again after hashing; any difference -> DIRTY and out of the plan          [invariant 2]
 6. delete in batches; after each batch commit DONE + EVICTED                           [invariant 3]
    Step 5 runs TWICE (D30): first over every file of the transaction, with nothing deleted, so no file goes before
    all of them have been verified against live Drive in this transaction; then again for each file just before its
    unlink.
 7. remove empty folders, keep the locked root, set PARTIAL/OFFLOADED, log, notify

A crash at any point is repaired by recovery.py (the crash-recovery table).
"""
from __future__ import annotations

import errno
import os
import shutil
import stat

from .errors import AreaUnmounted, HotswapError, Offline, Refused
from .events import CancelToken
from .faults import crashpoint
from .journal import MISSING_ON_DRIVE
from .lock import describe, is_locked, lock_dir, unlock_dir, window
from .safepath import UnsafePath, lstat_at, md5_at, open_dir, rmdir_at, split_rel

# our own marker files: never evicted, never counted for the container state (D24)
MARKERS = (".hotswap-id", ".hotswap-keep")
DRIVE_DIFFERS = "Drive copy differs from the verified one"


# walk problems that mean "there is something here the database does not describe and no sync can upload" (B33):
# locking the container would hide it, and the container would show as offloaded
UNSYNCABLE = ("bad_name", "unreadable", "depth", "mountpoint",
              # Stage 2: what a restore could not give back as it was: a hard link (made after registration), a
              # FIFO/socket/device, an extended attribute outside user.* and POSIX ACLs
              "hardlink", "special", "xattr")


def _unsyncable(problems: dict) -> list[str]:
    return [f"{k}: {d}" for k in UNSYNCABLE for d in (problems or {}).get(k, [])]


def remove_empty_dirs(root: str, dirs: list) -> None:
    """Remove the listed folders that are empty, deepest first, without following symlinks."""
    for rel in sorted((d for d in dirs), key=lambda d: -d.count("/")):
        rmdir_at(root, rel)                      # never through a symlinked component (B8)


class OffloadEngine:
    """Offload a container: upload what is missing, prove Drive holds it, and only then delete locally."""
    batch_files = 50

    def __init__(self, ctx, sync):
        self.ctx = ctx
        self.sync = sync

    # ---- entry point ---------------------------------------------------------------------------------------
    def offload(self, cid: str, files=None, *, who: str, reason: str, rules: str,
                cancel: CancelToken | None = None, oplog_kind: str = "offload") -> dict:
        """Offload one container, or only the named files of it."""
        ctx = self.ctx
        cancel = cancel or CancelToken()
        c = ctx.row(cid)
        if not ctx.area.check().ok:
            raise AreaUnmounted("the area is not mounted/identified: refusing to touch anything")
        if c["attention"]:
            raise Refused(f"{c['name']} needs attention ({c['attention']})", code="attention")
        if not c["managed"]:                   # B10: a job queued before an unmark must not run afterwards
            raise Refused(f"{c['name']} is no longer managed", code="not_managed")
        if c["pinned"]:                        # B10: pinned after the job was queued: the pin wins
            raise Refused(f"{c['name']} is pinned (keep local)", code="pinned")
        if c["state"] in ("RESTORING", "OFFLOADED"):
            raise Refused(f"{c['name']} is {c['state']}", code="bad_state")
        if cid in ctx.busy:
            raise Refused(f"{c['name']} is busy ({ctx.busy[cid]})", code="busy")
        self._refuse_in_use(c, "before anything is touched")
        other = ctx.other_daemon()
        if other:                              # Q2: never next to a daemon with another database
            raise Refused(f"another hotswap daemon is using this area ({other}): nothing is offloaded",
                          code="other_daemon")
        if not ctx.store.reachable():
            raise Offline("Drive is unreachable: no copy can be proven, nothing is offloaded")
        ctx.busy[cid] = "offload"
        self._unverified: list[str] = []
        try:
            return self._run(c, files, who, reason, rules, cancel, oplog_kind)
        finally:
            ctx.busy.pop(cid, None)
            if self._unverified:                         # B48: flagged whatever way the transaction ended
                ctx.flag_unverified(cid, self._unverified, "found while verifying before an offload")

    def _dev(self, c):
        try:
            return os.stat(c["path"] if c["kind"] == "dir" else os.path.dirname(c["path"])).st_dev
        except OSError:
            return None

    def _area_changed(self, c, dev0) -> str | None:
        """B60: the area checked again before every batch (mount point, UUID, label, identity file), and the
        container still on the device it was on when it was locked."""
        st = self.ctx.area.check()
        if not st.ok:
            return st.detail
        dev = self._dev(c)
        if dev0 is not None and dev != dev0:
            return "the container is on another device than when the offload started"
        return None

    def _stop_area_changed(self, c, tid, rows, done_rels, why, who, oplog_kind) -> dict:
        """The area is not the one the offload started on. No file of `rows` was touched (the check runs before the
        batch), so they go back to SYNCED without looking at the filesystem, and nothing is chmod'ed or removed there:
        the lock is put right by the reconciler once the real area is back."""
        ctx = self.ctx
        self._cancel_rows_back(tid, rows, f"area changed: {why}")
        st = ctx.journal.recompute_container_state(c["id"])
        ctx.journal.finish(tid, "DONE" if done_rels else "CANCELLED", f"stopped: the area changed ({why}); {len(done_rels)} file(s) had been "
                           "removed before")
        ctx.notice("area_changed", "urgent", f"{c['name']}: the offload stopped because the area is no longer the "
                   f"same ({why}); nothing more was deleted", container_id=c["id"])
        ctx.oplog.record(who, oplog_kind, f"{c['name']}: offload stopped, the area changed ({why}); "
                         f"{len(done_rels)} file(s) removed before", container_id=c["id"], txn_id=tid)
        ctx.state_changed(c["id"])
        return {"container": c["name"], "refused": "area_changed", "txn": tid, "files": len(done_rels),
                "state": st, "message": why}

    def _refuse_in_use(self, c, when: str) -> None:
        """Integrity campaign, Stage 4 (D45): a hard /proc check (working folder, executable, open files, mappings)
        before the launcher is removed and before the lock, for every kind of offload (manual with --force, the
        cleaner, make-room) and for file-mode containers too. There is no setting that turns it off."""
        hs = self.ctx.handles_fn(c["path"])
        if hs:
            raise Refused(f"{c['name']} is in use by {describe(hs)}: nothing is offloaded while a program uses it "
                          f"(checked {when}; --force does not change this)", code="in_use",
                          data={"handles": [h.__dict__ for h in hs[:5]]})

    # ---- the transaction ---------------------------------------------------------------------------------------
    def _plan_rows(self, c, files):
        ctx = self.ctx
        rows = ctx.file_rows(c["id"], ("SYNCED",))
        if c["kind"] == "dir":
            rows = [r for r in rows if r["rel"] not in MARKERS]          # D24: the markers stay
        if files is not None:
            want = {f if isinstance(f, str) else f[0] for f in files}      # names, or (name, size) pairs
            rows = [r for r in rows if r["rel"] in want]
        return rows

    def _run(self, c, files, who, reason, rules, cancel, oplog_kind) -> dict:
        ctx = self.ctx
        cid, root = c["id"], c["path"]
        is_dir = c["kind"] == "dir"
        if is_dir and c["state"] == "LOCAL" and not c["locked"]:
            # B19: a locked container is never scanned or synced, so everything in it must be known and synced
            # BEFORE it is locked: pick up what changed since the last scan, then refuse while anything is unsynced
            from .scan import scan_container
            problems = {}
            try:
                problems = scan_container(ctx.db, ctx.journal, ctx.cfg, ctx.clock, c).problems or {}
            except OSError:
                pass
            c = ctx.row(cid)
            if c["attention"]:
                raise Refused(f"{c['name']} needs attention ({c['attention']})", code="attention")
            hidden = _unsyncable(problems)
            if hidden:                                   # B33: the lock would hide entries that can never be synced
                raise Refused(f"{c['name']} holds entries that cannot be put on Drive ({hidden[0]}); nothing is "
                              "offloaded while they are there", code="unsyncable", data={"entries": hidden[:10]})
            if not ctx.dry_run:
                n = ctx.db.scalar("SELECT COUNT(*) FROM files WHERE container_id=? AND state IN ('NEW','DIRTY')", (cid,), 0)
                if n:
                    raise Refused(f"{c['name']} has {n} file(s) that are not on Drive yet; they are synced before any "
                                  "offload", code="unsynced", data={"files": n})
        was_open = c["state"] == "LOCAL" and not c["locked"]
        rows = self._plan_rows(c, files)
        if not rows:
            return {"container": c["name"], "files": 0, "bytes": 0, "skipped": "nothing_evictable"}
        # the manifest on Drive must already describe every file we are about to remove (restore depends on it)
        man = self.sync.live_manifest(c)
        mfiles = {m["path"]: m for m in (man or {}).get("files", [])}
        bad = [r["rel"] for r in rows if r["rel"] not in mfiles or (r["type"] == "file" and mfiles[r["rel"]].get("md5") != r["drive_md5"])]
        stale = man is None or bool(bad)
        if stale and not ctx.dry_run:
            ctx.db.update("containers", "id", cid, generation=c["generation"] + 1)
            raise Refused("the manifest on Drive does not describe these files yet; syncing first",
                          code="manifest_stale", data={"files": bad[:10]})
        if stale:                                        # dry-run/observe: the manifest rewrite is only planned (D8)
            reason = f"{reason} [the Drive manifest would be rewritten first]"
        plan = [(r["rel"], r["size"], r["drive_md5"]) for r in rows]
        tid = ctx.journal.begin_txn("EVICT", cid, who=who, reason=reason, rules=rules, rows=plan, dry_run=ctx.dry_run)
        total = sum(p[1] for p in plan)
        if ctx.dry_run:
            ctx.oplog.record(who, oplog_kind, f"dry-run: would offload {len(plan)} file(s), {total} bytes of {c['name']}: {reason}",
                             container_id=cid, txn_id=tid, after={"dry_run": True})
            ctx.events.emit("job", op="offload", container=cid, state="dry_run", txn=tid)
            return {"container": c["name"], "dry_run": True, "txn": tid, "files": len(plan), "bytes": total, "reason": reason}
        self._refuse_in_use(c, "before the launcher and the lock")    # D45: again, after the sync and the planning
        ctx.hooks.offboard(cid, "offload")             # phase 5b: the launcher goes first, then the lock, then the files
        ctx.inhibitor.take(f"offload {c['name']}")
        done_rels: list[str] = []
        cancelled: list[tuple] = []
        try:
            saved = None
            if is_dir:
                if c["locked"] and c["saved_mode"]:
                    saved = c["saved_mode"]
                else:
                    # B53: the mode to give back is recorded BEFORE the chmod 000 (write-ahead): a crash between the
                    # two used to leave a locked folder with no saved mode, and recovery opened it as 0755
                    saved = stat.S_IMODE(os.lstat(root).st_mode) or c["saved_mode"] or 0
                    if saved:
                        ctx.db.update("containers", "id", cid, saved_mode=saved)
                    lock_dir(root, saved)
                ctx.db.update("containers", "id", cid, locked=1, saved_mode=saved)
            crashpoint("evict.after_lock")
            dev0 = self._dev(c)
            hits = list(ctx.handles_fn(root))
            if hits:
                self._cancel_all(tid, rows, f"in use by {describe(hits)} after locking")
                self._finish_lock_state(c, saved, tid, "cancelled: container in use")
                ctx.oplog.record(who, oplog_kind, f"{c['name']}: offload cancelled, in use by {describe(hits)}; "
                                 "nothing was deleted", container_id=cid, txn_id=tid)
                return {"container": c["name"], "refused": "in_use", "txn": tid, "message": describe(hits),
                        "handles": [h.__dict__ for h in hits[:5]]}
            unknown = self._unknown_entries(c) if is_dir else []
            if unknown:                          # B19: files the database does not know would be hidden inside the lock
                self._cancel_all(tid, rows, "files appeared or changed that are not synced yet")
                ctx.db.update("containers", "id", cid, generation=c["generation"] + 1)
                self._finish_lock_state(c, saved, tid, "cancelled: new or changed files; they are synced first")
                return {"container": c["name"], "refused": "new_files", "txn": tid, "files": unknown[:10]}
            with ctx.db.tx():
                for r in rows:
                    ctx.journal.set_file_state(r["id"], "EVICTING")
            crashpoint("evict.after_evicting_marks")
            self._not_on_drive = []
            pending = self._verify_all(c, tid, rows, cancel, cancelled, locked=is_dir and not was_open)
            crashpoint("evict.after_verify_all")
            if is_dir and not was_open and self._not_on_drive:
                return self._cancel_locked(c, tid, saved, pending, cancelled, who, oplog_kind)
            first = self._upload_first(c, rows) if (is_dir and was_open) else []
            if first and pending:
                # B80: a row the verify made DIRTY (missing on Drive, or changed) would sit inside the lock, where
                # nothing is ever synced: the record would say "not on Drive" until a restore. Nothing is deleted yet,
                # so the whole offload is cancelled: the container opens again and the next sync uploads them.
                why = f"{len(first)} file(s) must be uploaded first ({first[0]})"
                self._cancel_rows_back(tid, pending, why)
                cancelled += [(r["rel"], why) for r in pending]
                ctx.db.update("containers", "id", cid, generation=ctx.row(cid)["generation"] + 1)
                self._finish_lock_state(c, saved, tid, f"cancelled: {why}; nothing was deleted")
                ctx.oplog.record(who, oplog_kind, f"{c['name']}: offload cancelled, {why}; nothing was deleted",
                                 container_id=cid, txn_id=tid)
                return {"container": c["name"], "refused": "upload_first", "txn": tid, "files": first[:10],
                        "cancelled": cancelled}
            other = None
            while pending:
                if cancel.cancelled or ctx.dry_run:              # revoked or reloaded out of live: delete nothing more
                    break
                batch, pending = pending[:self.batch_files], pending[self.batch_files:]
                gone = self._area_changed(c, dev0)
                if gone:                                         # B60: never one delete on another filesystem
                    return self._stop_area_changed(c, tid, batch + pending, done_rels, gone, who, oplog_kind)
                hits = list(ctx.handles_fn(root))            # D45: before the first delete and every batch after it
                if hits:
                    why = f"in use by {describe(hits)}"
                    self._cancel_rows_back(tid, batch + pending, why)
                    cancelled += [(r["rel"], why) for r in batch + pending]
                    pending = []
                    break
                other = ctx.other_daemon()                   # Q2: before the first delete and every batch after it
                if other:
                    why = f"another daemon is using the area: {other}"
                    self._cancel_rows_back(tid, batch + pending, why)
                    cancelled += [(r["rel"], why) for r in batch + pending]
                    pending = []
                    break
                live = self._live_listing(c)
                outcomes = []
                for r in batch:
                    if is_dir and not was_open and self._not_on_drive:     # D72: nothing more is deleted after it
                        o = ("to_synced", f"cancelled: {self._not_on_drive[0][0]} is not on Drive any more")
                    else:
                        o = ("to_synced", "no longer in live mode") if ctx.dry_run else self._one_guarded(c, r, live)
                        if is_dir and not was_open:
                            o = self._in_the_lock(r, o)
                    outcomes.append((r, o))
                with ctx.db.tx():
                    ok = [r["rel"] for r, o in outcomes if o[0] == "done"]
                    for r, o in outcomes:
                        if o[0] == "done":
                            ctx.journal.set_file_state(r["id"], "EVICTED", error=None)
                        else:
                            self._cancel_row(tid, r, o)
                            cancelled.append((r["rel"], o[1]))
                    ctx.journal.mark_done(tid, ok)                       # invariant 3: after the files are gone
                done_rels += ok
                crashpoint("evict.after_batch_done")
                ctx.events.emit("progress", op="offload", container=cid, done=len(done_rels), total=len(rows))
                if is_dir and not was_open and self._not_on_drive:
                    self._tell_not_on_drive(c, done_rels)
                    break
            if pending:                                                  # cancelled at a batch boundary
                self._cancel_rows_back(tid, pending, "cancelled")
                cancelled += [(r["rel"], "cancelled") for r in pending]
            res = self._finish(c, tid, saved, rows, done_rels, cancelled, who, reason, oplog_kind)
            if other:
                res["refused"] = "other_daemon"
            return res
        except HotswapError:
            self._abort(c, tid, rows)
            raise
        except Exception:
            self._abort(c, tid, rows)
            raise
        finally:
            ctx.inhibitor.release()

    # ---- a container that was locked before this offload (D72) --------------------------------------------------------
    def _in_the_lock(self, r, o: tuple) -> tuple:
        """An outcome inside a container that was locked already. Never DIRTY there: it is never synced, so the record
        would say "not on Drive" until a restore. The row stays SYNCED, with the reason on it (a file missing on Drive
        becomes DIRTY at the first scan of the open container), and the file ends the offload."""
        if o[0] == "to_dirty" or (o[0] == "to_synced" and o[1] == DRIVE_DIFFERS):
            self._not_on_drive.append((r["rel"], o[1]))
            return ("to_synced", o[1])
        return o

    def _cancel_locked(self, c, tid, saved, pending, cancelled, who, oplog_kind) -> dict:
        """B80 for a PARTIAL container: the verify found a file that cannot be vouched for on Drive. Nothing has been
        deleted yet: the whole offload is cancelled and the container stays PARTIAL and locked, exactly as it was."""
        ctx = self.ctx
        rels = [rel for rel, _why in self._not_on_drive]
        code = "drive_changed" if all(why == DRIVE_DIFFERS for _rel, why in self._not_on_drive) else "upload_first"
        why = f"{len(rels)} file(s) are not safely on Drive ({rels[0]}: {self._not_on_drive[0][1]})"
        self._cancel_rows_back(tid, pending, why)
        cancelled += [(r["rel"], why) for r in pending]
        crashpoint("evict.after_cancel")
        self._tell_not_on_drive(c, [])
        self._finish_lock_state(c, saved, tid, f"cancelled: {why}; nothing was deleted")
        ctx.oplog.record(who, oplog_kind, f"{c['name']}: offload cancelled, {why}; nothing was deleted",
                         container_id=c["id"], txn_id=tid)
        return {"container": c["name"], "refused": code, "txn": tid, "files": rels[:10], "cancelled": cancelled}

    def _tell_not_on_drive(self, c, done_rels: list) -> None:
        rels = [rel for rel, why in self._not_on_drive if why != DRIVE_DIFFERS]      # that one has its own notice
        if rels:
            self.ctx.notice("drive_missing", "urgent", f"{c['name']}: {rels[0]}{f' and {len(rels) - 1} more' if rels[1:] else ''} "
                            f"cannot be offloaded ({dict(self._not_on_drive)[rels[0]]}). " +
                            (f"The offload stopped after {len(done_rels)} file(s). " if done_rels else "Nothing was deleted. ") +
                            "Restore the container, and what Drive lacks is uploaded again.",
                            container_id=c["id"], data={"files": rels[:50]})

    def _verify_all(self, c, tid, rows, cancel, cancelled: list, *, locked: bool = False) -> list:
        """Verify EVERY planned file (stat, local MD5, live Drive size + MD5) before the first delete. Files that
        fail leave the transaction here; returns the ones that passed. Deletes nothing."""
        ctx = self.ctx
        live = self._live_listing(c)
        passed, failed = [], []
        for r in rows:
            if cancel.cancelled:
                break
            o = self._one_guarded(c, r, live, delete=False)
            if locked:
                o = self._in_the_lock(r, o)
            if o[0] == "done":
                passed.append(r)
            else:
                failed.append((r, o))
        with ctx.db.tx():
            for r, o in failed:
                self._cancel_row(tid, r, o)
                cancelled.append((r["rel"], o[1]))
        rest = rows[len(passed) + len(failed):]
        if rest:                                                     # cancelled mid-verification: nothing is deleted
            self._cancel_rows_back(tid, passed + rest, "cancelled")
            cancelled += [(r["rel"], "cancelled") for r in passed + rest]
            return []
        return passed

    def _live_listing(self, c) -> dict:
        es = self.ctx.store.lsjson(c["drive_path"], recursive=True)
        seen: dict = {}
        for e in es:
            if e.is_dir:
                continue
            if e.path in seen:
                self.ctx.db.update("containers", "id", c["id"], attention="duplicate_names")
                self.ctx.notice("duplicate_names", "urgent", f"{c['name']}: duplicate names on Drive", container_id=c["id"])
                raise Refused("duplicate names on Drive", code="duplicate_names")
            seen[e.path] = e
        return seen

    def _one_guarded(self, c, f, live, *, delete: bool = True) -> tuple:
        """`_one`, but an OSError (a read error, the file vanishing between its lstat and its open...) becomes this
        file's outcome instead of aborting the batch (B32): the files already unlinked in this batch are then still
        committed as EVICTED with the others, never put back to SYNCED while they are gone."""
        try:
            return self._one(c, f, live, delete=delete)
        except OSError as e:
            return self._after_error(c, f, live, e)

    def _after_error(self, c, f, live, err: OSError) -> tuple:
        """Where does a file stand after `_one` failed on it? Present (or unknown): it stays, nothing was deleted.
        Absent: done only when the live Drive copy is the verified one, exactly like a file that vanished by itself."""
        present = self._present(c, f["rel"])
        note = f"{err.strerror or err}; nothing deleted"
        if present is not False:
            if err.errno == errno.EIO:                   # B48: a bad block: these bytes cannot be vouched for
                return ("to_unverified", f"read error ({err.strerror or err}); nothing deleted")
            return ("to_synced", note)
        e = live.get(f["rel"])
        if f["type"] == "symlink" or (e is not None and e.md5 == f["drive_md5"] and e.size == f["size"]):
            return ("done",)
        return ("to_synced", "vanished, and Drive cannot vouch for it")

    def _present(self, c, rel: str):
        """True / False, or None when it cannot be told (then the caller must assume the file is still there)."""
        root, is_dir = c["path"], c["kind"] == "dir"
        base, rel = (root, rel) if is_dir else (os.path.dirname(root), os.path.basename(root))
        try:
            with window(root) if is_dir else _nullcm():
                parts = split_rel(rel)
                try:
                    pfd = open_dir(base, parts[:-1])
                except FileNotFoundError:
                    return False
                try:
                    lstat_at(pfd, parts[-1])
                    return True
                except FileNotFoundError:
                    return False
                finally:
                    os.close(pfd)
        except (OSError, UnsafePath):
            return None

    def _one(self, c, f, live, *, delete: bool = True) -> tuple:
        """Re-verify and delete one file (delete=False: verify only). Returns ('done',) or (cancel_kind, note).

        Every step works relative to the parent folder opened without following symlinks (B8): a folder that was
        swapped for a symlink since the last scan cannot lead the unlink outside the container. The file that is
        hashed is the one that was lstat'ed (fstat of the open fd), and its stat is read again just before the unlink."""
        ctx = self.ctx
        root, is_dir = c["path"], c["kind"] == "dir"
        base, rel = (root, f["rel"]) if is_dir else (os.path.dirname(root), os.path.basename(root))
        with window(root) if is_dir else _nullcm():
            try:
                parts = split_rel(rel)
                pfd = open_dir(base, parts[:-1])
            except UnsafePath:
                return ("to_dirty", "the path goes through a symlink or a non-folder now; nothing deleted")
            except FileNotFoundError:
                pfd = None
            name = parts[-1]
            try:
                try:
                    st1 = lstat_at(pfd, name) if pfd is not None else None
                except FileNotFoundError:
                    st1 = None
                if st1 is None:
                    e = live.get(f["rel"])
                    if f["type"] == "file" and e is not None and e.md5 == f["drive_md5"] and e.size == f["size"]:
                        return ("done",)                              # already gone and Drive holds it: nothing lost
                    return ("to_synced", "vanished before it could be verified")
                if f["type"] == "symlink":
                    if not stat.S_ISLNK(st1.st_mode) or os.readlink(name, dir_fd=pfd) != f["link_target"]:
                        return ("to_dirty", "symlink changed")
                    if not delete:
                        return ("done",)
                    os.unlink(name, dir_fd=pfd)
                    crashpoint("evict.after_unlink")
                    return ("done",)
                if not stat.S_ISREG(st1.st_mode):
                    return ("to_dirty", "replaced by a different kind of file")
                if (st1.st_size, st1.st_mtime_ns, st1.st_ino) != (f["size"], f["mtime_ns"], f["inode"]):
                    return ("to_dirty", "changed since the last verification")
                e = live.get(f["rel"])
                if e is None:
                    return ("to_dirty", MISSING_ON_DRIVE)
                if e.size != f["size"] or e.md5 != f["drive_md5"]:
                    ctx.db.update("containers", "id", c["id"], attention="drive_changed")
                    ctx.notice("drive_changed", "urgent", f"{c['name']}: the Drive copy of {f['rel']} differs from what was "
                               "verified (changed on Drive?). Nothing was deleted.", container_id=c["id"])
                    return ("to_synced", DRIVE_DIFFERS)
                md5, hst = md5_at(pfd, name)                           # recomputed locally, never trusted from the DB
                if (hst.st_size, hst.st_mtime_ns, hst.st_ino) != (st1.st_size, st1.st_mtime_ns, st1.st_ino):
                    return ("to_dirty", "replaced while it was being opened")
                if md5 != e.md5:                                       # invariant 2: local MD5 == live Drive MD5
                    # B48: the stat is the recorded one (checked above, and again after hashing), so these bytes were not
                    # written as an edit: rot, or a tool that kept size and time. DIRTY would upload them over the good
                    # Drive copy; UNVERIFIED keeps them, locked and flagged, until a restore repairs them.
                    return ("to_unverified", "local bytes differ from the verified copy with size and time unchanged")
                st2 = lstat_at(pfd, name)
                if (st2.st_size, st2.st_mtime_ns, st2.st_ino) != (st1.st_size, st1.st_mtime_ns, st1.st_ino):
                    return ("to_dirty", "changed while it was being hashed")
                if not delete:
                    return ("done",)
                crashpoint("evict.before_unlink")
                os.unlink(name, dir_fd=pfd)
                crashpoint("evict.after_unlink")
                return ("done",)
            finally:
                if pfd is not None:
                    os.close(pfd)

    # ---- row bookkeeping --------------------------------------------------------------------------------------
    def _cancel_row(self, tid, r, outcome) -> None:
        kind, note = outcome
        j = self.ctx.journal
        if kind == "to_dirty":
            j.set_file_state(r["id"], "DIRTY", error=note)
        elif kind == "to_unverified":
            j.set_file_state(r["id"], "UNVERIFIED", error=note)
            self._unverified.append(r["rel"])
        else:
            j.set_file_state(r["id"], "SYNCED", error=note)
        j.cancel_rows(tid, [r["rel"]], note)

    def _upload_first(self, c, rows) -> list[str]:
        """Planned rows the verify pass made DIRTY: they need an upload before this container may be locked."""
        ids = [r["id"] for r in rows]
        if not ids:
            return []
        q = ",".join("?" * len(ids))
        return sorted(r["rel"] for r in self.ctx.db.q(f"SELECT rel FROM files WHERE id IN ({q}) AND state='DIRTY'", ids))

    def _cancel_rows_back(self, tid, rows, note) -> None:
        with self.ctx.db.tx():
            for r in rows:
                cur = self.ctx.db.one("SELECT state FROM files WHERE id=?", (r["id"],))
                if cur and cur["state"] == "EVICTING":
                    self.ctx.journal.set_file_state(r["id"], "SYNCED")
            self.ctx.journal.cancel_rows(tid, [r["rel"] for r in rows], note)

    def _unknown_entries(self, c) -> list[str]:
        """B19: entries in the (now locked) container that are not known and synced: no database row (created after
        the last scan, or while the sync before this offload ran), a NEW/DIRTY row, or a stat that differs from the
        record. Walked inside the daemon's window, with the scan's own filters."""
        from .scan import read_local_cfg, walk_container
        rows = {r["rel"]: r for r in self.ctx.db.q("SELECT * FROM files WHERE container_id=?", (c["id"],))}
        with window(c["path"]):
            lc = read_local_cfg(c["path"], self.ctx.cfg.eviction.idle_days)
            w = walk_container(c["path"], lc, count_problems=False)
        bad = _unsyncable(w.problems)                    # B33: a name, folder or depth the walk cannot represent
        for e in w.files:
            r = rows.get(e.rel)
            if r is None or r["state"] not in ("SYNCED", "EVICTING") or r["type"] != e.type or \
                    (e.type == "file" and (r["size"], r["mtime_ns"], r["inode"]) != (e.size, e.mtime_ns, e.inode)):
                bad.append(e.rel)
        return sorted(bad)

    def _cancel_all(self, tid, rows, note) -> None:
        self.ctx.journal.cancel_rows(tid, [r["rel"] for r in rows], note)

    def _abort(self, c, tid, rows) -> None:
        """Unexpected failure: cancel what is left, put EVICTING back to SYNCED, fix the lock, close the txn.

        B32: a row goes back to SYNCED only when its file is still there. A file that is gone (unlinked by this
        transaction before the error, its batch not committed yet) keeps EVICTING and its plan row stays PLANNED; the
        transaction is then left open for crash recovery, which marks it EVICTED once Drive vouches for it. Never
        SYNCED-but-absent: the scan would call that a user deletion and move the Drive copy out of the live path."""
        ctx = self.ctx
        try:
            left = [r for r in ctx.journal.pending_rows(tid)]
            open_rows = []
            with ctx.db.tx():
                back = []
                for p in left:
                    f = ctx.db.one("SELECT id,state FROM files WHERE container_id=? AND rel=?", (c["id"], p["rel"]))
                    if f and f["state"] == "EVICTING":
                        if self._present(c, p["rel"]) is False:
                            open_rows.append(p["rel"])
                            continue
                        ctx.journal.set_file_state(f["id"], "SYNCED")
                    back.append(p["rel"])
                ctx.journal.cancel_rows(tid, back, "aborted")
            if open_rows:                                # recovery finishes it (at the next start)
                ctx.journal.recompute_container_state(c["id"])
                cur = ctx.row(c["id"])
                if cur["kind"] == "dir" and os.path.isdir(cur["path"]) and not is_locked(cur["path"]):
                    lock_dir(cur["path"])
                ctx.notice("offload_interrupted", "urgent", f"{cur['name']}: an offload stopped on an error after "
                           f"{len(open_rows)} file(s) were removed; they are checked against Drive at the next start",
                           container_id=c["id"], data={"files": open_rows[:20]})
                ctx.state_changed(c["id"])
                return
            self._finish_lock_state(ctx.row(c["id"]), None, tid, "aborted by an error", status="FAILED")
        except Exception:
            pass

    def _finish_lock_state(self, c, saved, tid, summary, status="CANCELLED") -> None:
        ctx = self.ctx
        c = ctx.row(c["id"])
        st = ctx.journal.recompute_container_state(c["id"])
        if c["kind"] == "dir" and os.path.isdir(c["path"]):
            if st == "LOCAL":
                unlock_dir(c["path"], c["saved_mode"] or saved)
                ctx.db.update("containers", "id", c["id"], locked=0)
            elif not is_locked(c["path"]):
                lock_dir(c["path"])
        ctx.journal.finish(tid, status, summary)
        ctx.state_changed(c["id"])
        if st == "LOCAL":                              # the offload did not happen after all: the launcher comes back
            ctx.hooks.onboard(c["id"], "reconcile")

    def _finish(self, c, tid, saved, rows, done_rels, cancelled, who, reason, oplog_kind) -> dict:
        ctx = self.ctx
        cid = c["id"]
        root = c["path"]
        c = ctx.row(cid)
        st = ctx.journal.recompute_container_state(cid)
        if c["kind"] == "dir" and done_rels and not ctx.other_daemon():       # Q2: not a folder is removed either
            import json
            dirs = [d[0] for d in json.loads(c["dirs_json"] or "[]")]
            with window(root):
                remove_empty_dirs(root, dirs)
                if st == "OFFLOADED" and not ctx.dry_run and not ctx.handles_fn(root):
                    self._delete_disposables(c)
        freed = sum(r["size"] for r in rows if r["rel"] in set(done_rels))
        summary = f"{len(done_rels)} of {len(rows)} file(s) removed locally, {freed} bytes freed"
        if cancelled:
            summary += f"; {len(cancelled)} left in place ({cancelled[0][1]})"
        self._finish_lock_state(ctx.row(cid), saved, tid, summary, status="DONE" if done_rels or not cancelled else "CANCELLED")
        st = ctx.row(cid)["state"]
        if done_rels:
            ctx.oplog.record(who, oplog_kind, f"{c['name']}: {summary} ({reason})", container_id=cid, txn_id=tid,
                             before={"state": c["state"]}, after={"state": st},
                             undo={"op": "restore", "container": cid})
            ctx.notice("offloaded", "info", f"{c['name']}: {summary}", container_id=cid)
        ctx.events.emit("job", op="offload", container=cid, state="done", txn=tid)
        return {"container": c["name"], "txn": tid, "files": len(done_rels), "bytes": freed, "state": st,
                "cancelled": cancelled, "summary": summary}

    def _delete_disposables(self, c) -> None:
        import json
        root = os.path.realpath(c["path"])
        for rel, _b in json.loads(c["disp_json"] or "[]"):
            p = os.path.join(root, rel)
            real = os.path.realpath(p)
            if os.path.islink(p) or not real.startswith(root + os.sep) or not os.path.isdir(p):
                continue
            shutil.rmtree(p, ignore_errors=True)
        self.ctx.db.update("containers", "id", c["id"], disp_bytes=0, disp_json="[]")


class _nullcm:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False
