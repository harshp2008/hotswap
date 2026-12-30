"""Test harness: a throwaway area + fake Drive + service, all under the sandbox directory.

Nothing here can reach outside `sandbox_root()`: `Env.__init__` asserts that every path it hands to the
daemon lives below it. The real partition (/mnt/hotswap) is never referenced.
"""
from __future__ import annotations

import os
import random
import tempfile
import time

from hotswap import golive
from hotswap.area import init_area
from hotswap.config import build, resolve_paths
from hotswap.lock import Handle
from hotswap.service import Service
from hotswap.util import FakeClock
from tests.conftest import sandbox_root
from tests.harness.fakedrive import FakeDrive

MB = 1 << 20
GB = 1 << 30
REAL_AREA = "/mnt/hotswap"


class FakeSpace:
    """statvfs stand-in for a small fake partition: capacity minus the bytes the database says are on it.
    (A locked 0000 folder cannot be walked, so the DB is the ledger; staging files are counted from disk.)"""

    def __init__(self, capacity: int, stage: str):
        self.capacity = capacity
        self.stage = stage
        self.db = None
        self.extra = 0                       # tests may reserve space (a game installer eating the disk)

    def __call__(self, mount: str):
        used = self.extra
        if self.db is not None:
            used += int(self.db.scalar("SELECT COALESCE(SUM(size),0) FROM files WHERE state IN ('NEW','DIRTY','SYNCED','EVICTING','UNVERIFIED')", (), 0))
            used += int(self.db.scalar("SELECT COALESCE(SUM(disp_bytes),0) FROM containers", (), 0))
        if os.path.isdir(self.stage):
            for dp, _d, fs in os.walk(self.stage):
                for f in fs:
                    try:
                        used += os.path.getsize(os.path.join(dp, f))
                    except OSError:
                        pass
        return self.capacity, max(0, self.capacity - used)


class FakeHandles:
    """Pretend processes: each entry is a Handle. The daemon asks `handles_fn(root)`."""

    def __init__(self):
        self.items: list[Handle] = []

    def __call__(self, root: str):
        root = os.path.realpath(root)
        return [h for h in self.items if h.target == root or h.target.startswith(root + os.sep) or root.startswith(h.target + os.sep) and False]

    def open(self, path: str, pid: int = 4242, kind: str = "fd") -> Handle:
        """Pretend a process has `path` open."""
        h = Handle(pid, kind, os.path.realpath(path) if os.path.exists(path) else path)
        self.items.append(h)
        return h

    def clear(self) -> None:
        """Close every pretend handle."""
        self.items.clear()


