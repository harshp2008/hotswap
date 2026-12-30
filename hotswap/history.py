"""Drive-side access and layer 2 (file history on Drive).

`DriveStore` is the ONLY object that writes to Drive. Its rule (the extra invariant of phase 4):
before any Drive object is overwritten or removed, the old copy is moved server-side into
`<area-id>/.history/<datetime>-<seq>/<path>` (rclone moveto, no download, no upload). Every such move is
journaled in `remote_ops` first, so a crash between the move and the new upload is recoverable
(the old copy sits in history, the file is still DIRTY locally, the next sync uploads it again).

With `history.enabled = false` the old object goes to the Drive trash instead (still never a permanent delete).
The history purge removes old versions through the Drive trash, never the newest version of a path. It measures a
version's age with the corrected clock and removes nothing while the clock guard pauses (D63, D64).
"""
from __future__ import annotations

import json
import threading
from dataclasses import dataclass

from .db import Database
from .errors import AuthBroken, DuplicateName, RateLimited, Refused, RemoteError, VerifyMismatch
from .faults import crashpoint
from .rclone import SCRATCH_SUFFIX, Remote, RemoteEntry
from .sync import MANIFEST
from .util import Clock, gb, parse_ts_name, ts_name

HISTORY_DIR = ".history"


@dataclass
class Version:
    """One old copy of a file kept on Drive."""
    version: str           # folder name  <datetime>-<seq>
    path: str              # path under the area folder
    size: int
    ts: float
    md5: str | None = None

    def to_dict(self) -> dict:
        """The version as an API reply."""
        return {"version": self.version, "path": self.path, "size": self.size, "ts": self.ts, "md5": self.md5}

    @property
    def seq(self) -> int:
        """The database's counter at the move: the order of writing, whatever the clock said."""
        tail = self.version.rsplit("-", 1)[-1]
        return int(tail) if tail.isdigit() else -1


