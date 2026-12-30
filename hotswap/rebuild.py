"""`rebuild`: recreate the catalog (state DB) from the `.hotswap-id` markers inside the area plus the per-container
manifests on Drive. For a reinstall where the DB is lost and the partition survived (DESIGN.md storage decision).

Additive and safe: it only inserts rows for containers the DB does not know, never touches Drive and never
changes a local file. Locked (0000) containers cannot show their marker, so they are matched by collection and
name against the Drive manifests and treated as OFFLOADED (D19); a restore re-hashes everything anyway.
"""
from __future__ import annotations

import json
import os
import uuid

from .errors import Offline, Refused, RemoteError
from .lock import is_locked
from .scan import ID_MARKER, discover_children, scan_container
from .sync import MANIFEST
from .util import md5_file


def _is_uuid(s: str) -> bool:
    try:
        return str(uuid.UUID(s)) == s
    except (ValueError, AttributeError, TypeError):
        return False


class Rebuilder:
    """Rebuilds the database from the manifests on Drive and what is in the area."""
    def __init__(self, ctx, catalog):
        self.ctx = ctx
        self.catalog = catalog

    def rebuild(self, *, apply: bool = True, who: str = "user") -> dict:
        """Compare, and with `apply` record what was found."""
        ctx = self.ctx
        st = ctx.area.check()
        if not st.ok:
            raise Refused(f"the area is not usable: {st.detail}", code="area_unmounted")
        if not ctx.store.reachable():
            raise Offline("Drive is unreachable: the manifests cannot be read")
        rep = {"apply": apply, "area_id": ctx.area_id, "collections": [], "containers": [], "new_local": [],
               "orphans_on_drive": [], "skipped": [], "already_known": []}
        known_ids = {r["id"] for r in ctx.db.q("SELECT id FROM containers")}
        # ---- what Drive knows: <area-id>/<collection>/<name>--<id8>/.hotswap-manifest.json
        by_id: dict[str, dict] = {}
        for e in ctx.store.lsjson("", recursive=False):
            if not e.is_dir or e.path.startswith("."):
                continue
            col = e.path
            for d in ctx.store.lsjson(col, recursive=False):
                if not d.is_dir:
                    continue
                try:
                    man = ctx.store.read_json(f"{col}/{d.path}/{MANIFEST}")
                except (RemoteError, ValueError):
                    rep["skipped"].append({"drive_path": f"{col}/{d.path}", "why": "no readable manifest"})
                    continue
                if not _is_uuid(str(man.get("container_id"))):
                    rep["skipped"].append({"drive_path": f"{col}/{d.path}", "why": "manifest without a valid container id"})
                    continue
                man["_drive_path"] = f"{col}/{d.path}"
                man["_collection"] = col
                by_id[man["container_id"]] = man
        collections = {m["_collection"] for m in by_id.values()}
        for q in ctx.cfg.quotas:
            collections.add(q)
        # ---- local collections
        for name in sorted(collections):
            path = os.path.join(ctx.mount, name)
            if not os.path.isdir(path):
                rep["skipped"].append({"collection": name, "why": "folder missing locally"})
                continue
            kinds = {m.get("kind", "dir") for m in by_id.values() if m["_collection"] == name}
            mode = "file" if kinds == {"file"} else "dir"
            col = ctx.db.one("SELECT * FROM collections WHERE name=?", (name,))
            if col is None and apply:
                ctx.db.exec("INSERT INTO collections(name,path,mode,created_at) VALUES(?,?,?,?)",
                            (name, os.path.realpath(path), mode, ctx.clock.now()))
                col = ctx.db.one("SELECT * FROM collections WHERE name=?", (name,))
            rep["collections"].append({"name": name, "mode": mode})
            self._collection(name, path, mode, col, by_id, known_ids, rep, apply)
        for cid, man in by_id.items():
            if cid not in known_ids and not any(c["id"] == cid for c in rep["containers"]):
                if not any(o["id"] == cid for o in rep["orphans_on_drive"]):
                    rep["orphans_on_drive"].append({"id": cid, "name": man["name"], "drive_path": man["_drive_path"]})
        rep["hooks"] = {"restored": {}, "needs_approval": {}}
        for cid in sorted(known_ids | {i["id"] for i in rep["containers"]}):
            r = ctx.hooks.restore_meta(cid, apply=apply)
            if r["restored"]:
                rep["hooks"]["restored"][cid] = r["restored"]
            if r["needs_approval"]:
                rep["hooks"]["needs_approval"][cid] = r["needs_approval"]
        if apply:
            self.catalog.check_names()                    # B42
            ctx.oplog.record(who, "rebuild",f"catalog rebuilt: {len(rep['containers'])} container(s) recovered, "
                             f"{len(rep['new_local'])} new, {len(rep['orphans_on_drive'])} only on Drive")
        return rep

    # ---- one collection ---------------------------------------------------------------------------------------------
    def _collection(self, cname, cpath, mode, col, by_id, known_ids, rep, apply) -> None:
        mans_by_name = {m["name"]: m for m in by_id.values() if m["_collection"] == cname}
        cands, _loose = discover_children(cpath, mode)
        seen_names = set()
        for p in cands:
            name = os.path.basename(p)
            seen_names.add(name)
            locked = mode == "dir" and is_locked(p)
            cid = None
            if mode == "dir" and not locked:
                try:
                    cid = open(os.path.join(p, ID_MARKER)).read().strip()
                except OSError:
                    cid = None
                if cid is not None and not _is_uuid(cid):   # B16: a marker is trusted only if it is a container id
                    rep["skipped"].append({"path": p, "why": "the .hotswap-id marker does not hold a container id"})
                    cid = None
            man = by_id.get(cid) if cid else None
            if man is None and (locked or cid is None):
                man = mans_by_name.get(name)                      # D19: locked or marker-less: match by name
                cid = man["container_id"] if man else cid
            if cid in known_ids:
                rep["already_known"].append(name)
                continue
            if man is None:
                rep["new_local"].append(name)                      # never synced: the normal scan registers it
                if cid and apply and col is not None:
                    self._insert(cid, name, p, col, None, locked, mode)
                continue
            info = self._insert(cid, name, p, col, man, locked, mode, apply=apply)
            rep["containers"].append(info)
        for name, man in mans_by_name.items():
            if name in seen_names or man["container_id"] in known_ids:
                continue
            if man.get("kind") == "file":                          # an offloaded file container has no local trace
                p = os.path.join(cpath, name)
                info = self._insert(man["container_id"], name, p, col, man, False, "file", apply=apply)
                rep["containers"].append(info)

    def _insert(self, cid, name, path, col, man, locked, mode, *, apply=True) -> dict:
        ctx = self.ctx
        kind = "file" if mode == "file" else "dir"
        now = ctx.clock.now()
        files = []                                                 # (rel, state, stat-ish dict)
        state = "LOCAL"
        if man is not None:
            present = {}
            if kind == "dir" and not locked and os.path.isdir(path):
                for m in man["files"]:
                    fp = os.path.join(path, m["path"])
                    if m["type"] == "symlink":
                        ok = os.path.islink(fp) and os.readlink(fp) == m.get("target")
                        present[m["path"]] = ("SYNCED" if ok else "EVICTED", None)
                        continue
                    try:
                        stt = os.lstat(fp)
                    except OSError:
                        present[m["path"]] = ("EVICTED", None)
                        continue
                    same = stt.st_size == m["size"] and md5_file(fp) == m["md5"]
                    present[m["path"]] = ("SYNCED" if same else "DIRTY", stt)
            elif kind == "file" and os.path.isfile(path):
                m = man["files"][0]
                stt = os.lstat(path)
                same = stt.st_size == m["size"] and md5_file(path) == m["md5"]
                present[m["path"]] = ("SYNCED" if same else "DIRTY", stt)
            for m in man["files"]:
                s, stt = present.get(m["path"], ("EVICTED", None))
                files.append((m, s, stt))
            states = {s for _m, s, _t in files}
            if files and states == {"EVICTED"}:
                state = "OFFLOADED"
            elif "EVICTED" in states:
                state = "PARTIAL"
        info = {"id": cid, "name": name, "path": path, "state": state, "files": len(files),
                "drive_path": man["_drive_path"] if man else None}
        if not apply or col is None:
            return info
        st = None
        try:
            st = os.lstat(path)
        except OSError:
            pass
        saved = (man or {}).get("root_mode") or 0o755
        with ctx.db.tx():
            ctx.db.exec(
                "INSERT INTO containers(id,collection_id,name,path,kind,inode,dev,drive_path,state,locked,saved_mode,"
                "registered_at,last_change_seen,generation,manifest_gen) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (cid, col["id"], name, path, kind, st.st_ino if st else None, st.st_dev if st else None,
                 man["_drive_path"] if man else f"{col['name']}/{name}--{cid[:8]}", state, int(bool(locked)),
                 saved if locked else None, now, now,
                 (man or {}).get("generation", 0), (man or {}).get("generation", 0)))
            for m, s, stt in files:
                ctx.db.exec(
                    "INSERT INTO files(container_id,rel,type,size,mtime_ns,inode,mode,local_md5,drive_md5,link_target,state,"
                    "verified_at,xattrs,sparse) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (cid, m["path"], m["type"], m["size"], stt.st_mtime_ns if stt else m["mtime_ns"],
                     stt.st_ino if stt else 0, m["mode"], m["md5"] if s == "SYNCED" else None, m["md5"], m.get("target"), s,
                     now if s == "SYNCED" else None,
                     json.dumps(m["xattrs"], sort_keys=True) if m.get("xattrs") else None, int(bool(m.get("sparse")))))
            if man is not None and man.get("root_mtime_ns") is not None:
                ctx.db.update("containers", "id", cid, root_mtime_ns=man["root_mtime_ns"])
            if man is not None and man.get("dirs"):
                # Stage 2: folders, their modes, times and attributes as recorded; a locked container is never scanned,
                # and its next manifest is written from these
                ctx.db.update("containers", "id", cid, dirs_json=json.dumps(sorted(
                    [d["path"], d.get("mode") or 0o755, d.get("mtime_ns"),
                     json.dumps(d["xattrs"], sort_keys=True) if d.get("xattrs") else None] for d in man["dirs"])))
        if kind == "dir" and not locked and os.path.isdir(path):
            scan_container(ctx.db, ctx.journal, ctx.cfg, ctx.clock, ctx.row(cid))     # picks up files not in the manifest
            self.catalog.reconcile_pin(ctx.row(cid))
        ctx.journal.recompute_container_state(cid)
        info["state"] = ctx.row(cid)["state"]
        return info