class Env:
    """A whole hotswap installation on a fake area and a fake Drive, inside the sandbox."""
    def __init__(self, *, live: bool = True, capacity_mb: int = 64, cfg: dict | None = None, area_id: str = "testarea1",
                 name: str = "t", strict_drive: bool = True, root: str | None = None):
        base = sandbox_root()
        if root is None:
            self.root = tempfile.mkdtemp(prefix=f"{name[:6]}-", dir=base)
        else:
            self.root = root                              # re-opening an existing throwaway tree (crash tests)
        assert os.path.realpath(self.root).startswith(os.path.realpath(base))
        self._kw = dict(live=live, capacity_mb=capacity_mb, cfg=cfg, area_id=area_id, name=name, strict_drive=strict_drive)
        self.area = os.path.join(self.root, "area")
        self.drive_dir = os.path.join(self.root, "drive")
        self.state = os.path.join(self.root, "st")
        os.makedirs(self.area, exist_ok=True)
        os.makedirs(self.state, exist_ok=True)
        assert os.path.realpath(self.area) != REAL_AREA and not os.path.realpath(self.area).startswith(REAL_AREA + "/")
        self.area_id = init_area(self.area, area_id)
        self.capacity = capacity_mb * MB
        gbs = self.capacity / GB
        base_cfg = {
            "area": {"mount": self.area, "size_gb": gbs, "drive_remote": "fake:HotSwap", "require_mountpoint": False},
            "mode": {"mode": "live" if live else "dry-run"},
            "eviction": {"idle_days": 30, "low_free_gb": gbs * 0.125, "target_free_gb": gbs * 0.25,
                         "max_txn_gb": gbs * 0.6, "max_container_gb": gbs * 0.6},
            # recent_change_minutes 10: the old meaning of "wait 11 minutes" for tests written before Stage 4;
            # tests of the 6 h window set it themselves
            "activity": {"settle_minutes": 10, "recent_change_minutes": 10},
            "restore": {"reserve_extra_gb": 0.0},
            "paths": {"db": os.path.join(self.state, "state.db"), "state_dir": os.path.join(self.state, "plans-etc"),
                      "cache_dir": os.path.join(self.state, "cache"), "socket": os.path.join(self.root, "s.sock"),
                      "lock_file": os.path.join(self.root, "d.lock")},
        }
        for sec, vals in (cfg or {}).items():
            base_cfg.setdefault(sec, {}).update(vals)
        self.cfg = build(base_cfg, live_allowed=True)
        self.paths = resolve_paths(self.cfg)
        self.fd = FakeDrive(self.drive_dir, strict=strict_drive)
        saved = self._saved_clock()                       # the same boot as the process that saved it
        self.clock = FakeClock(saved.get("clock") or time.time(), up=saved.get("up", 1000.0), boot=saved.get("boot", 1))
        self.space = FakeSpace(self.capacity, os.path.join(self.area, ".hotswap-stage"))
        self.handles = FakeHandles()
        self.mounted = True
        self._rnd = random.Random(1234)
        self.svc = self._new_service()

    # ---- re-opening from another process ------------------------------------------------------------------------
    def save_meta(self) -> None:
        """Persist what a child process needs to rebuild this Env: constructor args and the fake clock."""
        import json
        with open(os.path.join(self.root, "env.json"), "w") as fh:
            json.dump({"kw": self._kw, "clock": self.clock.now(), "up": self.clock.up, "boot": self.clock.boot}, fh)

    def _saved_clock(self) -> dict:
        import json
        try:
            with open(os.path.join(self.root, "env.json")) as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return {}

    @classmethod
    def open(cls, root: str) -> "Env":
        """Reopen an environment another process made."""
        import json
        with open(os.path.join(root, "env.json")) as fh:
            kw = json.load(fh)["kw"]
        return cls(root=root, **kw)

    # ---- service lifecycle ------------------------------------------------------------------------------------
    def _new_service(self, cfg=None) -> Service:
        base = getattr(self.fd, "base", None)             # a test that swapped the remote: the config names it, as in production
        if base and base != self.cfg.area.drive_remote.rstrip("/"):
            self.cfg = self.cfg.with_changes(area={"drive_remote": base})
            cfg = cfg.with_changes(area={"drive_remote": base}) if cfg else None
        svc = Service(cfg or self.cfg, self.paths, self.fd, clock=self.clock, space_fn=self.space,
                      handles_fn=self.handles, ismount_fn=lambda p: self.mounted, config_path=None)
        if self.cfg.mode.mode == "live":
            svc.db.set_json(golive.RECORD_KEY, golive.make_record(cfg or self.cfg, self.clock.now()))
        self.space.db = svc.db
        return svc

    def restart(self, cfg=None):
        """A new daemon process on the same state/area/Drive (after a crash or a stop)."""
        try:
            self.svc.close()
        except Exception:
            pass
        self.svc = self._new_service(cfg)
        return self.svc

    def lose_database(self):
        """The state database is gone (reinstall); the area and Drive survive. A fresh daemon starts empty."""
        try:
            self.svc.close()
        except Exception:
            pass
        for f in os.listdir(self.state):
            full = os.path.join(self.state, f)
            if os.path.isfile(full):
                os.unlink(full)
        import shutil
        shutil.rmtree(os.path.join(self.state, "plans-etc"), ignore_errors=True)
        self.svc = self._new_service()
        return self.svc

    def start(self):
        """Run recovery, as the daemon does at start."""
        return self.svc.start()

    # ---- building data -----------------------------------------------------------------------------------------
    def data(self, n: int) -> bytes:
        """Reproducible random bytes."""
        return self._rnd.randbytes(n)

    def add_collection(self, name: str, mode: str = "dir") -> str:
        """Make and register a collection folder."""
        p = os.path.join(self.area, name)
        os.makedirs(p, exist_ok=True)
        self.svc.handle("register", {"path": p, "kind": "collection", "mode": mode})
        return p

    def write_tree(self, root: str, files: dict, age_days: float = 0.0) -> None:
        """files: rel -> bytes | int (size of random data) | ('link', target)"""
        now = self.clock.now()
        for rel, v in files.items():
            p = os.path.join(root, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            if isinstance(v, tuple) and v[0] == "link":
                os.symlink(v[1], p)
                continue
            b = self.data(v) if isinstance(v, int) else v
            with open(p, "wb") as fh:
                fh.write(b)
            t = now - age_days * 86400
            os.utime(p, (t, t))

    def make(self, collection: str, name: str, files: dict, *, idle: float = 40, sync: bool = True, register: bool = True) -> dict:
        """Create a container folder with files whose mtime is `idle` days old, register it, optionally sync it."""
        root = os.path.join(self.area, collection, name)
        os.makedirs(root, exist_ok=True)
        self.write_tree(root, files, idle)
        if not register:
            return {"path": root}
        col = self.svc.db.one("SELECT * FROM collections WHERE name=?", (collection,))
        if col is None:
            self.add_collection(collection)
        res = self.svc.handle("register", {"path": root})
        cid = res["container"]["id"]
        back = self.clock.now() - idle * 86400
        self.svc.db.update("containers", "id", cid, registered_at=back, last_change_seen=back - 3600)
        marker = os.path.join(root, ".hotswap-id")
        os.utime(marker, (back, back))                  # the marker is a file too: do not make it look fresh
        self.svc.handle("scan", {})
        if sync:
            self.sync(cid)
        return {"id": cid, "path": root, "name": name}

    def sync(self, ref: str | None = None) -> dict:
        """Let changed files settle, then sync."""
        self.svc.db.exec("UPDATE containers SET last_change_seen = last_change_seen - 3600 WHERE last_change_seen IS NOT NULL")
        self.clock.advance(minutes=11)
        return self.svc.handle("sync", {"container": ref, "force": True}) if ref else self.svc.handle("sync", {"force": True})

    def container(self, ref: str) -> dict:
        """The container as the API reports it."""
        return self.svc.ctx.container_dict(self.svc.ctx.resolve(ref))

    def files(self, ref: str) -> dict:
        """{path: state} of a container's files."""
        c = self.svc.ctx.resolve(ref)
        return {r["rel"]: r["state"] for r in self.svc.ctx.file_rows(c["id"])}

    def offload(self, ref: str, **kw) -> dict:
        """Offload by command and wait."""
        return self.svc.handle("offload", {"container": ref, "force": True, "wait": 60, **kw})

    def restore(self, ref: str, **kw) -> dict:
        """Restore by command and wait."""
        return self.svc.handle("restore", {"container": ref, "wait": 60, **kw})

    def snapshot_tree(self, root: str) -> dict:
        """Every file and symlink under a folder with its content, to compare before and after."""
        out = {}
        for dp, dn, fs in os.walk(root):
            for f in fs:
                p = os.path.join(dp, f)
                rel = os.path.relpath(p, root)
                if os.path.islink(p):
                    out[rel] = ("link", os.readlink(p))
                else:
                    with open(p, "rb") as fh:
                        out[rel] = fh.read()
        return out
