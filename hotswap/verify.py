"""`hotswap verify`: a read-only integrity check of one container (or all of them).

Every local file is re-hashed (MD5) and compared with the hash the database recorded, and with the live Drive listing
and the Drive manifest. Per file it reports OK, MISMATCH, MISSING or EXTRA (and PENDING for files that are simply not
uploaded yet, DELETED for your own deletions still in their grace period, PENDING_REPAIR for the scratch object of a
manifest write that was interrupted and is still open in the journal, D76). Nothing is written: no database row, no Drive
object, no file. The one thing it does to the area is the daemon's usual read window on a locked container: the root
is opened (0700) for the length of one listing or one file and closed again (0000) in a `finally`.

It runs as a job on the worker, so it never overlaps an offload, a restore or a sync of the same container.
"""
from __future__ import annotations

import os
import stat

from .errors import DuplicateName, Offline, RemoteError
from .lock import is_locked, window
from .rclone import SCRATCH_SUFFIX
from .safepath import UnsafePath, lstat_at, md5_at, open_dir, split_rel
from .sync import MANIFEST, manifest_rel

WRONG = ("MISMATCH", "MISSING", "EXTRA", "UNREADABLE")
SCRATCH = MANIFEST + SCRATCH_SUFFIX       # the manifest's reserved scratch name, at the root of the container's folder
LOCAL_STATES = ("SYNCED", "EVICTING", "UNVERIFIED", "NEW", "DIRTY")


class _Null:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _local_read(c, rel: str, *, want_link: bool):
    """('absent'|'file'|'symlink'|'other'|'unsafe'|'error', md5-or-target-or-message). Never follows a symlink."""
    is_dir = c["kind"] == "dir"
    base, rel2 = (c["path"], rel) if is_dir else (os.path.dirname(c["path"]), os.path.basename(c["path"]))
    with window(c["path"]) if is_dir and is_locked(c["path"]) else _Null():
        try:
            parts = split_rel(rel2)
            pfd = open_dir(base, parts[:-1])
        except FileNotFoundError:
            return "absent", None
        except UnsafePath:
            return "unsafe", "a folder on the path is a symlink or not a folder"
        except OSError as e:
            return "error", e.strerror or str(e)
        try:
            try:
                st = lstat_at(pfd, parts[-1])
            except FileNotFoundError:
                return "absent", None
            if stat.S_ISLNK(st.st_mode):
                return "symlink", os.readlink(parts[-1], dir_fd=pfd)
            if not stat.S_ISREG(st.st_mode):
                return "other", None
            if want_link:
                return "file", None
            return "file", md5_at(pfd, parts[-1])[0]
        except OSError as e:
            return "error", e.strerror or str(e)
        finally:
            os.close(pfd)


