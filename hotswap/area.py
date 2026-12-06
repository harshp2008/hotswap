"""The area guards (DESIGN.md "The area must be the real area").

The daemon scans only if (1) the mount path is a mount point, (2) `.hotswap-area-id` exists and matches the
database (and the config's area_id when set), and (3) the filesystem UUID matches when `[area] uuid` is set.
Otherwise it enters AREA_UNMOUNTED: one notification, nothing else. The immutable-empty-mountpoint guard
(`chattr +i`) is done once by the human with sudo; the daemon only reports whether it can see the marker.

The daemon never writes `.hotswap-area-id` on its own. `init_area` exists for the test harness and the future
`hotswap setup-area`.
"""
from __future__ import annotations

import os
import subprocess
import uuid
from dataclasses import dataclass

MARKER = ".hotswap-area-id"
STAGE_DIR = ".hotswap-stage"


@dataclass
class AreaStatus:
    ok: bool
    reason: str = ""          # not_mounted | missing | no_marker | id_mismatch | uuid_mismatch | ""
    detail: str = ""
    area_id: str = ""

    def to_dict(self) -> dict:
        return {"ok": self.ok, "reason": self.reason, "detail": self.detail, "area_id": self.area_id}


def fs_uuid(path: str) -> str:
    try:
        r = subprocess.run(["findmnt", "-n", "-o", "UUID", "-T", path], capture_output=True, text=True, timeout=5)
        return r.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


class AreaGuard:
    def __init__(self, cfg, db, *, ismount_fn=os.path.ismount, uuid_fn=fs_uuid):
        self.cfg = cfg
        self.db = db
        self.ismount = ismount_fn
        self.uuid_fn = uuid_fn

    @property
    def mount(self) -> str:
        return self.cfg.area.mount

    def check(self) -> AreaStatus:
        m = self.mount
        if not os.path.isdir(m):
            return AreaStatus(False, "missing", f"{m} does not exist")
        if self.cfg.area.require_mountpoint and not self.ismount(m):
            return AreaStatus(False, "not_mounted", f"{m} is not a mount point (the partition is not mounted)")
        if self.cfg.area.require_mountpoint and self.cfg.area.uuid:
            got = self.uuid_fn(m)
            if got and got != self.cfg.area.uuid:
                return AreaStatus(False, "uuid_mismatch", f"filesystem UUID {got} != expected {self.cfg.area.uuid}")
        mk = os.path.join(m, MARKER)
        try:
            with open(mk, "r", encoding="utf-8") as fh:
                on_disk = fh.read().strip()
        except FileNotFoundError:
            return AreaStatus(False, "no_marker", f"{mk} is missing")
        except OSError as e:
            return AreaStatus(False, "no_marker", f"{mk} unreadable: {e}")
        known = self.db.get_meta("area_id")
        if known and known != on_disk:
            return AreaStatus(False, "id_mismatch", f"{MARKER} is {on_disk!r}, database expects {known!r}", on_disk)
        if self.cfg.area.area_id and self.cfg.area.area_id != on_disk:
            return AreaStatus(False, "id_mismatch", f"{MARKER} is {on_disk!r}, config expects {self.cfg.area.area_id!r}", on_disk)
        if not known:
            self.db.set_meta("area_id", on_disk)         # first start: adopt the identity that is on the area
        return AreaStatus(True, area_id=on_disk)


def init_area(mount: str, area_id: str | None = None) -> str:
    """Write the identity file into an (already mounted, empty) area. Refuses to overwrite a different id."""
    aid = area_id or uuid.uuid4().hex[:12]
    p = os.path.join(mount, MARKER)
    if os.path.exists(p):
        existing = open(p).read().strip()
        if existing != aid:
            raise FileExistsError(f"{p} already holds a different area id")
        return existing
    with open(p, "w", encoding="utf-8") as fh:
        fh.write(aid + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    return aid
