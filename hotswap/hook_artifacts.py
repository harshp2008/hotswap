"""The files hooks create outside a container (desktop entries, `~/.local/bin` links) and the adoption of
launchers an installer wrote.

Part of `HookManager` (see `hooks.py`).
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import stat
import time

from .errors import Refused
from .hook_desktop import KEY, render_desktop, parse_desktop, _add_keys, _strip_keys, _rewrite
from .hook_form import ON_OFFLOAD, _slug, _rel_ok, _text_ok
from .util import atomic_write


def _first_word(cmdline: str) -> str:
    try:
        parts = shlex.split(cmdline)
    except ValueError:
        parts = cmdline.split()
    return parts[0] if parts else ""


class Artifacts:
    """`HookManager`'s desktop entries, bin links and adopted launchers: create, record, take away."""

    # ---- artifacts: what the primitives create, and how they are taken away --------------------------------------------
    def _artifact(self, cid: str, kind: str, name: str):
        return self.ctx.db.one("SELECT * FROM hook_artifacts WHERE container_id=? AND kind=? AND name=?", (cid, kind, name))

    def _container(self, ref: str):
        return self.ctx.resolve(ref, managed=False)

    def _check_write_allowed(self, what: str) -> dict | None:
        if self.ctx.observe:
            raise Refused(f"observe mode is read-only: {what} writes outside the database", code="observe_mode")
        if not self.live:
            return {"dry_run": True, "message": f"{self.ctx.cfg.mode.mode}: {what} was only planned, nothing was written"}
        return None

    def desktop_entry_ensure(self, ref: str, name: str, exec_rel: str, *, icon: str | None = None, categories: str | None = None,
                             on_offload: str = "remove") -> dict:
        """Create or update a desktop entry for a program in a container."""
        ctx = self.ctx
        c = self._container(ref)
        _text_ok(name, "name")
        _rel_ok(exec_rel, "exec")
        if icon:
            _rel_ok(icon, "icon")
        if on_offload not in ON_OFFLOAD:
            raise Refused(f"on_offload must be one of {ON_OFFLOAD}", code="bad_request")
        planned = self._check_write_allowed(f"desktop entry '{name}'")
        if planned:
            return planned
        if c["state"] != "LOCAL" or c["locked"]:
            raise Refused(f"{c['name']} is not local: a launcher only exists while the container is local", code="not_local")
        cid = c["id"]
        spec = {"exec": exec_rel, "icon": icon, "categories": categories}
        path = os.path.join(self.paths.applications_dir, f"hotswap-{cid[:8]}-{_slug(name)}.desktop")
        art = self._artifact(cid, "desktop_entry", name)
        if art is not None and art["source"] == "adopted" and art["path"] != path:
            if any(x and os.path.lexists(x) for x in (art["path"], art["parked_path"])):
                # B41: one launcher per name, and the adopted one is it (it follows the container by itself, B27);
                # its record must not move to a generated file
                return {"path": art["path"], "state": art["state"], "adopted_kept": True}
        existing = None
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                existing = fh.read()
        except FileNotFoundError:
            pass
        if existing is not None and parse_desktop(existing).get(KEY) != cid:
            ctx.notice("desktop_entry_conflict", "info", f"{c['name']}: {path} exists and is not ours; it was left alone",
                       container_id=cid)
            raise Refused(f"{path} exists and was not made by hotswap; not overwritten", code="exists")
        edited = existing is not None and parse_desktop(existing).get("X-Hotswap-Edited", "").lower() == "true"
        if not edited:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            hs = shutil.which("hotswap") or "hotswap"
            atomic_write(path, render_desktop(cid, name, spec, c["path"], hotswap_bin=hs).encode("utf-8"))
            if art is not None and art["parked_path"] and os.path.lexists(art["parked_path"]):
                os.unlink(art["parked_path"])                           # the parked copy is stale now (B26)
        ctx.db.exec("INSERT INTO hook_artifacts(container_id,kind,name,path,spec_json,on_offload,source,state,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(container_id,kind,name) DO UPDATE SET path=excluded.path, "
                    "spec_json=excluded.spec_json, on_offload=excluded.on_offload, source=excluded.source, "
                    "state='present', parked_path=NULL",
                    (cid, "desktop_entry", name, path, json.dumps(spec), on_offload, "script", "present", ctx.clock.now()))
        return {"path": path, "state": "present", "edited_kept": edited}

    def desktop_entry_remove(self, ref: str, name: str | None = None, *, reason: str = "offload", final: bool = False) -> dict:
        """Remove (or park) the container's desktop entries."""
        c = self._container(ref)
        planned = self._check_write_allowed("removing a desktop entry")
        if planned:
            return planned
        arts = self.ctx.db.q("SELECT * FROM hook_artifacts WHERE container_id=? AND kind='desktop_entry'"
                             + (" AND name=?" if name else ""), (c["id"], name) if name else (c["id"],))
        done = []
        for a in arts:
            done.append(self._leave(c, a, final=final or reason == "unregister"))
        return {"entries": done}

    def _leave(self, c, a, *, final: bool) -> dict:
        """The container is going away (or hooks are off): act on the entry by its on_offload policy."""
        ctx = self.ctx
        if final and a["source"] == "adopted":
            return self._unadopt(c, a)
        path = a["path"]
        text = None
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except FileNotFoundError:
            pass
        ours = text is not None and parse_desktop(text).get(KEY) == c["id"]
        policy = a["on_offload"]
        if a["source"] == "adopted":
            policy = "park"                                  # D38: whatever is stored, an installer's file is never deleted
        if final:
            for p in (path, a["parked_path"]):
                if p and (p != path or ours) and os.path.lexists(p):
                    os.unlink(p)
            ctx.db.exec("DELETE FROM hook_artifacts WHERE id=?", (a["id"],))
            return {"name": a["name"], "state": "deleted"}
        if text is not None and not ours:
            ctx.db.update("hook_artifacts", "id", a["id"], state="removed")          # someone replaced it: not ours to touch
            return {"name": a["name"], "state": "left_alone"}
        edited = text is not None and parse_desktop(text).get("X-Hotswap-Edited", "").lower() == "true"
        if edited and policy == "remove":
            policy = "park"                                                           # never silently delete a hand edit
        if policy == "park":
            if text is not None:
                pdir = os.path.join(self.paths.parked_dir, c["id"])
                os.makedirs(pdir, mode=0o700, exist_ok=True)
                dest = os.path.join(pdir, os.path.basename(path))
                shutil.move(path, dest)
                ctx.db.update("hook_artifacts", "id", a["id"], state="parked", parked_path=dest)
            return {"name": a["name"], "state": "parked"}
        if policy == "restore_on_launch":
            if text is not None:
                spec = json.loads(a["spec_json"] or "{}")
                if a["source"] == "adopted":
                    ctx.db.update("hook_artifacts", "id", a["id"], state="removed")   # cannot rewrite a foreign Exec: park instead
                    pdir = os.path.join(self.paths.parked_dir, c["id"])
                    os.makedirs(pdir, mode=0o700, exist_ok=True)
                    dest = os.path.join(pdir, os.path.basename(path))
                    shutil.move(path, dest)
                    ctx.db.update("hook_artifacts", "id", a["id"], state="parked", parked_path=dest)
                    return {"name": a["name"], "state": "parked"}
                hs = shutil.which("hotswap") or "hotswap"
                atomic_write(path, render_desktop(c["id"], a["name"], spec, c["path"], lazy=True, hotswap_bin=hs).encode())
            ctx.db.update("hook_artifacts", "id", a["id"], state="lazy")
            return {"name": a["name"], "state": "lazy"}
        if text is not None:
            os.unlink(path)
        ctx.db.update("hook_artifacts", "id", a["id"], state="removed")
        return {"name": a["name"], "state": "removed"}

    def _unadopt(self, c, a) -> dict:
        """D35: the container is unregistered. Give the adopted launcher back: where it was, as it was, without the
        hotswap keys. Nothing is removed; if another file has taken its place, the parked copy stays where it is."""
        ctx = self.ctx
        path, parked = a["path"], a["parked_path"]
        if parked and os.path.lexists(parked) and not os.path.lexists(path):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            shutil.move(parked, path)
        for p in (path, parked):
            try:
                if not p or not stat.S_ISREG(os.lstat(p).st_mode):
                    continue
                with open(p, "rb") as fh:
                    data = fh.read()
                if parse_desktop(data.decode("utf-8", "replace")).get(KEY) == c["id"]:
                    _rewrite(p, _strip_keys(data), stat.S_IMODE(os.lstat(p).st_mode))
            except FileNotFoundError:
                continue
        if parked and os.path.lexists(parked):
            ctx.notice("launcher_left_parked", "info", f"{c['name']}: {path} is taken by another file, so the launcher "
                       f"you had adopted stays at {parked}", container_id=c["id"])
        ctx.db.exec("DELETE FROM hook_artifacts WHERE id=?", (a["id"],))
        ctx.db.exec("DELETE FROM hook_offers WHERE path=?", (path,))          # it may be offered again later
        return {"name": a["name"], "state": "unadopted"}

    def bin_link_ensure(self, ref: str, name: str, target_rel: str) -> dict:
        """Create or update a `~/.local/bin` link to a program in a container."""
        ctx = self.ctx
        c = self._container(ref)
        _text_ok(name, "name")
        if "/" in name or name.startswith("."):
            raise Refused("a link name is a plain file name", code="bad_request")
        _rel_ok(target_rel, "target")
        planned = self._check_write_allowed(f"bin link '{name}'")
        if planned:
            return planned
        if c["state"] != "LOCAL" or c["locked"]:
            raise Refused(f"{c['name']} is not local: a link only exists while the container is local", code="not_local")
        target = os.path.join(c["path"], target_rel)
        link = os.path.join(self.paths.bin_dir, name)
        os.makedirs(self.paths.bin_dir, exist_ok=True)
        if os.path.islink(link) and os.readlink(link) == target:
            pass
        elif os.path.lexists(link):
            ctx.notice("bin_link_conflict", "info", f"{c['name']}: {link} exists and is not ours; it was left alone", container_id=c["id"])
            raise Refused(f"{link} exists; hotswap never replaces a file it did not create", code="exists")
        else:
            os.symlink(target, link)
        ctx.db.exec("INSERT INTO hook_artifacts(container_id,kind,name,path,spec_json,on_offload,source,state,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(container_id,kind,name) DO UPDATE SET path=excluded.path, "
                    "spec_json=excluded.spec_json, state='present'",
                    (c["id"], "bin_link", name, link, json.dumps({"target": target}), "remove", "script", "present", ctx.clock.now()))
        return {"path": link, "target": target, "state": "present"}

    def bin_link_remove(self, ref: str, name: str | None = None, *, reason: str = "offload") -> dict:
        """Remove the container's bin links."""
        c = self._container(ref)
        planned = self._check_write_allowed("removing a bin link")
        if planned:
            return planned
        arts = self.ctx.db.q("SELECT * FROM hook_artifacts WHERE container_id=? AND kind='bin_link'"
                             + (" AND name=?" if name else ""), (c["id"], name) if name else (c["id"],))
        done = []
        for a in arts:
            target = json.loads(a["spec_json"] or "{}").get("target")
            gone = "absent"
            if os.path.islink(a["path"]):
                if os.readlink(a["path"]) == target:
                    os.unlink(a["path"])
                    gone = "removed"
                else:
                    gone = "left_alone"                         # a link that is no longer ours is never touched
            if reason == "unregister":
                self.ctx.db.exec("DELETE FROM hook_artifacts WHERE id=?", (a["id"],))
            else:
                self.ctx.db.update("hook_artifacts", "id", a["id"], state="removed")
            done.append({"name": a["name"], "state": gone})
        return {"links": done}

    def enforce_by_record(self, c, reason: str) -> None:
        """Safety net after an offboard (or when hooks are disabled): whatever the script did or forgot, no recorded
        launcher or link may point at a container that is not local. Uses only the database record."""
        if c is None or not self.live:
            return
        for a in self.ctx.db.q("SELECT * FROM hook_artifacts WHERE container_id=?", (c["id"],)):
            try:
                if a["kind"] == "desktop_entry" and a["state"] == "present":
                    if reason == "unregister" and a["source"] == "adopted":
                        continue                              # D35: not parked or removed on the way out
                    self._leave(c, a, final=False)
                elif a["kind"] == "bin_link" and a["state"] == "present":
                    self.bin_link_remove(c["id"], a["name"], reason=reason)
            except OSError as e:
                self.ctx.notice("hook_failed", "info", f"{c['name']}: could not remove {a['path']}: {e}", container_id=c["id"])

    def remove_all_artifacts(self, cid: str) -> None:
        """Remove everything recorded for a container (live mode only)."""
        c = self.ctx.db.one("SELECT * FROM containers WHERE id=?", (cid,))
        if c is None or not self.live:
            return
        for a in self.ctx.db.q("SELECT * FROM hook_artifacts WHERE container_id=?", (cid,)):
            try:
                if a["kind"] == "desktop_entry":
                    self._leave(c, a, final=True)
                else:
                    self.bin_link_remove(cid, a["name"], reason="unregister")
            except OSError:
                pass

    # ---- adoption of launchers an installer wrote ------------------------------------------------------------------------
    def _points_into(self, entry: dict, root: str) -> bool:
        for key in ("Exec", "TryExec", "Path", "Icon"):
            v = entry.get(key, "")
            w = _first_word(v) if key in ("Exec", "TryExec") else v
            if w and (w == root or w.startswith(root + os.sep)):
                return True
        return False

    def watch(self, *, force: bool = False) -> dict:
        """Poll the applications folder: queue an offer for a NEW launcher that points into a container (never auto-
        registered), and warn about launchers that point into a container that is not local."""
        ctx = self.ctx
        out = {"offered": [], "dangling": []}
        now = time.time()
        if not force and now - self._last_watch < 20:
            return out
        self._last_watch = now
        d = self.paths.applications_dir
        try:
            names = sorted(n for n in os.listdir(d) if n.endswith(".desktop"))
        except OSError:
            return out
        conts = [(c["id"], c["name"], c["path"], c["state"], c["locked"]) for c in ctx.db.q("SELECT * FROM containers WHERE managed=1")]
        for n in names:
            p = os.path.join(d, n)
            try:
                st = os.lstat(p)
                if not stat.S_ISREG(st.st_mode):
                    continue
                with open(p, "r", encoding="utf-8", errors="replace") as fh:
                    entry = parse_desktop(fh.read(65536))
            except OSError:
                continue
            if KEY in entry:
                continue
            for cid, cname, cpath, state, locked in conts:
                if not self._points_into(entry, cpath):
                    continue
                if state != "LOCAL" or locked:
                    ctx.notice("dangling_desktop_entry", "info", f"{n} starts something inside {cname}, which is not local; "
                               "launching it will fail", container_id=cid, data={"file": p})
                    out["dangling"].append(p)
                off = ctx.db.one("SELECT * FROM hook_offers WHERE path=?", (p,))
                if off is None or (off["state"] == "offered" and off["mtime"] != st.st_mtime):
                    ctx.db.exec("INSERT INTO hook_offers(path,container_id,state,first_seen,mtime) VALUES(?,?,'offered',?,?) "
                                "ON CONFLICT(path) DO UPDATE SET mtime=excluded.mtime", (p, cid, ctx.clock.now(), st.st_mtime))
                    ctx.notice("desktop_adopt_offer", "info", f"new launcher {n} starts something inside {cname}. Adopt it so it "
                               f"follows the container: hotswap hook adopt {p}", container_id=cid,
                               data={"file": p, "name": entry.get("Name", n)})
                    out["offered"].append(p)
                break
        return out

    def offers(self) -> list:
        """Launchers an installer wrote into a container's programs, waiting for a decision."""
        return [dict(r) for r in self.ctx.db.q("SELECT path,container_id,state,first_seen FROM hook_offers ORDER BY first_seen")]

    def adopt(self, file: str, *, on_offload: str = "park", who: str = "user") -> dict:
        """Take over such a launcher: it is parked while the container is offloaded."""
        ctx = self.ctx
        planned = self._check_write_allowed("adopting a launcher")
        if planned:
            return planned
        if on_offload != "park":                             # D38
            raise Refused("an adopted launcher can only be parked: only park is allowed because an installer's file "
                          "cannot be regenerated once it is deleted", code="bad_request")
        p = os.path.abspath(file)
        if os.path.dirname(p) != os.path.abspath(self.paths.applications_dir) or not p.endswith(".desktop"):
            raise Refused("only a .desktop file in the applications folder can be adopted", code="bad_request")
        st = os.lstat(p)
        if not stat.S_ISREG(st.st_mode):
            raise Refused("only a regular file can be adopted (not a symlink)", code="bad_request")
        with open(p, "rb") as fh:
            data = fh.read()
        entry = parse_desktop(data.decode("utf-8", "replace"))
        if KEY in entry:
            raise Refused("that launcher is already managed", code="already_adopted")
        cont = next((c for c in ctx.db.q("SELECT * FROM containers WHERE managed=1") if self._points_into(entry, c["path"])), None)
        if cont is None:
            raise Refused("that launcher does not point into a registered container", code="not_found")
        _rewrite(p, _add_keys(data, [f"{KEY}={cont['id']}", "X-Hotswap-Adopted=true"]), stat.S_IMODE(st.st_mode))
        name = entry.get("Name", os.path.basename(p))
        other = self._artifact(cont["id"], "desktop_entry", name)
        if other is not None and other["path"] != p:
            name = f"{name} ({os.path.basename(p)})"          # B41: its own record; the other one keeps its file
        ctx.db.exec("INSERT INTO hook_artifacts(container_id,kind,name,path,spec_json,on_offload,source,state,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(container_id,kind,name) DO UPDATE SET path=excluded.path, "
                    "on_offload=excluded.on_offload, source='adopted', state='present'",
                    (cont["id"], "desktop_entry", name, p, "{}", on_offload, "adopted", "present", ctx.clock.now()))
        ctx.db.exec("UPDATE hook_offers SET state='adopted' WHERE path=?", (p,))
        ctx.clear_notice("desktop_adopt_offer", cont["id"])
        ctx.oplog.record(who, "hook", f"adopted launcher {os.path.basename(p)} into {cont['name']} ({on_offload} on offload)",
                         container_id=cont["id"])
        if cont["state"] != "LOCAL" or cont["locked"]:
            self._leave(cont, ctx.db.one("SELECT * FROM hook_artifacts WHERE container_id=? AND name=?", (cont["id"], name)),
                        final=False)
        return {"container": cont["name"], "name": name, "on_offload": on_offload}

    def dismiss(self, file: str) -> dict:
        """Do not offer this launcher again."""
        self.ctx.db.exec("UPDATE hook_offers SET state='dismissed' WHERE path=?", (os.path.abspath(file),))
        return {"dismissed": os.path.abspath(file)}