def verify_container(ctx, c) -> dict:
    """The report for one container. Reads only."""
    cid = c["id"]
    out: list[dict] = []

    def add(rel, status, where, detail=""):
        out.append({"path": rel, "status": status, "where": where, "detail": detail})

    rows = {r["rel"]: r for r in ctx.db.q("SELECT * FROM files WHERE container_id=? ORDER BY rel", (cid,))}
    # ---- Drive: live listing and manifest
    live: dict = {}
    drive_error = None
    try:
        for e in ctx.store.lsjson(c["drive_path"], recursive=True):
            if e.is_dir:
                continue
            if e.path in live:
                add(e.path, "MISMATCH", "drive", "duplicate names on Drive")
            live[e.path] = e
    except DuplicateName as e:
        drive_error = f"duplicate names on Drive: {e}"
    except (RemoteError, Offline) as e:
        drive_error = f"Drive listing failed: {e}"
    man_files: dict = {}
    man_error = None
    try:
        man = ctx.store.read_json(manifest_rel(c["drive_path"]))
        man_files = {m["path"]: m for m in man.get("files", [])}
        if man.get("container_id") != cid:
            man_error = "the manifest on Drive belongs to another container"
    except (RemoteError, Offline, ValueError) as e:
        man_error = f"manifest unreadable: {e}"
    # ---- local: what is on disk (a walk inside the read window when locked)
    local_extra: list = []
    problems: list = []
    if c["kind"] == "dir" and os.path.isdir(c["path"]):
        from .scan import read_local_cfg, walk_container
        with window(c["path"]) if is_locked(c["path"]) else _Null():
            lc = read_local_cfg(c["path"], ctx.cfg.eviction.idle_days)
            w = walk_container(c["path"], lc, count_problems=False)
        for kind, items in w.problems.items():
            if kind in ("bad_name", "unreadable", "depth", "mountpoint", "special"):
                problems += [f"{kind}: {d}" for d in items]
        local_extra = [e.rel for e in w.files if e.rel not in rows]
    elif c["kind"] == "dir":
        problems.append("the container folder is missing")
    # ---- every recorded file
    for rel, r in rows.items():
        st = r["state"]
        is_link = r["type"] == "symlink"
        want = r["drive_md5"]
        kind, val = _local_read(c, rel, want_link=is_link)
        if kind in ("error", "unsafe"):
            add(rel, "UNREADABLE", "local", val or "")
            continue
        # Drive and manifest (regular files only: a symlink lives in the manifest alone)
        mf = man_files.get(rel)
        if is_link:
            if st in ("SYNCED", "EVICTING", "EVICTED") and mf is not None and mf.get("target") != r["link_target"]:
                add(rel, "MISMATCH", "manifest", "symlink target differs from the record")
                continue
        elif st not in ("NEW", "DIRTY", "USER_DELETED"):
            e = live.get(rel)
            if drive_error is None:
                if e is None:
                    add(rel, "MISSING", "drive", f"recorded {st}, no Drive object")
                    continue
                if e.md5 != want or e.size != r["size"]:
                    add(rel, "MISMATCH", "drive", f"Drive MD5 {e.md5} size {e.size}, recorded {want} size {r['size']}")
                    continue
            if man_error is None and c["generation"] <= (c["manifest_gen"] or 0):
                if mf is None:
                    add(rel, "MISSING", "manifest", "not listed in the Drive manifest")
                    continue
                if mf.get("md5") != want:
                    add(rel, "MISMATCH", "manifest", f"manifest MD5 {mf.get('md5')}, recorded {want}")
                    continue
        # local side
        if st in ("NEW", "DIRTY"):
            add(rel, "PENDING", "local", "not uploaded yet" + ("" if kind != "absent" else "; gone locally since"))
            continue
        if st == "USER_DELETED":
            add(rel, "DELETED", "local", "deleted by you; the Drive copy goes to history after the grace period")
            continue
        if st == "LOST":
            add(rel, "MISSING", "drive", "LOST: no good copy anywhere")
            continue
        if st in ("EVICTED", "RESTORING"):
            if kind == "absent":
                add(rel, "OK", "drive", "offloaded")
            elif is_link and kind == "symlink" and val == r["link_target"]:
                add(rel, "OK", "local", "symlink present")
            elif kind == "file" and not is_link and val == want:
                add(rel, "OK", "local", "offloaded, yet an identical copy is still on disk")
            else:
                add(rel, "EXTRA", "local", f"recorded offloaded, but a different {kind} is on disk")
            continue
        # SYNCED / EVICTING / UNVERIFIED: the local bytes must be the recorded ones
        if kind == "absent":
            add(rel, "MISSING", "local", f"recorded {st}, not on disk")
        elif is_link:
            if kind != "symlink" or val != r["link_target"]:
                add(rel, "MISMATCH", "local", f"recorded symlink to {r['link_target']!r}, found {kind} {val!r}")
            else:
                add(rel, "OK", "local")
        elif kind != "file":
            add(rel, "MISMATCH", "local", f"recorded a file, found {kind}")
        elif val != want:
            add(rel, "MISMATCH", "local", f"local MD5 {val}, recorded {want}" + (" (flagged UNVERIFIED)" if st == "UNVERIFIED" else ""))
        else:
            add(rel, "OK", "local" if drive_error else "local+drive",
                "flagged UNVERIFIED but reads back right now" if st == "UNVERIFIED" else "")
    for rel in local_extra:
        add(rel, "EXTRA", "local", "on disk, not in the database (a new file not scanned yet?)")
    if drive_error is None:
        for rel in sorted(set(live) - set(rows)):
            if rel == SCRATCH and ctx.store._open_manifest_replace(manifest_rel(c["drive_path"]), cid):     # D76, B81
                add(rel, "PENDING_REPAIR", "drive", "hotswap's own new manifest of this folder: writing it was interrupted, and "
                    "the daemon finishes that by itself")
            elif rel != MANIFEST:
                add(rel, "EXTRA", "drive", "on Drive, not in the database")
    for p in problems:
        add("", "UNREADABLE", "local", p)
    if drive_error:
        add("", "UNREADABLE", "drive", drive_error)
    if man_error and any(r["state"] not in ("NEW", "DIRTY") for r in rows.values()):
        add("", "MISSING", "manifest", man_error)
    counts: dict = {}
    for x in out:
        counts[x["status"]] = counts.get(x["status"], 0) + 1
    bad = [x for x in out if x["status"] in WRONG]
    return {"container": c["name"], "id": cid, "path": c["path"], "state": ctx.effective_state(c),
            "ok": not bad, "counts": counts, "problems": len(bad), "files": out}
