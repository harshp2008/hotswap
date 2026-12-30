"""The area guards (DESIGN.md "The area must be the real area").

The daemon scans only if (1) the mount path is a mount point, (2) `.hotswap-area-id` exists and matches the
database (and the config's area_id when set), and (3) the filesystem UUID matches when `[area] uuid` is set.
Otherwise it enters AREA_UNMOUNTED: one notification, nothing else. The immutable-empty-mountpoint guard
(`chattr +i`) is done once by the human with sudo; the daemon only reports whether it can see the marker.

The daemon never writes `.hotswap-area-id` on its own. `init_area` exists for the test harness; the human runs
`hotswap setup-area` (setup_plan / setup_apply below), which shows its plan and asks before writing anything.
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
    """Whether the storage area is there and is the one hotswap set up, and if not, why."""
    ok: bool
    reason: str = ""          # not_mounted | missing | no_marker | id_mismatch | uuid_mismatch | label_mismatch | ""
    detail: str = ""
    area_id: str = ""

    def to_dict(self) -> dict:
        """The status as an API reply."""
        return {"ok": self.ok, "reason": self.reason, "detail": self.detail, "area_id": self.area_id}


def _findmnt(column: str, path: str) -> str:
    try:
        r = subprocess.run(["findmnt", "-n", "-o", column, "-T", path], capture_output=True, text=True, timeout=5)
        return r.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def fs_uuid(path: str) -> str:
    """UUID of the filesystem at `path`."""
    return _findmnt("UUID", path)


def fs_label(path: str) -> str:
    """Label of the filesystem at `path`."""
    return _findmnt("LABEL", path)


class AreaGuard:
    """Says whether it is safe to work in the area: mounted, marked and the expected filesystem."""
    def __init__(self, cfg, db, *, ismount_fn=os.path.ismount, uuid_fn=fs_uuid, label_fn=fs_label):
        self.cfg = cfg
        self.db = db
        self.ismount = ismount_fn
        self.uuid_fn = uuid_fn
        self.label_fn = label_fn

    @property
    def mount(self) -> str:
        """The area's mount point, from the config."""
        return self.cfg.area.mount

    def check(self) -> AreaStatus:
        """Look at the area now."""
        m = self.mount
        if not os.path.isdir(m):
            return AreaStatus(False, "missing", f"{m} does not exist")
        if self.cfg.area.require_mountpoint and not self.ismount(m):
            return AreaStatus(False, "not_mounted", f"{m} is not a mount point (the partition is not mounted)")
        if self.cfg.area.require_mountpoint and self.cfg.area.uuid:
            got = self.uuid_fn(m)
            if got and got != self.cfg.area.uuid:
                return AreaStatus(False, "uuid_mismatch", f"filesystem UUID {got} != expected {self.cfg.area.uuid}")
        if self.cfg.area.require_mountpoint and self.cfg.area.label:
            got = self.label_fn(m)
            if got and got != self.cfg.area.label:
                return AreaStatus(False, "label_mismatch", f"filesystem label {got!r} != expected {self.cfg.area.label!r}")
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


# ---- hotswap setup-area ------------------------------------------------------------------------------------------------
SETUP_COLLECTIONS = (("Games", "dir"), ("Projects", "dir"), ("Files", "file"))


class SetupRefused(Exception):
    """`setup-area` will not adopt this folder or partition."""
    pass


def setup_plan(cfg, *, ismount_fn=os.path.ismount, uuid_fn=fs_uuid) -> list[tuple[str, str, str]]:
    """What `hotswap setup-area` would create in the real area: [(what, path, note)]. Nothing is written here.
    Refuses unless the configured mount is a real mount point (not a symlink), [area] area_id is set and valid, the
    filesystem UUID matches when [area] uuid is set, and any existing identity file holds the configured id."""
    m = cfg.area.mount
    aid = cfg.area.area_id
    if not aid:
        raise SetupRefused("[area] area_id is not set in the config: set it first, it is what the area will be called")
    if not all(ch.isalnum() or ch in "-_" for ch in aid) or len(aid) > 64:
        raise SetupRefused(f"[area] area_id {aid!r} may only hold letters, digits, '-' and '_' (at most 64)")
    if os.path.islink(m):
        raise SetupRefused(f"{m} is a symlink; give the real mount point")
    if not os.path.isdir(m):
        raise SetupRefused(f"{m} does not exist")
    if not ismount_fn(m):
        raise SetupRefused(f"{m} is not a mount point: mount the partition first (setup-area never writes to the "
                           "empty folder under it)")
    if cfg.area.uuid:
        got = uuid_fn(m)
        if got != cfg.area.uuid:
            raise SetupRefused(f"filesystem UUID at {m} is {got or 'unknown'!r}, the config expects {cfg.area.uuid!r}")
    plan: list[tuple[str, str, str]] = []
    mk = os.path.join(m, MARKER)
    if os.path.lexists(mk):
        if os.path.islink(mk) or not os.path.isfile(mk):
            raise SetupRefused(f"{mk} exists but is not a regular file")
        with open(mk, "r", encoding="utf-8") as fh:
            have = fh.read().strip()
        if have != aid:
            raise SetupRefused(f"{mk} already holds area id {have!r}, the config says {aid!r}: this is not the area "
                               "the config describes")
    else:
        plan.append(("file", mk, f"area identity {aid!r}"))
    for name, mode in SETUP_COLLECTIONS:
        p = os.path.join(m, name)
        note = "collection (each subfolder is one container)" if mode == "dir" else \
            "collection in file mode (each file is one container); register it with --mode file"
        if os.path.lexists(p):
            if os.path.islink(p) or not os.path.isdir(p):
                raise SetupRefused(f"{p} exists but is not a plain folder")
            continue
        plan.append(("folder", p, note))
    return plan


def setup_apply(plan: list[tuple[str, str, str]], area_id: str) -> list[str]:
    """Create exactly what the plan lists, never replacing anything (O_EXCL / mkdir fail if it appeared since)."""
    done = []
    for what, path, _note in plan:
        if what == "file":
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(area_id + "\n")
                fh.flush()
                os.fsync(fh.fileno())
        else:
            os.mkdir(path, 0o755)
        done.append(path)
    return done