class DriveStore:
    """Every Drive read and write for one area; old objects go to history before they are replaced or removed."""
    def __init__(self, remote: Remote, db: Database, cfg, clock: Clock, area_id: str, *, lock=None, open_restores=None,
                 guard=None):
        self.guard = guard                 # the daemon's ClockGuard; None only for a store without a daemon (tests)
        self.remote = remote
        self.db = db
        self.cfg = cfg
        self.clock = clock
        self.area_id = area_id
        self.lock = lock if lock is not None else threading.RLock()       # shared by purge and history-restore (B11)
        self.open_history_restores: set[str] = open_restores if open_restores is not None else set()

    # ---- mode guard (D8) --------------------------------------------------------------------------------------
    def _guard(self, what: str, *, destructive: bool) -> None:
        """Backstop for D8, whatever the caller does: observe writes nothing to Drive; dry-run may only ADD objects
        (never overwrite, move away or remove one). Live does everything (still history-first)."""
        mode = self.cfg.mode.mode
        if mode == "observe":
            raise Refused(f"observe mode: no Drive writes ({what})", code="observe_mode")
        if mode != "live" and destructive:
            raise Refused(f"dry-run: {what} would overwrite or remove a Drive object; only planned", code="dry_run")

    # ---- naming ---------------------------------------------------------------------------------------------
    def p(self, rel: str = "") -> str:
        """A path in the area as a path on the remote."""
        rel = rel.strip("/")
        return f"{self.area_id}/{rel}" if rel else self.area_id

    def next_version(self) -> str:
        """A new history folder name, ordered even across clock jumps."""
        with self.db.tx():
            seq = int(self.db.get_meta("history_seq", "0")) + 1
            self.db.set_meta("history_seq", seq)
        return ts_name(self.clock.now(), seq)

    # ---- reads ----------------------------------------------------------------------------------------------
    def reachable(self) -> bool:
        """Can Drive be reached?"""
        return self.remote.reachable()

    def stat(self, rel: str) -> RemoteEntry | None:
        """The object at `rel`, or None."""
        return self.remote.stat(self.p(rel))

    def lsjson(self, rel: str = "", recursive: bool = False) -> list[RemoteEntry]:
        """The listing under `rel`."""
        return self.remote.lsjson(self.p(rel), recursive)

    def read_json(self, rel: str):
        """Read and decode a JSON object."""
        return json.loads(self.remote.read_bytes(self.p(rel)).decode("utf-8"))

    def download(self, rel: str, local: str) -> None:
        """Download one object."""
        self.remote.download(self.p(rel), local)

    # ---- the history move ----------------------------------------------------------------------------------
    def _op(self, kind: str, container_id: str | None, rel: str, hrel: str | None, status: str = "PLANNED") -> int:
        return self.db.exec(
            "INSERT INTO remote_ops(kind,container_id,rel,history_rel,status,created_at) VALUES(?,?,?,?,?,?)",
            (kind, container_id, rel, hrel, status, self.clock.now())).lastrowid

    def _op_status(self, op_id: int, status: str) -> None:
        self.db.update("remote_ops", "id", op_id, status=status)

    def preserve(self, rel: str, *, kind: str = "REPLACE", container_id: str | None = None):
        """Move the live object at `rel` (if any) out of the way. Returns (op_id, history_rel) or (None, None).

        Raises DuplicateName when the object name is ambiguous on Drive. Never deletes anything permanently."""
        cur = self.stat(rel)
        if cur is None:
            return None, None
        self._guard(f"moving {rel} out of the way", destructive=True)
        if rel.endswith(SCRATCH_SUFFIX):
            self.remote.trash(self.p(rel))
            return None, None
        if self.cfg.history.enabled:
            hrel = f"{HISTORY_DIR}/{self.next_version()}/{rel}"
            op = self._op(kind, container_id, rel, hrel)
            crashpoint("history.after_op_planned")
            self.remote.moveto(self.p(rel), self.p(hrel))
            crashpoint("history.after_move")
            self._op_status(op, "MOVED")
            return op, hrel
        op = self._op(kind, container_id, rel, None)
        crashpoint("history.after_op_planned")
        self.remote.trash(self.p(rel))                     # history layer off: Drive trash is the safety net
        crashpoint("history.after_move")
        self._op_status(op, "MOVED")
        return op, None

    # ---- uploads written down before the transfer (D70) ----------------------------------------------------------
    def _plan_uploads(self, container_id: str | None, items: list) -> None:
        """items = [(rel, md5, size)]: the objects the next transfer creates, in one commit, before it starts. An entry
        says what hotswap meant to put there; it proves nothing about what is there now."""
        if container_id is None or not items:
            return
        now = self.clock.now()
        with self.db.tx():
            for rel, md5, size in items:
                self.db.exec("INSERT OR REPLACE INTO uploads(rel,container_id,md5,size,created_at) VALUES(?,?,?,?,?)",
                             (rel, container_id, md5, size, now))
        crashpoint("upload.after_planned")

    def upload_settled(self, rel: str) -> None:
        """The record names the object (or it is known not to be ours): the entry has served its purpose."""
        self.db.exec("DELETE FROM uploads WHERE rel=?", (rel,))

    def retire_leftover(self, rel: str, *, md5: str, size: int, container_id: str) -> bool:
        """Move an interrupted upload's object to the history. False (and nothing is touched) when what is there now is
        not exactly what was written down before the transfer."""
        cur = self.stat(rel)
        if cur is None or cur.md5 != md5 or cur.size != size:
            return False
        op, _h = self.preserve(rel, kind="LEFTOVER", container_id=container_id)
        crashpoint("leftover.after_history_move")
        if op:
            self._op_status(op, "DONE")
        return True

    # ---- guarded writes --------------------------------------------------------------------------------------
    def put_file(self, local: str, rel: str, *, md5: str, size: int, container_id: str | None = None) -> RemoteEntry:
        """Upload `local` to `rel`. The old Drive copy (if different) is moved to history first.
        Verifies size and MD5 on Drive afterwards; a mismatch raises VerifyMismatch and the caller keeps the file DIRTY."""
        cur = self.stat(rel)
        if cur is not None and cur.md5 == md5 and cur.size == size:
            return cur                                       # already there and identical
        self._guard(f"upload of {rel}", destructive=cur is not None)
        op = None
        if cur is not None:
            op, _h = self.preserve(rel, kind="REPLACE", container_id=container_id)
        self._plan_uploads(container_id, [(rel, md5, size)])
        self.remote.upload(local, self.p(rel))
        crashpoint("upload.after_transfer")
        got = self.stat(rel)
        if got is None or got.size != size or got.md5 != md5:
            raise VerifyMismatch(f"Drive copy of {rel} does not match (size {getattr(got, 'size', None)} md5 "
                                 f"{getattr(got, 'md5', None)}, expected {size} {md5})",
                                 data={"rel": rel})
        if op:
            self._op_status(op, "DONE")
        return got

    def file_listing(self, prefix: str, names) -> dict[str, RemoteEntry]:
        """One recursive listing of `prefix`. A name in `names` that appears twice raises DuplicateName (B25)."""
        out: dict[str, RemoteEntry] = {}
        for e in self.lsjson(prefix, recursive=True):
            if e.is_dir:
                continue
            if e.path in out and e.path in names:
                raise DuplicateName(f"duplicate object names on Drive: {prefix}/{e.path}")
            out[e.path] = e
        return out

    def put_batch(self, local_root: str, prefix: str, items: list, *, container_id: str | None = None) -> dict:
        """`put_file` for many files of one folder: items = [(rel, md5, size)], one listing, one transfer, one listing.

        Returns {rel: RemoteEntry (verified on Drive) | VerifyMismatch (not proven) | None (dry-run: an overwrite is
        only planned)}. A differing Drive copy is moved to history first, one journaled op per file, exactly as in
        `put_file`. Offline, rate-limit and login errors are raised; the next run finds what did arrive."""
        names = {rel for rel, _m, _s in items}
        cur = self.file_listing(prefix, names)
        out: dict = {}
        send: list = []
        ops: dict = {}
        for rel, md5, size in items:
            e = cur.get(rel)
            if e is not None and e.md5 == md5 and e.size == size:
                out[rel] = e
                continue
            if e is not None and self.cfg.mode.mode == "dry-run":
                out[rel] = None
                continue
            self._guard(f"upload of {prefix}/{rel}", destructive=e is not None)
            if e is not None:
                op, _h = self.preserve(f"{prefix}/{rel}", kind="REPLACE", container_id=container_id)
                if op:
                    ops[rel] = op
            send.append((rel, md5, size))
        if not send:
            return out
        self._plan_uploads(container_id, [(f"{prefix}/{rel}", md5, size) for rel, md5, size in send])
        failure = None
        try:
            self.remote.upload_many(local_root, self.p(prefix), [s[0] for s in send], nbytes=sum(s[2] for s in send))
        except (RateLimited, AuthBroken):
            raise
        except RemoteError as e:                       # some files failed: the listing below says which
            failure = str(e)
        crashpoint("upload.after_transfer")
        got = self.file_listing(prefix, names)
        for rel, md5, size in send:
            g = got.get(rel)
            if g is None or g.size != size or g.md5 != md5:
                out[rel] = VerifyMismatch(f"Drive copy of {prefix}/{rel} does not match (size {getattr(g, 'size', None)} md5 "
                                          f"{getattr(g, 'md5', None)}, expected {size} {md5})" +
                                          (f"; {failure[-200:]}" if failure else ""), data={"rel": rel})
                continue
            out[rel] = g
            if rel in ops:
                self._op_status(ops[rel], "DONE")
        return out

    def download_batch(self, prefix: str, local_root: str, rels: list, *, nbytes: int = 0) -> None:
        """Download several files of one folder in one rclone run."""
        self.remote.download_many(self.p(prefix), local_root, rels, nbytes=nbytes)

    def put_bytes(self, rel: str, data: bytes, *, container_id: str | None = None) -> None:
        """Atomic small-file write: scratch name, move the old one to history, rename into place."""
        tmp = rel + SCRATCH_SUFFIX
        live = self.stat(rel) is not None
        self._guard(f"write of {rel}", destructive=live or (self.stat(tmp) is not None and
                                                            not self._open_manifest_replace(rel, container_id)))
        self.remote.write_bytes(self.p(tmp), data)
        crashpoint("manifest.after_tmp_written")
        op = None
        if self.stat(rel) is not None:
            op, _h = self.preserve(rel, kind="REPLACE", container_id=container_id)
        crashpoint("manifest.after_history_move")
        self.remote.moveto(self.p(tmp), self.p(rel))
        crashpoint("manifest.after_rename")
        if op:
            self._op_status(op, "DONE")

    def _open_manifest_replace(self, rel: str, container_id: str | None) -> bool:
        """D71: the one thing dry-run may write over is hotswap's own scratch object of a manifest replace that was
        killed. True only when `rel` is that very container's manifest and the journal still has its replace open. (The
        caller asks only when no manifest is live: a live one is never replaced in dry-run.)"""
        c = self.db.one("SELECT drive_path FROM containers WHERE id=?", (container_id,))
        return c is not None and rel == f"{c['drive_path']}/{MANIFEST}" and self.db.one(
            "SELECT id FROM remote_ops WHERE kind='REPLACE' AND status IN ('PLANNED','MOVED') AND rel=? AND container_id=?",
            (rel, container_id)) is not None

    def put_back(self, hrel: str, rel: str, *, md5: str, size: int) -> RemoteEntry:
        """Undo a history move whose replacement never arrived (D67): copy the history version back to the live path,
        server side. Only ADDS an object (refused if anything is at `rel`); the version stays in history. Verified."""
        self._guard(f"putting {rel} back from history", destructive=False)
        if self.stat(rel) is not None:
            raise Refused(f"{rel} is on Drive again; nothing is put back over it", code="exists")
        self.remote.copyto(self.p(hrel), self.p(rel))
        got = self.stat(rel)
        if got is None or got.md5 != md5 or got.size != size:
            raise VerifyMismatch(f"the copy of {rel} put back from history does not match", data={"rel": rel})
        return got

    def remove(self, rel: str, *, container_id: str | None = None) -> str | None:
        """Remove a Drive object: history move only (the object leaves its live path, a copy stays in history)."""
        self._guard(f"removal of {rel}", destructive=True)
        op, hrel = self.preserve(rel, kind="REMOVE", container_id=container_id)
        if op:
            self._op_status(op, "DONE")
        return hrel

    def remove_tree(self, prefix: str, *, container_id: str | None = None) -> int:
        """Remove every file under a prefix, each one to history."""
        self._guard(f"removal of {prefix}", destructive=True)
        n = 0
        for e in self.lsjson(prefix, recursive=True):
            if not e.is_dir:
                self.remove(f"{prefix.strip('/')}/{e.path}", container_id=container_id)
                n += 1
        return n

    # ---- history reads / restore ------------------------------------------------------------------------------
    def versions(self, path: str | None = None, prefix: str | None = None) -> list[Version]:
        """The history versions, of one path or under a prefix."""
        out = []
        for e in self.lsjson(HISTORY_DIR, recursive=True):
            if e.is_dir:
                continue
            ver, _, rest = e.path.partition("/")
            if not rest:
                continue
            ts = parse_ts_name(ver)
            if ts is None:
                continue
            if path is not None and rest != path:
                continue
            if prefix is not None and not rest.startswith(prefix):
                continue
            out.append(Version(ver, rest, e.size, ts, e.md5))
        out.sort(key=lambda v: (v.version, v.path))
        return out

    def restore_version(self, path: str, *, version: str | None = None, at: float | None = None,
                        container_id: str | None = None) -> Version:
        """Put a history version back at `path` on Drive. The current object (if any) goes to history first;
        the chosen version is COPIED (server side), so it stays in history too."""
        self._guard(f"history restore of {path}", destructive=True)
        with self.lock:                                  # B11: a purge cannot run between the move and the copy
            self.open_history_restores.add(path)
            try:
                vs = self.versions(path=path)
                if not vs:
                    raise RemoteError(f"no history for {path}", code="no_history", data={"path": path})
                written = sorted(vs, key=lambda v: (v.seq, v.version))
                if not version and [v.version for v in written] != [v.version for v in vs]:
                    # B76 (D69): the names sort by the wall clock, which was wrong for some of them; "the newest" and
                    # "live at that time" cannot be told from the names. Nothing is guessed, nothing moved yet.
                    raise Refused(f"the history versions of {path} do not sort by name in the order they were written "
                                  "(the date was wrong for some of them); pick one with --version: "
                                  + ", ".join(v.version for v in written), code="version_order",
                                  data={"path": path, "versions": [v.to_dict() for v in written]})
                if version:
                    pick = [v for v in vs if v.version == version]
                elif at is not None:
                    # a version's time is when it was moved OUT of the live path; the content live at `at` is the first
                    # one moved out after `at`
                    pick = [v for v in vs if v.ts > at][:1]
                else:
                    pick = vs[-1:]
                if not pick:
                    raise RemoteError(f"no history version of {path} at that time", code="no_history", data={"path": path})
                v = pick[0]
                op = None
                if self.stat(path) is not None:
                    op, _h = self.preserve(path, kind="REPLACE", container_id=container_id)
                crashpoint("history_restore.after_move")
                self.remote.copyto(self.p(f"{HISTORY_DIR}/{v.version}/{path}"), self.p(path))
                got = self.stat(path)
                if got is None or got.md5 != v.md5:
                    raise VerifyMismatch(f"restored copy of {path} does not match the history version")
                if op:
                    self._op_status(op, "DONE")
            finally:
                self.open_history_restores.discard(path)
        return v

    # ---- retention -------------------------------------------------------------------------------------------
    def purge(self, *, dry_run: bool = False) -> dict:
        """Apply keep_days and max_gb. Never the newest version of a path; skips paths under an open restore.
        Removal goes through the Drive trash. Returns what was (or would be) removed."""
        if not dry_run:
            self._guard("history purge", destructive=True)
        with self.lock:                                  # B11: never interleaved with a history-restore
            return self._purge(dry_run)

    def _held(self) -> bool:
        return self.guard is not None and self.guard.holds_removals()

    def _age(self, v: Version) -> float:
        return self.guard.age(v.ts) if self.guard is not None else self.clock.now() - v.ts

    def _purge(self, dry_run: bool) -> dict:
        h = self.cfg.history
        report = {"removed": [], "kept_newest": 0, "usage_before": 0, "usage_after": 0, "dry_run": dry_run,
                  "auto_purge": h.auto_purge, "warn": False, "paused": False}
        if self._held():
            report["paused"] = True
            return report
        vs = self.versions()
        usage = sum(v.size for v in vs)
        report["usage_before"] = usage
        cap = gb(h.max_gb)
        if not h.auto_purge:
            report["warn"] = usage >= 0.8 * cap
            report["usage_after"] = usage
            return report
        # B73: names sort by the wall clock, which may have been wrong; the counter does not, but starts again with a
        # new database. The newest by either is kept.
        by_name: dict[str, Version] = {}
        by_seq: dict[str, Version] = {}
        for v in vs:
            if v.path not in by_name or v.version > by_name[v.path].version:
                by_name[v.path] = v
            if v.path not in by_seq or v.seq > by_seq[v.path].seq:
                by_seq[v.path] = v
        report["kept_newest"] = len(by_name)
        kept = {(v.path, v.version) for v in (*by_name.values(), *by_seq.values())}
        age = {(v.path, v.version): self._age(v) for v in vs}
        cand = [v for v in vs if (v.path, v.version) not in kept and v.path not in self.open_history_restores]
        cand.sort(key=lambda v: (-age[v.path, v.version], v.version, v.path))               # oldest first
        doomed = [v for v in cand if age[v.path, v.version] > h.keep_days * 86400]
        left = usage - sum(v.size for v in doomed)
        for v in cand:
            if left <= cap:
                break
            if v in doomed:
                continue
            doomed.append(v)
            left -= v.size
        if self._held():                                  # asked again: the clock may have jumped during the listing
            report.update(paused=True, usage_after=usage)
            return report
        for v in doomed:
            report["removed"].append(v.to_dict())
            if not dry_run:
                self.remote.trash(self.p(f"{HISTORY_DIR}/{v.version}/{v.path}"))
        report["usage_after"] = left if not dry_run else usage
        report["warn"] = left >= 0.8 * cap and cap > 0 and left > cap
        return report
