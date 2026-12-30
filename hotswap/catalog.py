"""Container management: register / unregister, collections, pinning, rename and move detection, touch.

Clients never call this directly; the daemon (service) runs it on their behalf over the control socket.
"""
from __future__ import annotations

import json
import os
import stat
import uuid

from .errors import Refused
from .lock import is_locked, window
from .scan import (ID_MARKER, KEEP_MARKER, discover_children, identity_ok, name_problem, preflight,
                   read_local_cfg, scan_container)
from .util import atomic_write


BAD_NAME = "bad_folder_name"


def _name(path: str) -> str:
    return os.path.basename(path.rstrip(os.sep))


class Catalog:
    """What hotswap manages: registering collections and containers, unregistering, pinning and touching."""
    def __init__(self, ctx):
        self.ctx = ctx

    # ---- preflight -----------------------------------------------------------------------------------------
    def drive_dupes(self, drive_path: str):
        """A check that lists names which occur twice under `drive_path` on Drive."""
        def check():
            try:
                es = self.ctx.store.lsjson(drive_path, recursive=True)
            except Exception:
                return []
            seen, dup = set(), []
            for e in es:
                if e.is_dir:
                    continue
                if e.path in seen:
                    dup.append(e.path)
                seen.add(e.path)
            return dup
        return check

    def preflight(self, path: str, kind: str = "container", mode: str = "dir"):
        """Would this path be accepted? Changes nothing."""
        return preflight(path, kind, self.ctx.cfg, self.ctx.db, mode=mode)

    # ---- collections -----------------------------------------------------------------------------------------
    def register_collection(self, path: str, *, mode: str = "dir", who: str = "user") -> dict:
        """Manage a folder whose children each become a container."""
        ctx = self.ctx
        if mode not in ("dir", "file"):
            raise Refused("collection mode must be 'dir' or 'file'", code="bad_request")
        pf = self.preflight(path, "collection", mode)
        if not pf.ok:
            raise Refused("; ".join(pf.errors), code="preflight_failed", data=pf.to_dict())
        real = os.path.realpath(path)
        name = _name(real)
        if ctx.db.one("SELECT 1 FROM collections WHERE name=?", (name,)):
            raise Refused(f"a collection named '{name}' already exists", code="name_taken")
        ctx.db.exec("INSERT INTO collections(name,path,mode,created_at) VALUES(?,?,?,?)", (name, real, mode, ctx.clock.now()))
        ctx.oplog.record(who, "register_collection", f"collection {name} registered ({mode} mode) at {real}", subject=real,
                         after={"name": name, "path": real, "mode": mode})
        res = self.scan_collection(ctx.db.one("SELECT * FROM collections WHERE name=?", (name,)), who="auto")
        return {"collection": name, "path": real, "mode": mode, **res, "preflight": pf.to_dict()}

    def scan_collection(self, col, *, who: str = "auto") -> dict:
        """Every direct child becomes a container (also children created later)."""
        ctx = self.ctx
        known = {r["path"] for r in ctx.db.q("SELECT path FROM containers WHERE managed=1")}
        cands, loose = discover_children(col["path"], col["mode"])
        created, blocked = [], []
        for p in cands:
            if p in known:
                continue
            r = ctx.db.one("SELECT * FROM containers WHERE path=? AND managed=0", (p,))
            if r:                                   # unmarked by the user earlier: stay unmanaged until `register`
                continue
            try:
                out = self.register_container(p, who=who, mode=col["mode"], collection=col)
                created.append(out["container"]["name"])
            except Refused as e:
                blocked.append({"name": _name(p), "path": p, "errors": (e.data or {}).get("errors") or [e.message]})
        return {"created": created, "blocked": blocked, "loose_files": [_name(x) for x in loose]}

    def collection_for(self, path: str):
        """The active collection a path is a direct child of, or None."""
        parent = os.path.dirname(os.path.realpath(path))
        return self.ctx.db.one("SELECT * FROM collections WHERE path=? AND active=1", (parent,))

    # ---- register / unregister -----------------------------------------------------------------------------------
    def register_container(self, path: str, *, who: str = "user", mode: str = "dir", collection=None, log: bool = True) -> dict:
        """Start managing one folder or file: check it, mark it, record it and scan it."""
        ctx = self.ctx
        real = os.path.realpath(path)
        col = collection or self.collection_for(real)
        if col is not None:
            mode = col["mode"]
        if ctx.area.check().ok is False:
            raise Refused("the area is not available (unmounted?)", code="area_unmounted")
        if ctx.observe:                              # D8: registering writes .hotswap-id into the area
            raise Refused("observe mode is read-only: registration writes a marker into the area", code="observe_mode")
        existing = ctx.db.one("SELECT * FROM containers WHERE path=?", (real,))
        if existing and existing["managed"]:
            raise Refused(f"{real} is already a container", code="already_registered")
        pf = preflight(real, "container", ctx.cfg, ctx.db, mode=mode,
                       drive_dupes=self.drive_dupes(existing["drive_path"]) if existing else None)
        if not pf.ok:
            raise Refused("preflight failed: " + "; ".join(pf.errors), code="preflight_failed",
                          data={**pf.to_dict(), "errors": pf.errors})
        now = ctx.clock.now()
        kind = "file" if mode == "file" else "dir"
        if existing:                                 # re-mark: same identity as before (D13)
            cid = existing["id"]
            ctx.db.update("containers", "id", cid, managed=1, attention=None)
            self._cancel_pending_remote_delete(cid)
            if any(name_problem(part) for part in existing["drive_path"].split("/")):
                # B42: its Drive folder carries a refused name: it gets a new one and every file is uploaded to it
                # afresh (unmarking required a fully local container). The old Drive folder is left as it is.
                with ctx.db.tx():
                    ctx.db.exec("DELETE FROM files WHERE container_id=?", (cid,))
                    ctx.db.update("containers", "id", cid, name=_name(real),
                                  drive_path=f"{col['name'] if col else '_containers'}/{_name(real)}--{cid[:8]}")
        else:
            cid = str(uuid.uuid4())
            st = os.lstat(real)
            ctx.db.exec(
                "INSERT INTO containers(id,collection_id,name,path,kind,inode,dev,drive_path,state,registered_at,last_change_seen)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (cid, col["id"] if col else None, _name(real), real, kind, st.st_ino, st.st_dev,
                 f"{col['name'] if col else '_containers'}/{_name(real)}--{cid[:8]}", "LOCAL", now, now))
        if kind == "dir":
            atomic_write(os.path.join(real, ID_MARKER), (cid + "\n").encode())
        c = ctx.row(cid)
        scan_container(ctx.db, ctx.journal, ctx.cfg, ctx.clock, c)
        ctx.db.update("containers", "id", cid, last_change_seen=now)
        self.reconcile_pin(ctx.row(cid))
        if log:
            ctx.oplog.record(who, "mark", f"marked {real} as a container", container_id=cid, subject=real,
                             after={"path": real, "collection": col["name"] if col else None},
                             undo={"op": "unmark", "container": cid})
        ctx.state_changed(cid)
        ctx.hooks.onboard(cid, "register")                   # a no-op unless this container already has hook scripts
        return {"container": ctx.container_dict(ctx.row(cid)), "preflight": pf.to_dict()}

    def _cancel_pending_remote_delete(self, cid: str) -> None:
        for t in self.ctx.journal.unfinished("REMOTE_DELETE"):
            if t["container_id"] == cid and json.loads(t["params_json"] or "{}").get("whole_container"):
                self.ctx.journal.cancel_rows(t["id"], [r["rel"] for r in self.ctx.journal.pending_rows(t["id"])], "re-marked")
                self.ctx.journal.finish(t["id"], "CANCELLED", "container marked again before the grace period ended")

    def unregister(self, ref: str, *, who: str = "user", delete_from_drive: bool = False, log: bool = True) -> dict:
        """Stop managing a container, keeping the local files."""
        ctx = self.ctx
        c = ctx.resolve(ref)
        if c["id"] in ctx.busy:
            raise Refused(f"{c['name']} is busy ({ctx.busy[c['id']]})", code="busy")
        counts = ctx.journal.file_counts(c["id"])
        # B42: a folder with a bad name may never become synced, so unmarking it (which keeps every local file) is
        # allowed with files that were never uploaded, unless the Drive copy is to be removed as well
        unsynced_ok = c["attention"] == BAD_NAME and not delete_from_drive and set(counts) <= {"NEW", "DIRTY", "SYNCED"}
        if c["state"] != "LOCAL" or c["locked"] or (any(k != "SYNCED" for k in counts) and not unsynced_ok):
            raise Refused("unmark is only offered when the container is fully local and synced; restore it first",
                          code="not_local_synced", data={"state": ctx.effective_state(c), "files": counts})
        if c["attention"] and c["attention"] != BAD_NAME:
            raise Refused("container needs attention first", code="attention")
        if c["kind"] == "dir":
            try:
                os.unlink(os.path.join(c["path"], ID_MARKER))
            except FileNotFoundError:
                pass
            ctx.db.exec("DELETE FROM files WHERE container_id=? AND rel=?", (c["id"], ID_MARKER))
        ctx.db.update("containers", "id", c["id"], managed=0)
        if c["attention"] == BAD_NAME:                    # an unmarked folder must not hold up go-live
            ctx.db.update("containers", "id", c["id"], attention=None, last_error=None)
            ctx.clear_notice(BAD_NAME, c["id"])
        pending = None
        if delete_from_drive:
            due = ctx.clock.now() + ctx.cfg.sync.delete_grace_hours * 3600
            pending = ctx.journal.begin_txn("REMOTE_DELETE", c["id"], who=who,
                                            reason=f"unmark {c['name']} with 'delete from Drive'", rules="user_request",
                                            rows=[(c["drive_path"], 0, None)], due_at=due,
                                            params={"whole_container": True, "drive_path": c["drive_path"]},
                                            dry_run=ctx.dry_run)
        if log:
            ctx.oplog.record(who, "unmark", f"unmarked {c['path']} (files stay; Drive copy "
                             f"{'scheduled for removal into history' if delete_from_drive else 'kept'})",
                             container_id=c["id"], subject=c["path"], undo={"op": "mark", "container": c["id"]},
                             before={"managed": True}, after={"managed": False, "delete_from_drive": delete_from_drive})
        ctx.state_changed(c["id"])
        return {"unmarked": c["name"], "delete_from_drive": delete_from_drive, "remote_delete_txn": pending}

    def remanage(self, cid: str, who: str, log: bool = True) -> dict:
        """Register again a container that was unregistered."""
        r = self.ctx.row(cid) if self.ctx.db.one("SELECT 1 FROM containers WHERE id=?", (cid,)) else None
        if r is None:
            raise Refused("unknown container", code="not_found")
        if not os.path.lexists(r["path"]):
            raise Refused("the folder is gone, nothing to mark", code="not_found")
        return self.register_container(r["path"], who=who, mode="file" if r["kind"] == "file" else "dir", log=log)

    # ---- folder names (B42) ----------------------------------------------------------------------------------------
    @staticmethod
    def _name_reason(c) -> str | None:
        col, _, leaf = (c["drive_path"] or "").partition("/")
        if name_problem(col):
            return (f"its collection's folder name contained {name_problem(col)} when it was registered: unregister it and "
                    "move it into a collection with a plain name")
        if name_problem(leaf):                    # the Drive path is fixed at registration: renaming alone is not enough
            return (f"folder name contained {name_problem(leaf)} when it was registered: unregister it, rename the folder "
                    "and register it again")
        own = name_problem(_name(c["path"]))
        return f"folder name contains {own}: rename it or unregister" if own else None

    def check_names(self) -> list:
        """B37 for containers that are already registered: a folder name that registration would refuse puts the
        container in ATTENTION (never offloaded, still restorable); a plain name again lifts it."""
        ctx = self.ctx
        flagged = []
        for c in ctx.db.q("SELECT * FROM containers WHERE managed=1"):
            why = self._name_reason(c)
            if why and c["attention"] in (None, BAD_NAME):
                flagged.append(c["id"])
                if c["attention"] != BAD_NAME or c["last_error"] != why:
                    ctx.db.update("containers", "id", c["id"], attention=BAD_NAME, last_error=why)
                    ctx.notice(BAD_NAME, "urgent", f"{c['name']!r}: {why}. It is not offloaded until then.",
                               container_id=c["id"])
                    ctx.state_changed(c["id"])
            elif not why and c["attention"] == BAD_NAME:
                ctx.db.update("containers", "id", c["id"], attention=None, last_error=None)
                ctx.clear_notice(BAD_NAME, c["id"])
                ctx.state_changed(c["id"])
        return flagged

    # ---- pinning ---------------------------------------------------------------------------------------------------
    def _in_keep_paths(self, path: str) -> bool:
        rp = os.path.realpath(path)
        return any(os.path.realpath(k) == rp for k in self.ctx.cfg.keep.keep_paths)

    def reconcile_pin(self, c) -> bool:
        """DB pin <-> .hotswap-keep marker <-> keep_paths <-> keep = true in .hotswap.toml. Returns pinned."""
        ctx = self.ctx
        c = ctx.row(c["id"])
        marker = os.path.join(c["path"], KEEP_MARKER)
        locked = bool(c["locked"])
        has_marker = False
        lc_keep = False
        if c["kind"] == "dir":
            if not locked and os.path.isdir(c["path"]):
                has_marker = os.path.exists(marker)
                lc_keep = read_local_cfg(c["path"], ctx.cfg.eviction.idle_days).keep
            else:                                    # locked: trust what the DB knew at the last scan
                lc_keep = bool(json.loads(c["local_cfg_json"] or "{}").get("keep"))
                has_marker = bool(c["pinned"]) and c["pin_source"] in ("marker", "api")
        cfg_pin = self._in_keep_paths(c["path"])
        pinned, src = bool(c["pinned"]), c["pin_source"]
        if cfg_pin and (not pinned or src != "config"):
            pinned, src = True, "config"
        elif src == "config" and not cfg_pin:
            pinned, src = False, None                 # removed from keep_paths: the config pin goes away
        if not pinned and has_marker and not locked:
            pinned, src = True, "marker"              # a marker created by hand pins in the DB
        if not pinned and lc_keep:
            pinned, src = True, "toml"
        if pinned != bool(c["pinned"]) or src != c["pin_source"]:
            ctx.db.update("containers", "id", c["id"], pinned=int(pinned), pin_source=src)
            if pinned and not c["pinned"]:
                ctx.oplog.record("auto", "pin", f"{c['name']} pinned ({src})", container_id=c["id"],
                                 undo=None, after={"source": src})
        # DB pin is sticky: re-create a lost marker (D14), deferred while the container is busy
        if pinned and c["kind"] == "dir" and src in ("marker", "api") and not has_marker:
            if c["id"] in ctx.busy or not os.path.isdir(c["path"]) or ctx.observe:
                ctx.db.update("containers", "id", c["id"], marker_dirty=1)
            else:
                try:
                    with window(c["path"]):
                        atomic_write(marker, b"")
                    ctx.db.update("containers", "id", c["id"], marker_dirty=0)
                except OSError:
                    ctx.db.update("containers", "id", c["id"], marker_dirty=1)
        return pinned

    def keep(self, ref: str, who: str = "user", log: bool = True) -> dict:
        """Pin a container: it is never offloaded."""
        ctx = self.ctx
        c = ctx.resolve(ref)
        if c["pinned"]:
            return {"pinned": True, "unchanged": True, "container": c["name"]}
        ctx.db.update("containers", "id", c["id"], pinned=1, pin_source="api")
        self.reconcile_pin(ctx.row(c["id"]))
        if log:
            ctx.oplog.record(who, "pin", f"pinned {c['name']} (never offloaded, still synced)", container_id=c["id"],
                             undo={"op": "unpin", "container": c["id"]}, before={"pinned": False}, after={"pinned": True})
        ctx.state_changed(c["id"])
        return {"pinned": True, "container": c["name"]}

    def unkeep(self, ref: str, who: str = "user", log: bool = True) -> dict:
        """Remove a pin set through the API; a pin from the config stays."""
        ctx = self.ctx
        c = ctx.resolve(ref)
        if not c["pinned"]:
            return {"pinned": False, "unchanged": True, "container": c["name"]}
        if c["pin_source"] == "config" or self._in_keep_paths(c["path"]):
            raise Refused("pinned by keep_paths in the config file; remove it there", code="pinned_by_config")
        if c["pin_source"] == "toml":
            raise Refused("pinned by keep = true in .hotswap.toml; change it there", code="pinned_by_toml")
        marker = os.path.join(c["path"], KEEP_MARKER)
        if c["kind"] == "dir" and os.path.isdir(c["path"]):
            try:
                with window(c["path"]):
                    if os.path.exists(marker):
                        os.unlink(marker)
            except OSError:
                pass
        ctx.db.update("containers", "id", c["id"], pinned=0, pin_source=None, marker_dirty=0)
        if log:
            ctx.oplog.record(who, "unpin", f"unpinned {c['name']} (normal eviction rules apply again)", container_id=c["id"],
                             undo={"op": "pin", "container": c["id"]}, before={"pinned": True}, after={"pinned": False})
        ctx.state_changed(c["id"])
        return {"pinned": False, "container": c["name"]}

    def touch(self, ref: str, who: str = "user") -> dict:
        """Reset a container's idle clock."""
        c = self.ctx.resolve(ref)
        self.ctx.db.update("containers", "id", c["id"], last_touch=self.ctx.clock.now())
        self.ctx.oplog.record(who, "touch", f"touched {c['name']} (idle clock reset)", container_id=c["id"])
        return {"container": c["name"], "idle_days": 0.0}

    # ---- renames and moves -------------------------------------------------------------------------------------------
    def detect_moves(self) -> list:
        """A container whose folder vanished is looked up by inode and `.hotswap-id` among the collections'
        children and re-pointed (rename / move). Not found => hold (ATTENTION), never propagated."""
        ctx = self.ctx
        out = []
        cols = ctx.db.q("SELECT * FROM collections WHERE active=1")
        for c in ctx.db.q("SELECT * FROM containers WHERE managed=1"):
            if c["id"] in ctx.busy:
                continue
            ident = identity_ok(c)
            if ident:                                 # B13: the folder at the path must BE this container, not a namesake
                continue
            if ident is None and c["kind"] == "file" and c["state"] == "OFFLOADED":
                continue                              # absent is normal for an offloaded file container
            found = None
            for col in cols:
                try:
                    entries = list(os.scandir(col["path"]))
                except OSError:
                    continue
                for e in entries:
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    same = (st.st_dev, st.st_ino) == (c["dev"], c["inode"])
                    if not same and c["kind"] == "dir" and stat.S_ISDIR(st.st_mode) and not is_locked(e.path):
                        try:
                            with open(os.path.join(e.path, ID_MARKER)) as fh:
                                same = fh.read().strip() == c["id"]
                        except OSError:
                            pass
                    if same and e.path not in {r["path"] for r in ctx.db.q("SELECT path FROM containers WHERE id<>?", (c["id"],))}:
                        found = (col, e.path)
                        break
                if found:
                    break
            if found:
                col, newp = found
                kind = "rename" if os.path.dirname(newp) == os.path.dirname(c["path"]) else "move"
                ctx.db.update("containers", "id", c["id"], path=newp, name=_name(newp), collection_id=col["id"])
                ctx.oplog.record("user", kind, f"{c['path']} -> {newp}", container_id=c["id"], subject=newp,
                                 before={"path": c["path"]}, after={"path": newp},
                                 undo={"op": "move", "container": c["id"], "to": c["path"]})
                ctx.state_changed(c["id"])
                out.append((c["id"], kind, newp))
            elif not c["attention"]:
                ctx.db.update("containers", "id", c["id"], attention="root_missing")
                what = "disappeared from" if ident is None else "was replaced by a different folder at"
                ctx.notice("root_missing", "urgent",
                           f"{c['name']} {what} {c['path']}. Nothing was changed on Drive. "
                           "Restore it from Drive or confirm the deletion (resolve).", container_id=c["id"])
                ctx.state_changed(c["id"])
        return out

    def move_back(self, cid: str, to: str, who: str) -> dict:
        """Undo of a rename/move: put the folder back at its old path, then re-point the container."""
        ctx = self.ctx
        c = ctx.row(cid)
        if os.path.lexists(to):
            raise Refused(f"{to} already exists; cannot move back", code="undo_unavailable")
        if not os.path.lexists(c["path"]):
            raise Refused("the container is not at its recorded path", code="undo_unavailable")
        old = c["path"]
        os.rename(old, to)
        col = self.collection_for(to)
        ctx.db.update("containers", "id", cid, path=to, name=_name(to),
                      collection_id=col["id"] if col else c["collection_id"])
        return {"path": to, "was": old}
