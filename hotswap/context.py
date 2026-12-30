"""Shared context handed to every engine: config, DB, clock, remote, helpers. No business rules live here."""
from __future__ import annotations

import json
import os
import re
import threading

from . import golive
from .area import STAGE_DIR, AreaGuard
from .clockguard import BACK_S, ClockGuard
from .db import Database
from .errors import Refused
from .events import EventBus
from .heartbeat import Heartbeat
from .history import DriveStore
from .hooks import HookManager
from .journal import Journal
from .lock import open_handles
from .oplog import OpLog
from .rclone import Remote
from .util import DAY, Clock, real_space

SET_BACK_NOTED = "clock_set_back_noted"      # meta (D75): {notice kind: [[container id, until], ...]} already named to the user


class NullInhibitor:
    """Stand-in for the systemd delay inhibitor (suspend/shutdown wait for the batch). Records use for tests."""

    def __init__(self):
        self.held = 0
        self.taken = 0

    def take(self, why: str = "") -> None:
        """Count one holder."""
        self.held += 1
        self.taken += 1

    def release(self) -> None:
        """Drop one holder."""
        self.held = max(0, self.held - 1)


class Ctx:
    """The daemon's shared objects (config, database, journal, Drive store, clock guard) and helpers over them."""
    def __init__(self, cfg, paths, db: Database, clock: Clock, remote: Remote, *, space_fn=None, handles_fn=None,
                 inhibitor=None, ismount_fn=None, notifier=None):
        self.cfg = cfg
        self.paths = paths
        self.db = db
        self.clock = clock
        self.remote = remote
        self.space_fn = space_fn or real_space
        self.handles_fn = handles_fn or self.proc_handles
        self.inhibitor = inhibitor or NullInhibitor()
        self.notifier = notifier
        self.journal = Journal(db, clock, paths.plans_dir)
        self.oplog = OpLog(db, clock)
        self.events = EventBus()
        kw = {"ismount_fn": ismount_fn} if ismount_fn else {}
        self.area = AreaGuard(cfg, db, **kw)
        self._store: DriveStore | None = None
        self._store_key = None
        self.busy: dict[str, str] = {}                  # container id -> what is running on it
        # B11: one lock and one "open history restores" set for the whole daemon, shared by every DriveStore instance
        # (a config reload creates a new store); purge and history-restore never interleave.
        self.history_lock = threading.RLock()
        self.open_history_restores: set[str] = set()
        self.hooks = HookManager(self)
        self.clock_guard = ClockGuard(self)
        self.heartbeat = Heartbeat(self)

    # ---- config-derived ---------------------------------------------------------------------------------------
    def set_config(self, cfg) -> None:
        """Switch to a reloaded config."""
        self.cfg = cfg
        self.area.cfg = cfg
        self._store = None

    def check_live(self) -> str | None:
        """D33, D34: live holds only while the go-live record fits the settings in use. Otherwise switch to dry-run
        and return why. Called on the way into every command, tick and job, and by every read of `dry_run`."""
        cfg = self.cfg
        if cfg.mode.mode != "live":
            return None
        v = golive.judge(self.db.get_meta(golive.RECORD_KEY), cfg, self.remote)
        if v.ok:
            return None
        held = self.held_back(cfg, v)
        if self.cfg is cfg:                          # a reload or revoke on another thread wins
            self.set_config(held)
        return v.why

    def held_back(self, cfg, verdict):
        """`cfg` asks for live and may not have it: the dry-run copy of it, with the notice that says why."""
        if verdict.safety:
            golive.suspend(self.db, verdict.why)
        self.notice("live_refused", "urgent", f"mode=live refused: {verdict.why}. Running dry-run" +
                    (" until you run `hotswap go-live` again." if verdict.safety else "."))
        return cfg.with_changes(mode={"mode": "dry-run"})

    @property
    def dry_run(self) -> bool:
        """True in dry-run and in observe: nothing local is deleted or written by a transaction."""
        self.check_live()
        return self.cfg.mode.mode != "live"

    @property
    def observe(self) -> bool:
        """D8: fully read-only. No uploads, no Drive writes, no writes in the area (no markers, no chmod, no stage).
        Only the database, the plan files and the log (outside the area) are written."""
        return self.cfg.mode.mode == "observe"

    @property
    def mount(self) -> str:
        """The area's mount point."""
        return self.cfg.area.mount

    @property
    def stage_dir(self) -> str:
        """Where restored files are built before they are moved into place."""
        return os.path.join(self.mount, STAGE_DIR)

    @property
    def area_id(self) -> str:
        """The id of this area, which is also its folder name on Drive."""
        return self.db.get_meta("area_id") or ""

    @property
    def store(self) -> DriveStore:
        """The Drive store for this area, rebuilt when the config or the area changes."""
        self.check_live()                            # D34: the Drive write guard reads the mode of the store's config
        key = (self.area_id, id(self.cfg))
        if self._store is None or self._store_key != key:
            self._store = DriveStore(self.remote, self.db, self.cfg, self.clock, self.area_id,
                                     lock=self.history_lock, open_restores=self.open_history_restores,
                                     guard=self.clock_guard)
            self._store_key = key
        return self._store

    # ---- space ------------------------------------------------------------------------------------------------
    def space(self) -> tuple[int, int]:
        """(size, free) of the area in bytes."""
        size, free = self.space_fn(self.mount)
        return size, free

    def free_bytes(self) -> int:
        """Free space minus bytes reserved by running restores (so the cleaner cannot take them)."""
        return self.space()[1] - self.journal.reserved_bytes()

    # ---- containers ---------------------------------------------------------------------------------------------
    def row(self, cid: str):
        """A container's database row; raises for an unknown id."""
        r = self.db.one("SELECT * FROM containers WHERE id=?", (cid,))
        if r is None:
            raise Refused(f"unknown container {cid}", code="not_found")
        return r

    def resolve(self, ref: str, *, managed: bool = True):
        """Container by id, unique id prefix, name, or path."""
        if not ref:
            raise Refused("a container is required", code="bad_request")
        m = " AND managed=1" if managed else ""
        r = self.db.one(f"SELECT * FROM containers WHERE id=?{m}", (ref,))
        if r:
            return r
        rows = self.db.q(f"SELECT * FROM containers WHERE (path=? OR path=?){m}", (ref, os.path.realpath(ref)))
        if not rows and "/" in ref:                       # "Collection/name" disambiguates equal names
            col, _, nm = ref.partition("/")
            rows = self.db.q(f"SELECT c.* FROM containers c JOIN collections k ON k.id=c.collection_id "
                             f"WHERE k.name=? AND c.name=?{m.replace('managed', 'c.managed')}", (col, nm))
        if not rows:
            rows = self.db.q(f"SELECT * FROM containers WHERE name=?{m}", (ref,))
        if not rows and re.fullmatch(r"[0-9a-f-]{4,36}", ref):   # unique id prefix; never a LIKE pattern (B15)
            rows = self.db.q(f"SELECT * FROM containers WHERE substr(id, 1, ?) = ?{m}", (len(ref), ref))
        if not rows and ref.startswith("/"):                # a path INSIDE a container (an install folder, a game file)
            rp = os.path.realpath(ref)
            while not rows and rp not in ("/", ""):
                rows = self.db.q(f"SELECT * FROM containers WHERE path=?{m}", (rp,))
                rp = os.path.dirname(rp)
        if not rows:
            raise Refused(f"no container matches '{ref}'", code="not_found")
        if len(rows) > 1:
            raise Refused(f"'{ref}' is ambiguous: {', '.join(r['path'] for r in rows)}", code="ambiguous")
        return rows[0]

    @staticmethod
    def effective_state(r) -> str:
        """The state shown to the user: ATTENTION overrides the recorded one."""
        return "ATTENTION" if r["attention"] else r["state"]

    def idle_days(self, r) -> float:
        """Days since the newest sign of use, in time that really passed (D58: recorded clock jumps taken off)."""
        now = self.clock.now()
        age = self.clock_guard.age
        sig = [r["registered_at"], r["last_launch"], r["last_active"], r["last_edit"], r["last_git"],
               r["last_touch"], r["last_restore_end"]]
        # a restore that stalls for 24 h stops counting as activity (design: Edge cases)
        if r["state"] == "RESTORING" and r["restore_progress_at"] and age(r["restore_progress_at"]) < DAY:
            sig.append(r["restore_progress_at"])
        youngest = min((age(min(s, now)) for s in sig if s is not None), default=0.0)
        return max(0.0, youngest / DAY)

    def settle_s(self) -> float:
        """How long a file must stay unchanged before it is uploaded."""
        return self.cfg.activity.settle_minutes * 60

    def proc_handles(self, root: str):
        """The real /proc scan, with the inodes the database knows under `root` (D47: a file opened through another
        mount namespace's path is still found)."""
        rp = os.path.realpath(root)
        try:
            dev = os.stat(rp).st_dev
        except OSError:
            return open_handles(root)
        pre = rp + os.sep
        inos = set()
        for r in self.db.q("SELECT f.inode FROM files f JOIN containers c ON c.id=f.container_id WHERE c.managed=1 "
                           "AND f.inode != 0 AND f.state NOT IN ('EVICTED','USER_DELETED','LOST') "
                           "AND (c.path=? OR substr(c.path,1,?)=?)", (rp, len(pre), pre)):
            inos.add(r["inode"])
        for r in self.db.q("SELECT inode FROM containers WHERE managed=1 AND inode IS NOT NULL AND "
                           "(path=? OR substr(path,1,?)=?)", (rp, len(pre), pre)):
            inos.add(r["inode"])
        return open_handles(root, known=(dev, frozenset(inos)) if inos else None)

    def container_of_inode(self, ino: int):
        """The managed container that holds this inode, or None."""
        r = self.db.one("SELECT c.id FROM files f JOIN containers c ON c.id=f.container_id WHERE c.managed=1 AND "
                        "f.inode=? AND f.state NOT IN ('EVICTED','USER_DELETED','LOST') LIMIT 1", (ino,))
        if r is None:
            r = self.db.one("SELECT id FROM containers WHERE managed=1 AND inode=?", (ino,))
        return r["id"] if r else None

    def recent_change_s(self) -> float:
        """How long after a change a container counts as recently used."""
        return self.cfg.activity.recent_change_minutes * 60

    def changed_recently(self, r) -> bool:
        """Was the container changed within `recent_change_s`?"""
        return bool(r["last_change_seen"]) and self.clock_guard.age(r["last_change_seen"]) < self.recent_change_s()

    def set_back_until(self, r) -> float | None:
        """D75: the date until which `r` counts as recently changed because the clock was set back (its last change then
        carries a date that has not come yet). None: it does not, or the change really is recent."""
        if not self.changed_recently(r):
            return None
        at = r["last_change_seen"]
        until = at + self.clock_guard.offset(at) + self.recent_change_s()
        # once the date has caught up the reason still holds for the last minutes: known from the notice that named it
        if at > self.clock.now() + BACK_S or self.set_back_noted(r["id"], until):
            return until
        return None

    def set_back_noted(self, cid: str, until: float, kind: str | None = None) -> bool:
        """Was the user already told that this container cannot be offloaded until `until`?"""
        noted = self.db.get_json(SET_BACK_NOTED) or {}
        return any([cid, int(until)] in seen for k, seen in noted.items() if kind in (None, k))

    def is_active(self, r, handles=None, *, quiet_override: bool = False) -> bool:
        """Active: process handle inside, changed within recent_change_minutes (D44; `quiet_override` is the trial's
        `--trial`, which skips only that), git lock, or a transfer is running."""
        if r["id"] in self.busy:
            return True
        if not quiet_override and self.changed_recently(r):
            return True
        if r["kind"] == "dir" and os.path.isdir(r["path"]) and not r["locked"]:
            for n in ("index.lock", "HEAD.lock", "config.lock", "shallow.lock", "packed-refs.lock"):
                if os.path.exists(os.path.join(r["path"], ".git", n)):
                    return True
        if r["locked"]:
            return False                     # nobody can have it open when it is closed (handles checked at lock time)
        h = handles if handles is not None else self.handles_fn(r["path"])
        return bool(h)

    def file_rows(self, cid: str, states: tuple | None = None):
        """The file rows of a container, optionally only those in `states`."""
        if states:
            ph = ",".join("?" * len(states))
            return self.db.q(f"SELECT * FROM files WHERE container_id=? AND state IN ({ph}) ORDER BY rel", (cid, *states))
        return self.db.q("SELECT * FROM files WHERE container_id=? ORDER BY rel", (cid,))

    def container_dict(self, r, *, detail: bool = False) -> dict:
        """A container as the API reports it."""
        counts = self.journal.file_counts(r["id"])
        size = int(self.db.scalar("SELECT COALESCE(SUM(size),0) FROM files WHERE container_id=?", (r["id"],), 0))
        local = int(self.db.scalar("SELECT COALESCE(SUM(size),0) FROM files WHERE container_id=? AND state IN "
                                   "('NEW','DIRTY','SYNCED','EVICTING','UNVERIFIED')", (r["id"],), 0))
        col = self.db.one("SELECT name FROM collections WHERE id=?", (r["collection_id"],))
        d = {"id": r["id"], "name": r["name"], "collection": col["name"] if col else None, "path": r["path"],
             "kind": r["kind"], "state": self.effective_state(r), "base_state": r["state"], "attention": r["attention"],
             "pinned": bool(r["pinned"]), "pin_source": r["pin_source"], "locked": bool(r["locked"]),
             "size_bytes": size, "local_bytes": local, "files": counts, "idle_days": round(self.idle_days(r), 3),
             "drive_path": r["drive_path"], "busy": self.busy.get(r["id"]), "managed": bool(r["managed"]),
             "unsynced": counts.get("NEW", 0) + counts.get("DIRTY", 0), "last_error": r["last_error"],
             "registered_at": r["registered_at"], "last_restore_end": r["last_restore_end"],
             "last_verified": r["last_verified"]}
        if detail:
            d["signals"] = {k: r[k] for k in ("last_launch", "last_active", "last_edit", "last_git", "last_touch",
                                              "last_restore_end", "registered_at")}
            d["hooks"] = self.hooks.summary(r["id"])
            d["journal"] = [dict(t) for t in self.db.q(
                "SELECT id,kind,who,reason,rules,planned_bytes,status,created_at,finished_at,summary FROM txns "
                "WHERE container_id=? ORDER BY id DESC LIMIT 20", (r["id"],))]
        return d

    # ---- notices ----------------------------------------------------------------------------------------------
    def notice(self, kind: str, severity: str, message: str, *, container_id: str | None = None, data=None) -> None:
        """Stored (so they survive until someone logs in), streamed, and sent to the desktop notifier if any.
        An identical unread notice is refreshed instead of duplicated (one loud notification, not a flood)."""
        now = self.clock.now()
        ex = self.db.one("SELECT id FROM notices WHERE kind=? AND delivered=0 AND COALESCE(container_id,'')=?",
                         (kind, container_id or ""))
        if ex:
            self.db.exec("UPDATE notices SET ts=?, message=?, data_json=? WHERE id=?",
                         (now, message, json.dumps(data) if data is not None else None, ex["id"]))
            return
        self.db.exec("INSERT INTO notices(ts,kind,severity,message,container_id,data_json) VALUES(?,?,?,?,?,?)",
                     (now, kind, severity, message, container_id, json.dumps(data) if data is not None else None))
        self.events.emit("notice", kind=kind, severity=severity, message=message, container=container_id, data=data)
        if self.notifier:
            try:
                self.notifier(kind, severity, message)
            except Exception:
                pass

    # ---- Q2: another database on this area -----------------------------------------------------------------------
    def other_daemon(self) -> str | None:
        """Read the area's heartbeat again. When another database's is fresh (or it cannot be read): say so urgently
        and return what was found. Asked before every local delete of an offload."""
        found = self.heartbeat.other()
        if found is None:
            return None
        why = self.heartbeat.describe(found)
        self.notice("other_daemon", "urgent", f"another hotswap daemon is using this area ({why}): nothing is deleted "
                    "locally while it is. Run one daemon per area; its heartbeat stops counting 3 minutes after its last "
                    "beat.", data=found)
        return why

    # ---- B47: unverified bytes ---------------------------------------------------------------------------------
    def flag_unverified(self, cid: str, rels: list, why: str) -> None:
        """Some files of `cid` are UNVERIFIED (already set by the caller): ATTENTION, so that nothing uploads, evicts or
        trusts them, and a notice that names them. An earlier attention reason is kept (it is shown first); the notice
        is raised either way. The container state rule makes the container PARTIAL, so the lock stays."""
        if not rels:
            return
        c = self.row(cid)
        if c["attention"] in (None, "unverified_files"):
            self.db.update("containers", "id", cid, attention="unverified_files")
        self.journal.recompute_container_state(cid)
        n = self.db.scalar("SELECT COUNT(*) FROM files WHERE container_id=? AND state='UNVERIFIED'", (cid,), 0)
        self.notice("unverified_files", "urgent", f"{c['name']}: {n} file(s) do not match their verified copy "
                    f"({why}): {', '.join(rels[:3])}{' ...' if len(rels) > 3 else ''}. Nothing uploads or deletes them; "
                    "the container stays locked. Run `hotswap restore` to put the Drive copy back (the local bytes are "
                    "kept in .hotswap-kept/).", container_id=cid, data={"files": list(rels)[:50], "why": why})
        self.state_changed(cid)

    def settle_unverified(self, cid: str) -> None:
        """The ATTENTION of B47 ends when no UNVERIFIED file is left (a repair finished, even in a restore that was
        stopped afterwards)."""
        c = self.row(cid)
        if c["attention"] == "unverified_files" and not self.db.scalar(
                "SELECT COUNT(*) FROM files WHERE container_id=? AND state='UNVERIFIED'", (cid,), 0):
            self.db.update("containers", "id", cid, attention=None)
            self.clear_notice("unverified_files", cid)
            self.state_changed(cid)

    def clear_notice(self, kind: str, container_id: str | None = None) -> None:
        """Mark the notices of one kind about one container as delivered."""
        self.db.exec("UPDATE notices SET delivered=1 WHERE kind=? AND COALESCE(container_id,'')=?", (kind, container_id or ""))

    def state_changed(self, cid: str) -> None:
        """Tell subscribers the container's state."""
        r = self.db.one("SELECT * FROM containers WHERE id=?", (cid,))
        if r:
            self.events.emit("state", container=cid, name=r["name"], state=self.effective_state(r))
