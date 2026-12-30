"""The daemon's brain. One writer: every state change and every Drive write goes through this object.

`handle(cmd, args, who)` is what the control socket calls; tests call it directly. Transfers (offload, restore,
sync, cleaner) run as jobs on one worker, one at a time ("two cleaner runs never overlap").
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field

from . import golive
from .catalog import Catalog
from .config import load_config, resolve_paths
from .context import SET_BACK_NOTED, Ctx
from .db import Database
from .errors import (AreaUnmounted, AuthBroken, Cancelled, ConfigError, DiskFull, DuplicateName, HotswapError, Offline,
                     RateLimited, Refused, RemoteError, VerifyMismatch)
from .events import CancelToken, asker
from .journal import MISSING_ON_DRIVE
from .lock import describe, window
from .offload import MARKERS, OffloadEngine
from .oplog import UNDOABLE_OPS
from .policy import (CView, Params, cleaner_need, pinned_warning, plan_eviction, plan_quota)
from .rebuild import Rebuilder
from .recovery import Recovery
from .restore import RestoreEngine
from .safepath import UnsafePath, place, sign, split_rel
from .scan import KEEP_MARKER, preflight, scan_container
from .rclone import SCRATCH_SUFFIX
from .sync import MANIFEST, SyncEngine, manifest_rel
from .util import DAY, atomic_write, gb, human, md5_file

TRANSFER_KINDS = ("offload", "restore")
USED_MEANWHILE = "used since the offload was planned"                 # B92
TRIAL_CONTAINER = "hotswap-trial"           # the only container `offload --trial` may touch in live mode (runbook 4)
CLIENT_LOOK_S = 0.5                         # B94: how often a waiting command looks whether its client is still there
SYNC_WAIT_S = 3600                          # B82, B84: how long a typed command waits for its turn before it gives up (busy)
NET_RETRY_S = 30                            # a job that waits for the network asks again after this long
LAST_ACTIVE_WRITE_S = 600                   # D46: at most one last_active write per container per 10 minutes
HOOK_UPLOADS = ("upload", "form", "reset", "approve")        # B87: the `hook` operations that write to Drive
NETWORK_JOBS = ("offload", "restore", "sync")      # probed before they start; cleaner/quota probe in each offload
# D8: commands that write into the area (markers, files, modes) or to Drive by themselves; refused in observe mode.
# offload / restore / make-room stay allowed: in observe (as in dry-run) they only plan and log.
OBSERVE_REFUSED = ("register", "unregister", "keep", "unkeep", "resolve", "undo", "history-restore")


@dataclass
class Job:
    id: int
    kind: str                       # offload | restore | sync | cleaner | quota
    container_id: str | None
    who: str
    args: dict = field(default_factory=dict)
    state: str = "queued"           # queued running waiting_network done failed cancelled
    parked: bool = False            # it has waited for the network: conditions are re-checked before it runs
    created: float = 0.0
    started: float | None = None
    finished: float | None = None
    result: dict | None = None
    error: dict | None = None
    cancel: CancelToken = field(default_factory=CancelToken)
    progress: dict = field(default_factory=dict)
    wake_at: float = 0.0

    def to_dict(self) -> dict:
        return {"id": self.id, "kind": self.kind, "container": self.container_id, "who": self.who, "state": self.state,
                "created": self.created, "started": self.started, "finished": self.finished, "result": self.result,
                "error": self.error, "progress": self.progress}


class Service:
    def __init__(self, cfg, paths, remote, *, clock=None, space_fn=None, handles_fn=None, inhibitor=None,
                 ismount_fn=None, notifier=None, db: Database | None = None, config_path: str | None = None):
        from .util import Clock
        self.clock = clock or Clock()
        self.paths = paths
        self.config_path = config_path
        self.db = db or Database(paths.db)
        self.ctx = Ctx(cfg, paths, self.db, self.clock, remote, space_fn=space_fn, handles_fn=handles_fn,
                       inhibitor=inhibitor, ismount_fn=ismount_fn, notifier=notifier)
        c = self.ctx
        self.catalog = Catalog(c)
        self.sync = SyncEngine(c)
        self.offload_engine = OffloadEngine(c, self.sync)
        self.restore_engine = RestoreEngine(c, self.sync)
        self.recovery = Recovery(c, self.catalog, self.sync)
        self.rebuilder = Rebuilder(c, self.catalog)
        self.jobs: list[Job] = []
        self._job_seq = 0
        self._jl = threading.RLock()
        self._cv = threading.Condition(self._jl)
        # B82 (D74): one thing at a time works on containers, whichever thread it is on: the worker's jobs and ticks, a
        # typed sync, and (no worker yet, or none in a test) whoever drives the queue. Taken before every other lock.
        self._work = threading.RLock()
        self.state = "STARTING"
        self.recovery_report: dict = {}
        self._last_scan = 0.0
        self._last_pscan = 0.0
        self._last_cleaner: float | None = None         # B75: on clock.monotonic(), never on the date (D68)
        self._last_daily = 0.0
        self._purge_waiting = False                          # the daily purge met a clock pause: run it when that ends
        self._area_notified = False
        self._drive_ok_cache: tuple[float, bool] = (0.0, True)
        self.unit_file = golive.UNIT_FILE

    # ---- shortcuts ---------------------------------------------------------------------------------------------------
    @property
    def cfg(self):
        return self.ctx.cfg

    @property
    def events(self):
        return self.ctx.events

    def live_allowed(self, cfg=None) -> bool:
        return golive.record_allows(self.db.get_meta(golive.RECORD_KEY), cfg or self.cfg, self.ctx.remote)[0]

    # ---- start ---------------------------------------------------------------------------------------------------------
    @property
    def clock_hold(self) -> bool:
        """Automatic offloads are paused because of the clock (hotswap/clockguard.py)."""
        return self.ctx.clock_guard.held

    def start(self) -> dict:
        """Recovery pass first, then READY (or AREA_UNMOUNTED)."""
        self.claim_area()                                    # Q2: before recovery touches anything
        self.ctx.check_live()
        self.ctx.hooks.migrate_adopted_policies()           # D38: before any job can act on a launcher
        rep = self.recovery.run()
        self.recovery_report = rep
        self.catalog.check_names()                           # B42: before any job can offload them
        if not rep["area_ok"]:
            self.state = "AREA_UNMOUNTED"
            self._area_notice()
        else:
            self.state = "READY"
            for cid in rep["resume_restore"]:
                try:
                    self._submit("restore", cid, "auto", {"resume": True})
                except Refused:
                    pass
            for item in rep["resume_evict"]:
                try:
                    self._submit("offload", item["container"], "auto",
                                 {"files": item["files"], "reason": f"crash recovery: continuing txn {item['from_txn']}",
                                  "rules": "crash_recovery", "internal": True})
                except Refused:
                    pass
            self.hooks_reconcile(force_watch=True)              # hooks never run inside crash recovery; only after it
        return rep

    def claim_area(self) -> None:
        """Q2: refuse to work on an area where a daemon with another database was alive in the last 3 minutes; else
        write our own heartbeat."""
        found = self.ctx.heartbeat.beat()
        if found and "db" in found:
            raise Refused(f"another hotswap daemon is using the area {self.ctx.mount}: "
                          f"{self.ctx.heartbeat.describe(found)}. Two daemons with different databases are refused on one "
                          "area. Stop that daemon; its heartbeat stops counting 3 minutes after its last beat.",
                          code="other_daemon", data=found)

    def _transfer_busy(self) -> set:
        return {j.container_id for j in self.jobs if j.container_id and j.kind in TRANSFER_KINDS
                and j.state in ("queued", "running", "waiting_network")}

    def hooks_reconcile(self, *, force_watch: bool = False) -> dict:
        """Phase 5b: launcher exists iff the container is local and hooks are enabled; adoption offers."""
        h = self.ctx.hooks
        try:
            out = h.reconcile(skip=self._transfer_busy())
            out["watch"] = h.watch(force=force_watch)
            return out
        except Exception as e:                               # a hook problem never stops the daemon loop
            self.ctx.notice("hook_failed", "info", f"hook reconciler failed: {e!r}")
            return {"error": repr(e)}

    def _area_notice(self) -> None:
        st = self.ctx.area.check()
        if not st.ok and not self._area_notified:
            self._area_notified = True
            self.ctx.notice("area_unmounted", "urgent", f"AREA_UNMOUNTED: {st.detail}. Nothing is scanned, synced or deleted.")

    # ---- dispatch -----------------------------------------------------------------------------------------------------------
    def handle(self, cmd: str, args: dict | None = None, who: str = "user") -> dict:
        args = args or {}
        fn = getattr(self, "cmd_" + cmd.replace("-", "_"), None)
        if fn is None:
            raise Refused(f"unknown command '{cmd}'", code="unknown_command")
        self.ctx.check_live()
        if self.ctx.observe and (cmd in OBSERVE_REFUSED or (cmd == "rebuild" and not args.get("dry"))):
            raise Refused(f"observe mode is read-only: '{cmd}' would write to the area or to Drive", code="observe_mode")
        self.ctx.clock_guard.observe(tick=False)            # D58: a jump is recorded before anything reads an idle time
        return fn(args, who)

    def note_unheard(self, cmd: str, args: dict, who: str, reply: dict) -> None:
        """B94: a command ran to its end and nobody was there to hear the answer: it goes into the log."""
        what = f"{cmd} {args['op']}" if cmd == "hook" and args.get("op") else cmd
        about = args.get("container") or args.get("path") or args.get("id")
        e = reply.get("error")
        self.ctx.oplog.record(who, "unheard", f"`hotswap {what}`{f' ({about})' if about else ''} had started before the one who asked "
                              f"went away, so it ran to its end: {'failed: ' + e['message'] if e else 'done'}",
                              after=json.loads(json.dumps(e or reply.get("result"), default=str)))

    def _refuse_if_queued(self, cid: str) -> None:
        """B10: a command that changes what a container is (unmark, history-restore, resolve, undo of a move) must not
        run while a job for that container is queued or running on the worker."""
        if cid in self.ctx.busy:
            raise Refused(f"the container is busy ({self.ctx.busy[cid]})", code="busy")
        for j in self.jobs:
            if j.container_id == cid and j.kind in TRANSFER_KINDS and j.state in ("queued", "running", "waiting_network"):
                raise Refused(f"a {j.kind} job (#{j.id}) is queued or running for this container", code="busy",
                              data={"job": j.id})

    # ---- views for the policy -----------------------------------------------------------------------------------------------
    def handles_index(self) -> dict:
        """One /proc scan for the whole area, assigned to containers."""
        ctx = self.ctx
        try:
            hs = ctx.handles_fn(ctx.mount)
        except Exception:
            hs = []
        out: dict[str, list] = {}
        if not hs:
            return out
        for c in ctx.db.q("SELECT id, path FROM containers WHERE managed=1"):
            mine = [h for h in hs if not h.ino and (h.target == c["path"] or h.target.startswith(c["path"] + os.sep))]
            if mine:
                out[c["id"]] = mine
        for h in hs:                                 # D47: seen through another namespace's path: by inode
            if h.ino:
                cid = ctx.container_of_inode(h.ino)
                if cid:
                    out.setdefault(cid, []).append(h)
        return out

    def views(self, exclude: set | None = None) -> list:
        ctx = self.ctx
        hidx = self.handles_index()
        out = []
        queued = {j.container_id for j in self.jobs if j.state in ("queued", "running", "waiting_network")
                  and j.kind in TRANSFER_KINDS}
        for r in ctx.db.q("SELECT * FROM containers WHERE managed=1"):
            if exclude and r["id"] in exclude:
                continue
            col = ctx.db.one("SELECT name FROM collections WHERE id=?", (r["collection_id"],))
            cid = r["id"]
            rows = ctx.db.q("SELECT rel,size,type,state,error FROM files WHERE container_id=?", (cid,))
            evictable = tuple((x["rel"], x["size"]) for x in rows if x["state"] == "SYNCED" and x["type"] == "file"
                              and not (r["kind"] == "dir" and x["rel"] in MARKERS))       # D24: markers stay
            unverified = any(x["state"] in ("NEW", "DIRTY") or                       # D72: known to be missing on Drive
                             (x["state"] == "SYNCED" and x["error"] == MISSING_ON_DRIVE) for x in rows)
            local = sum(x["size"] for x in rows if x["state"] in ("NEW", "DIRTY", "SYNCED", "EVICTING", "UNVERIFIED")) \
                + r["disp_bytes"]
            h = hidx.get(cid, [])
            out.append(CView(
                id=cid, name=r["name"], collection=col["name"] if col else "_containers", state=ctx.effective_state(r),
                idle_days=ctx.idle_days(r), evictable=evictable, active=ctx.is_active(r, handles=h) or bool(h),
                in_use=bool(h), pinned=bool(r["pinned"]), unverified=unverified,
                busy=cid in ctx.busy or cid in queued, disposable_bytes=r["disp_bytes"], local_bytes=local,
                min_idle_days=r["idle_override_days"], set_back_until=ctx.set_back_until(r), used=_used(r)))
        return out

    def params(self) -> Params:
        e = self.cfg.eviction
        return Params(idle_days=e.idle_days, max_txn_bytes=gb(e.max_txn_gb),
                      quotas={k: gb(v) for k, v in self.cfg.quotas.items()})

    # =====================================================================================================================
    #  commands
    # =====================================================================================================================
    def cmd_status(self, args, who) -> dict:
        ctx = self.ctx
        size, free = ctx.space()
        reserved = ctx.journal.reserved_bytes()
        st = ctx.area.check()
        views = self.views()
        counts: dict[str, int] = {}
        for v in views:
            counts[v.state] = counts.get(v.state, 0) + 1
        pinned_b = sum(v.local_bytes for v in views if v.pinned)
        cols = []
        for c in ctx.db.q("SELECT * FROM collections WHERE active=1 ORDER BY name"):
            lb = sum(v.local_bytes for v in views if v.collection == c["name"])
            _cands, loose = ([], [])
            from .scan import discover_children
            cands, loose = discover_children(c["path"], c["mode"]) if os.path.isdir(c["path"]) else ([], [])
            q = self.cfg.quotas.get(c["name"])
            cols.append({"name": c["name"], "path": c["path"], "mode": c["mode"], "local_bytes": lb,
                         "quota_bytes": gb(q) if q else None, "over_quota": bool(q and lb > gb(q)),
                         "loose_files": [os.path.basename(x) for x in loose]})
        warnings = []
        if abs(size - gb(self.cfg.area.size_gb)) > 0.1 * gb(self.cfg.area.size_gb):
            warnings.append({"kind": "size_mismatch", "message": f"config size_gb = {self.cfg.area.size_gb:g} but the "
                             f"filesystem is {human(size)} (only a sanity check; the real size is used)"})
        pw = pinned_warning(views, size, self.cfg.keep.pinned_warn_pct)
        if pw:
            warnings.append({"kind": pw.kind, "message": pw.message})
        for c in cols:
            if c["loose_files"]:
                warnings.append({"kind": "loose_files", "message": f"{c['name']}: {len(c['loose_files'])} loose file(s) ignored "
                                 f"({', '.join(c['loose_files'][:3])})"})
        if self.clock_hold:
            warnings.append({"kind": "clock_hold", "message": ctx.clock_guard.why()})
        notices = [dict(n) for n in ctx.db.q("SELECT id,ts,kind,severity,message,container_id FROM notices WHERE delivered=0 ORDER BY id")]
        return {
            "daemon_state": self.state, "mode": self.cfg.mode.mode, "dry_run": ctx.dry_run,
            "show_dry_run_banner": self.cfg.gui.show_dry_run_banner,
            "area": {**st.to_dict(), "mount": ctx.mount, "size_bytes": size, "free_bytes": free, "reserved_bytes": reserved,
                     "effective_free_bytes": free - reserved, "used_bytes": size - free,
                     "low_bytes": gb(self.cfg.eviction.low_free_gb), "target_bytes": gb(self.cfg.eviction.target_free_gb)},
            "pinned": {"bytes": pinned_b, "pct": round(pinned_b * 100.0 / size, 2) if size else 0.0,
                       "warn_pct": self.cfg.keep.pinned_warn_pct},
            "collections": cols, "containers": counts, "jobs": [j.to_dict() for j in self.jobs
                                                                if j.state in ("queued", "running", "waiting_network")],
            "notices": notices, "warnings": warnings, "clock_hold": self.clock_hold,
            "history": {"enabled": self.cfg.history.enabled}, "recovery": {k: v for k, v in self.recovery_report.items()
                                                                           if k in ("evict_done", "evict_cancelled", "evict_dirty", "area_ok")},
        }

    def cmd_list(self, args, who) -> dict:
        ctx = self.ctx
        out = []
        for r in ctx.db.q("SELECT * FROM containers WHERE managed=1 ORDER BY collection_id, name"):
            d = ctx.container_dict(r)
            if args.get("collection") and d["collection"] != args["collection"]:
                continue
            if args.get("state") and d["state"] != args["state"].upper():
                continue
            out.append(d)
        if args.get("include_unmanaged"):
            for r in ctx.db.q("SELECT * FROM containers WHERE managed=0"):
                out.append(ctx.container_dict(r))
        return {"containers": out}

    def cmd_detail(self, args, who) -> dict:
        return {"container": self.ctx.container_dict(self.ctx.resolve(args.get("container", "")), detail=True)}

    def cmd_tree(self, args, who) -> dict:
        """No container: collections -> containers. With a container: the immediate children of `prefix`, from the
        database/manifest (works while the container is locked)."""
        ctx = self.ctx
        if not args.get("container"):
            cols = []
            for c in ctx.db.q("SELECT * FROM collections WHERE active=1 ORDER BY name"):
                cs = [ctx.container_dict(r) for r in ctx.db.q("SELECT * FROM containers WHERE collection_id=? AND managed=1 ORDER BY name", (c["id"],))]
                cols.append({"name": c["name"], "path": c["path"], "mode": c["mode"], "containers": cs})
            return {"collections": cols}
        c = ctx.resolve(args["container"])
        prefix = (args.get("prefix") or "").strip("/")
        limit = int(args.get("limit", 500))
        offset = int(args.get("offset", 0))
        pat = (prefix + "/") if prefix else ""
        rows = ctx.db.q("SELECT rel,type,size,state FROM files WHERE container_id=? AND rel LIKE ? ESCAPE '\\' ORDER BY rel",
                        (c["id"], pat.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"))
        kids: dict[str, dict] = {}
        for r in rows:
            rest = r["rel"][len(pat):]
            head, sep, _tail = rest.partition("/")
            if not prefix and not sep and head in (".hotswap-id", ".hotswap-keep"):
                continue                                   # our own markers are not the user's files
            e = kids.setdefault(head, {"name": head, "dir": bool(sep), "size": 0, "files": 0, "states": {}})
            e["size"] += r["size"]
            e["files"] += 1
            e["states"][r["state"]] = e["states"].get(r["state"], 0) + 1
            if not sep:
                e["type"] = r["type"]
        items = sorted(kids.values(), key=lambda e: (not e["dir"], e["name"]))
        return {"container": c["name"], "state": ctx.effective_state(c), "locked": bool(c["locked"]), "prefix": prefix,
                "total": len(items), "entries": items[offset:offset + limit]}

    def cmd_preflight(self, args, who) -> dict:
        kind = args.get("kind", "container")
        pf = self.catalog.preflight(args["path"], kind, args.get("mode", "dir"))
        return pf.to_dict()

    def cmd_register(self, args, who) -> dict:
        self._need_area()
        path = args.get("path")
        if not path:
            raise Refused("path is required", code="bad_request")
        with self._turn(f"{path} was not registered"):
            if args.get("kind") == "collection" or args.get("collection"):
                return self.catalog.register_collection(path, mode=args.get("mode", "dir"), who=who)
            return self.catalog.register_container(path, who=who, mode=args.get("mode", "dir"))

    def cmd_unregister(self, args, who) -> dict:
        self._need_area()
        c = self.ctx.resolve(args.get("container", ""))
        self._refuse_if_queued(c["id"])
        with self._turn(f"{c['name']} was not unregistered"):
            self._refuse_if_queued(c["id"])                  # again: asked for during the wait
            res = self.catalog.unregister(c["id"], who=who, delete_from_drive=bool(args.get("delete_from_drive")))
            self.ctx.hooks.on_unregister(self.ctx.row(c["id"]))   # offboard.sh, then everything the primitives made goes
            return res

    def cmd_hook(self, args, who) -> dict:
        """Only what writes to Drive takes turns (B87). The rest must not: a hook script, which the daemon runs inside its own
        turn, calls `hook desktop-entry` and `hook bin-link` on a connection of its own."""
        if args.get("op") not in HOOK_UPLOADS or self.ctx.observe or not args.get("container"):
            return self.ctx.hooks.api(args, who)
        c = self.ctx.resolve(args["container"], managed=False)
        with self._turn(f"hook {args['op']}: nothing was done for {c['name']}", area=False):
            return self.ctx.hooks.api({**args, "container": c["id"]}, who)

    def cmd_keep(self, args, who) -> dict:
        """Pins once the daemon's job in hand is done (B88). That job may have been the offload of this very container, or the
        container was offloaded all along: the answer says so."""
        c = self.ctx.resolve(args.get("container", ""))
        if c["pinned"]:
            return self.catalog.keep(c["id"], who)           # nothing to change
        with self._turn(f"{c['name']} was not pinned", area=False):
            res = self.catalog.keep(c["id"], who)
            state = self.ctx.row(c["id"])["state"]
        if state in ("OFFLOADED", "PARTIAL"):
            res.update(state=state, note=f"{res['container']} is {state} now; the pin keeps it local once it is back: "
                                         f"hotswap restore {res['container']}")
        return res

    def cmd_unkeep(self, args, who) -> dict:
        c = self.ctx.resolve(args.get("container", ""))
        if not c["pinned"]:
            return self.catalog.unkeep(c["id"], who)         # nothing to change
        with self._turn(f"{c['name']} is still pinned", area=False):
            return self.catalog.unkeep(c["id"], who)

    def cmd_touch(self, args, who) -> dict:
        c = self.ctx.resolve(args.get("container", ""))
        res = self.catalog.touch(c["id"], who)
        self._drop_auto_offload(c["id"])
        return res

    def _drop_auto_offload(self, cid: str) -> None:
        """B92: the container is used now. The one automatic offload that is a job of its own (an interrupted one that goes on
        after a restart) is cancelled; `_execute_plan` looks at the planned ones itself."""
        with self._jl:
            self._cancel([j for j in self.jobs if j.kind == "offload" and j.who == "auto" and j.container_id == cid
                          and j.state in ("queued", "running", "waiting_network")])

    def cmd_launch(self, args, who) -> dict:
        c = self.ctx.resolve(args.get("container", ""))
        self.db.update("containers", "id", c["id"], last_launch=self.clock.now())
        self._drop_auto_offload(c["id"])
        return {"container": c["name"]}

    def _need_area(self) -> None:
        if not self.ctx.area.check().ok:
            self.state = "AREA_UNMOUNTED"
            raise AreaUnmounted("the area is not mounted/identified (AREA_UNMOUNTED); nothing is done")

    @contextmanager
    def _turn(self, not_done: str, data: dict | None = None, *, area: bool = True):
        """For a command that changes containers or Drive on the caller's own thread: never beside the worker's job or tick, or
        another such command (B82, B84, B85 to B89). It waits for its turn; `not_done` says what did not happen when none came.
        Who holds the turn must never wait for a job: the worker needs the turn to run it. `area=False`: for what never
        needed the area (a pin, the hook scripts).

        B94: a client that goes away while its command waits (Ctrl-C, a closed terminal) takes the request back: nothing is
        done. From its first turn on the command runs to its end, whoever is listening."""
        who, end = asker(), time.monotonic() + SYNC_WAIT_S
        while not self._work.acquire(timeout=max(0.0, min(CLIENT_LOOK_S, end - time.monotonic()))):
            if who.gone():
                raise Refused(f"{not_done}: the one who asked went away before its turn came", code="client_gone", data=data)
            if time.monotonic() >= end:
                raise Refused(f"{not_done}: the daemon has been busy with something else for {SYNC_WAIT_S // 60} minutes "
                              "(see `hotswap jobs`). Try again later.", code="busy", data=data)
        try:
            if who.gone():                                 # it went away since the last look
                raise Refused(f"{not_done}: the one who asked went away before its turn came", code="client_gone", data=data)
            who.started = True
            if area:
                self._need_area()                          # again: the wait may have been long
            yield
        finally:
            self._work.release()

    # ---- offload ---------------------------------------------------------------------------------------------------------
    def cmd_offload(self, args, who) -> dict:
        ctx = self.ctx
        self._need_area()
        c = ctx.resolve(args.get("container", ""))
        force = bool(args.get("force") or args.get("confirm_idle"))
        if c["pinned"]:
            raise Refused(f"{c['name']} is pinned (keep local): unpin it first", code="pinned")
        if c["attention"]:
            raise Refused(f"{c['name']} needs attention ({c['attention']})", code="attention")
        if c["state"] == "OFFLOADED":
            raise Refused(f"{c['name']} is already offloaded", code="already_offloaded")
        if c["state"] == "RESTORING":
            raise Refused(f"{c['name']} is being restored", code="bad_state")
        self._dup_check(c["id"])
        hs = self.handles_index().get(c["id"]) or ctx.handles_fn(c["path"])
        if hs:                                       # D45: never overridden, not by --force, not by --trial
            raise Refused(f"{c['name']} is in use by {describe(hs)}: close it first (--force does not change this)",
                          code="in_use", data={"handles": [h.__dict__ for h in hs[:5]]})
        other = ctx.other_daemon()
        if other:                                    # Q2: said at once (the engine asks again before every delete)
            raise Refused(f"another hotswap daemon is using this area ({other}): nothing is offloaded",
                          code="other_daemon")
        trial = bool(args.get("trial"))
        if trial and not ctx.dry_run and c["name"] != TRIAL_CONTAINER:
            raise Refused(f"--trial skips the quiet window only in dry-run, or for the container named "
                          f"{TRIAL_CONTAINER}", code="trial_only")
        if ctx.is_active(c, handles=[], quiet_override=trial):
            if not trial and ctx.changed_recently(c):
                ago = ctx.clock_guard.age(c["last_change_seen"]) / 60
                win = self.cfg.activity.recent_change_minutes
                raise Refused(f"{c['name']} changed {ago:.0f} minutes ago: nothing is offloaded within "
                              f"{win:g} minutes of a change (activity.recent_change_minutes)", code="active",
                              data={"minutes_since_change": round(ago, 1), "window_minutes": win})
            raise Refused(f"{c['name']} is active (a git operation or a running transfer)", code="active")
        counts = ctx.journal.file_counts(c["id"])
        idle = ctx.idle_days(c)
        floor = max(self.cfg.eviction.idle_days, c["idle_override_days"] or 0)
        if idle < floor and not force:
            raise Refused(f"{c['name']} was used {idle:.1f} days ago, below the {floor:g}-day idle threshold; "
                          "confirm to offload anyway", code="confirm_required",
                          data={"idle_days": idle, "threshold": floor, "unsynced": counts.get("NEW", 0) + counts.get("DIRTY", 0)})
        size = int(self.db.scalar("SELECT COALESCE(SUM(size),0) FROM files WHERE container_id=? AND state IN "
                                  "('SYNCED','NEW','DIRTY')", (c["id"],), 0))
        if size > gb(self.cfg.eviction.max_txn_gb) and not args.get("confirm_large"):
            raise Refused(f"{human(size)} is more than max_txn_gb = {self.cfg.eviction.max_txn_gb:g}; confirm to offload it "
                          "in one go", code="needs_confirmation", data={"bytes": size})
        if not ctx.store.reachable():
            raise Offline("Drive is unreachable: an offload cannot be verified, so it is refused")
        job = self._submit("offload", c["id"], who, {"manual": True, "idle_days": idle, "force": force,
                                                     "undo_of": args.get("_undo_of")})
        return self._job_reply(job, args)

    def _dup_check(self, cid: str) -> None:
        for j in self.jobs:
            if j.container_id == cid and j.kind in TRANSFER_KINDS and j.state in ("queued", "running", "waiting_network"):
                raise Refused("already queued", code="already_queued", data={"job": j.id})

    # ---- restore -----------------------------------------------------------------------------------------------------------
    def cmd_restore(self, args, who) -> dict:
        ctx = self.ctx
        self._need_area()
        c = ctx.resolve(args.get("container", ""))
        if c["attention"] and c["attention"] not in ("mass_delete", "root_missing", "lost_files", "bad_folder_name",
                                                     "unverified_files"):
            hint = (f". If it was deleted on Drive, `hotswap resolve {c['name']} --action rewrite_manifest` writes it "
                    "again from the database") if c["attention"] == "manifest_missing" else ""
            raise Refused(f"{c['name']} needs attention ({c['attention']}): see details{hint}", code="attention")
        self._dup_check(c["id"])
        counts = ctx.journal.file_counts(c["id"])
        missing = sum(counts.get(s, 0) for s in ("EVICTED", "RESTORING", "LOST", "UNVERIFIED"))   # B61: LOST is retried
        if missing == 0 and c["state"] == "LOCAL" and not c["locked"]:
            return {"noop": True, "state": ctx.effective_state(c), "message": f"{c['name']} is already local"}
        online = ctx.store.reachable()
        if not online:
            if args.get("queue_if_offline"):
                job = self._submit("restore", c["id"], who, {"queued_offline": True, "undo_of": args.get("_undo_of")})
                job.state = "waiting_network"
                self.events.emit("job", op="restore", container=c["id"], state="waiting_network", job=job.id)
                return {"job": job.id, "state": job.state, "message": "waiting for the network"}
            raise Offline("Drive is unreachable (checked for 10 s): the restore cannot start")
        prep = self.restore_engine.prepare(c["id"])
        self._check_space(c, prep)
        job = self._submit("restore", c["id"], who, {"undo_of": args.get("_undo_of")})
        return self._job_reply(job, args, extra={"needed_bytes": prep.needed_bytes, "files": len(prep.download)})

    def _room_numbers(self, c, need_bytes: int) -> dict:
        ctx = self.ctx
        _size, _free = ctx.space()
        free = ctx.free_bytes()
        margin = gb(self.cfg.restore.reserve_extra_gb)
        short = max(0, need_bytes + margin - free)
        plan = plan_eviction(self.views(exclude={c["id"]}), short, self.params()) if short else None
        return {"needed_bytes": need_bytes, "free_bytes": free, "margin_bytes": margin, "shortfall_bytes": short,
                "could_free_bytes": plan.freed_bytes if plan else 0, "plan": plan}

    def _check_space(self, c, prep) -> None:
        n = self._room_numbers(c, prep.needed_bytes)
        if n["shortfall_bytes"] > 0 and n["could_free_bytes"] < n["shortfall_bytes"]:
            plan = n.pop("plan")
            cand = [{"id": a.container_id, "bytes": a.bytes} for a in plan.actions] if plan else []
            self.ctx.notice("restore_refused", "urgent", f"{c['name']} needs {human(prep.needed_bytes)} but only "
                            f"{human(n['free_bytes'])} is free and the rules can free {human(n['could_free_bytes'])}",
                            container_id=c["id"], data={**n, "candidates": cand,
                                                        "notices": [x.message for x in plan.notices] if plan else []})
            raise Refused(f"area full: {c['name']} needs {human(prep.needed_bytes)} (+{human(n['margin_bytes'])} margin), "
                          f"{human(n['free_bytes'])} is free, the eviction rules could free {human(n['could_free_bytes'])}",
                          code="area_full", data={**n, "candidates": cand})

    # ---- cancel / jobs --------------------------------------------------------------------------------------------------------
    def cmd_cancel(self, args, who) -> dict:
        with self._jl:
            targets = [j for j in self.jobs if j.state in ("queued", "running", "waiting_network") and
                       ((args.get("job") is not None and j.id == int(args["job"])) or
                        (args.get("container") and j.container_id == self.ctx.resolve(args["container"])["id"]))]
            if not targets:
                raise Refused("nothing to cancel", code="not_found")
            return {"cancelled": self._cancel(targets)}

    def _cancel(self, targets: list) -> list:
        """The caller has `_jl`."""
        out = []
        for j in targets:
            if j.state == "running":
                j.cancel.cancel()              # a restore stops after the current file, an offload at a batch boundary
                out.append({"job": j.id, "state": "cancelling"})
            else:
                j.state = "cancelled"
                j.finished = self.clock.now()
                self.events.emit("job", op=j.kind, container=j.container_id, state="cancelled", job=j.id)
                out.append({"job": j.id, "state": "cancelled"})
        self._cv.notify_all()
        return out

    def cmd_jobs(self, args, who) -> dict:
        return {"jobs": [j.to_dict() for j in self.jobs[-int(args.get("limit", 50)):]]}

    def cmd_job(self, args, who) -> dict:
        j = self._job(int(args["job"]))
        if args.get("wait"):
            self.wait_job(j.id, float(args["wait"]))
        return {"job": j.to_dict()}

    def _job(self, jid: int) -> Job:
        for j in self.jobs:
            if j.id == jid:
                return j
        raise Refused(f"no job {jid}", code="not_found")

    def _job_reply(self, job: Job, args, extra=None) -> dict:
        if args.get("wait"):
            self.wait_job(job.id, float(args["wait"]))
        return {"job": job.id, "state": job.state, "result": job.result, **(extra or {}),
                **({"error": job.error} if job.error else {})}

    def wait_job(self, jid: int, timeout: float) -> Job:
        """Block until the job finished. When no worker thread is running this drives the queue itself."""
        j = self._job(jid)
        end = time.time() + timeout
        while j.state in ("queued", "running", "waiting_network") and time.time() < end:
            if not getattr(self, "_worker_alive", False):
                ran = self.run_jobs(max_jobs=1)            # jobs ahead of ours in the queue run first
                if ran == 0 and j.state in ("queued", "waiting_network"):
                    break
            else:
                with self._cv:
                    self._cv.wait(0.05)
        return j

    # ---- the job queue ------------------------------------------------------------------------------------------------------
    def _submit(self, kind: str, cid: str | None, who: str, args: dict | None = None) -> Job:
        with self._jl:
            if cid and kind in TRANSFER_KINDS:
                self._dup_check(cid)
            alive = ("queued", "running", "waiting_network")
            if kind in ("cleaner", "quota") and any(j.kind == kind and j.state in alive for j in self.jobs):
                raise Refused("a cleaner run is already queued or running", code="already_queued")
            if kind == "sync" and any(j.kind == "sync" and j.container_id == cid and j.state in alive for j in self.jobs):
                raise Refused("already queued", code="already_queued")
            self._job_seq += 1
            j = Job(self._job_seq, kind, cid, who, args or {}, created=self.clock.now())
            self.jobs.append(j)
            del self.jobs[:-500]
            self._cv.notify_all()
        self.events.emit("job", op=kind, container=cid, state="queued", job=j.id)
        return j

    def run_jobs(self, max_jobs: int = 1000) -> int:
        """Run queued jobs one at a time on the calling thread. Returns how many ran."""
        ran = 0
        while ran < max_jobs:
            with self._work:                             # B82
                job = self._next_job()
                if job is None:
                    break
                self._execute(job)
            ran += 1
        return ran

    def _next_job(self) -> Job | None:
        with self._jl:
            for j in self.jobs:
                if j.state == "queued":
                    j.state = "running"
                    j.started = self.clock.now()
                    return j
            now = self.clock.now()               # B83: a sync never waits longer than one interval (the date was set back)
            due = [j for j in self.jobs if j.state == "waiting_network" and
                   (now >= j.wake_at or j.kind == "sync" and j.wake_at - now > NET_RETRY_S)]
        if not due:
            return None
        up = self._drive_up()                   # one probe for all of them, outside the lock: commands stay responsive
        with self._jl:
            for j in due:
                if j.state != "waiting_network":
                    continue
                if not up:
                    j.wake_at = self.clock.now() + NET_RETRY_S
                    continue
                j.state = "running"
                j.started = self.clock.now()
                return j
        return None

    def _park_offline(self, job: Job, err: dict) -> None:
        """No network: the job stays queued and runs later. Nothing is failed or undone."""
        job.state = "waiting_network"
        job.parked = True
        job.wake_at = self.clock.now() + NET_RETRY_S
        job.error = err
        self.ctx.notice("restore_waiting" if job.kind == "restore" else "job_waiting", "info",
                        f"{job.kind} waits for the network: {err.get('message', '')[:200]}", container_id=job.container_id)
        self.events.emit("job", op=job.kind, container=job.container_id, state="waiting_network", job=job.id)
        with self._cv:
            self._cv.notify_all()

    def _used_since(self, job: Job) -> bool:
        """A manual offload that waited for the network is dropped if the container was used in the meantime."""
        ctx = self.ctx
        try:
            scan_container(ctx.db, ctx.journal, ctx.cfg, ctx.clock, ctx.row(job.container_id))
        except OSError:
            pass
        c = ctx.row(job.container_id)
        touched = max(c["last_active"] or 0, c["last_change_seen"] or 0, c["last_launch"] or 0)
        return touched > job.created or bool(ctx.handles_fn(c["path"]))

    def serve_jobs(self, stop: threading.Event, tick_every: float = 5.0) -> None:
        """Worker thread body."""
        self._worker_alive = True
        try:
            last = 0.0
            while not stop.is_set():
                if self.run_jobs(max_jobs=1) == 0:
                    if time.time() - last >= tick_every:
                        last = time.time()
                        try:
                            self.tick()
                        except Exception as e:                      # a bug must never kill the worker
                            self.ctx.notice("internal_error", "urgent", f"tick failed: {e!r}")
                    with self._cv:
                        self._cv.wait(0.5)
        finally:
            self._worker_alive = False

    def _execute(self, job: Job) -> None:
        ctx = self.ctx
        ctx.check_live()
        self.events.emit("job", op=job.kind, container=job.container_id, state="running", job=job.id)
        job.error = None
        try:
            ctx.clock_guard.observe(tick=False)                # D58
            if job.kind in NETWORK_JOBS and not self._drive_up():
                raise Offline("Drive does not answer")
            if job.parked and job.kind == "offload" and job.who != "auto" and self._used_since(job):
                job.result = {"cancelled": True, "reason": "used since the offload was asked for"}
                ctx.notice("offload_dropped", "info", f"{ctx.row(job.container_id)['name']} was used while its offload waited "
                           "for the network; it was not offloaded", container_id=job.container_id)
            elif job.kind == "offload":
                job.result = self._job_offload(job)
            elif job.kind == "restore":
                job.result = self._job_restore(job)
                self.catalog.check_names()                   # B42: a restore clears some reasons
            elif job.kind == "sync":
                if job.parked:
                    ctx.db.update("containers", "id", job.container_id, next_retry_at=None)      # the wait is over
                job.result = self.sync.sync_container(job.container_id, force=job.args.get("force", False)).to_dict()
                if job.result.get("deferred") == "offline":
                    raise Offline("; ".join(job.result.get("errors") or ["connection lost during the sync"])[-300:])
            elif job.kind in ("cleaner", "quota"):
                job.result = self._job_cleaner(job)
            elif job.kind == "verify":
                job.result = self._job_verify(job)
            r = job.result or {}
            # B39: an offload lists the files it left in place under "cancelled"; it is a cancelled job only when it
            # removed nothing (a restore or a dropped job says cancelled=True)
            left_only = isinstance(r.get("cancelled"), list) and r["cancelled"] and not r.get("files")
            job.state = "cancelled" if (r.get("cancelled") is True or left_only) else "done"
        except Offline as e:                                          # D10, D31: finished files stay, the job waits
            self._park_offline(job, e.to_dict())
            return
        except RemoteError as e:
            if not isinstance(e, (RateLimited, AuthBroken, DuplicateName)) and not self._drive_up():
                self._park_offline(job, e.to_dict())                  # it looked like the network and it was
                return
            job.state, job.error = "failed", e.to_dict()
        except HotswapError as e:
            job.state, job.error = "failed", e.to_dict()
        except Exception as e:                                        # unexpected: report, do not die
            job.state, job.error = "failed", {"code": "internal_error", "message": repr(e), "data": {}}
            ctx.notice("internal_error", "urgent", f"job {job.id} ({job.kind}) failed: {e!r}", container_id=job.container_id)
        job.finished = self.clock.now()
        self._note_dry_run(job)
        if job.args.get("undo_of") and job.state == "done":
            self._link_undo(job)
        self.events.emit("job", op=job.kind, container=job.container_id, state=job.state, job=job.id,
                         error=job.error)
        with self._cv:
            self._cv.notify_all()

    def _note_dry_run(self, job: Job) -> None:
        """D33: remember how the last dry-run plan went; go-live asks for one that had no errors."""
        if job.kind not in ("offload", "cleaner", "quota") or self.cfg.mode.mode != "dry-run" or job.state == "cancelled":
            return
        r = job.result or {}
        parts = [r] if job.kind == "offload" else r.get("actions", [])
        planned = [p for p in parts if p.get("dry_run")]
        if job.state == "failed":
            errors = [(job.error or {}).get("message", "failed")]
        else:
            errors = [f"{p.get('container')}: {p['skipped']}" for p in parts
                      if p.get("skipped") not in (None, "nothing_evictable", USED_MEANWHILE)]
            errors += [x for p in parts for x in p.get("errors", [])]
        if not planned and not errors:
            return                                       # nothing was planned: says nothing either way
        self.db.set_json(golive.DRY_RUN_KEY, {
            "at": self.clock.now(), "ok": not errors, "errors": errors[:10], "job": job.id, "kind": job.kind,
            "files": sum(p.get("files", 0) for p in planned), "bytes": sum(p.get("bytes", 0) for p in planned),
            "config_hash": golive.config_hash(self.cfg)})

    # ---- job bodies --------------------------------------------------------------------------------------------------------------
    def _job_offload(self, job: Job) -> dict:
        ctx = self.ctx
        cid = job.container_id
        c = ctx.row(cid)
        a = job.args
        who = job.who if job.who in ("user", "app", "auto") else "user"
        kind = "undo" if a.get("undo_of") else ("auto_offload" if who == "auto" else "offload")
        sync_errors: list = []
        if who == "auto" and ctx.clock_guard.paused():       # Q4
            raise Refused(ctx.clock_guard.why(), code="clock_hold")
        if a.get("manual") or a.get("files") is None:
            try:                                           # B19: files added since the last scan are synced first
                scan_container(ctx.db, ctx.journal, ctx.cfg, ctx.clock, c)
            except OSError:
                pass
            unsynced = ctx.journal.file_counts(cid)
            if unsynced.get("NEW", 0) or unsynced.get("DIRTY", 0):     # the same transaction as auto offload: sync first
                synced = self.sync.sync_container(cid, force=True)
                if synced.deferred == "offline":
                    raise Offline("connection lost while syncing before the offload")
                unsynced = ctx.journal.file_counts(cid)
                if (unsynced.get("NEW", 0) or unsynced.get("DIRTY", 0)) and not ctx.dry_run:
                    raise Refused("some files could not be uploaded and verified; nothing was offloaded", code="unsynced",
                                  data={"files": unsynced})
                sync_errors = list(synced.errors)
                if unsynced.get("NEW", 0) and ctx.dry_run:       # dry-run uploads new files, so none should be left
                    sync_errors.append(f"{unsynced['NEW']} new file(s) could not be uploaded")
            c = ctx.row(cid)
            if c["generation"] > c["manifest_gen"]:
                try:
                    self.sync.write_manifest(c)
                except Refused as e:                       # D8: dry-run/observe never overwrite the manifest
                    if e.code not in ("dry_run", "observe_mode"):
                        raise
        reason = a.get("reason") or (f"manual offload by {who}: idle {a.get('idle_days', 0):.1f} days"
                                     f"{' (forced below the idle threshold)' if a.get('force') else ''}")
        rules = a.get("rules") or ("manual" + ("+force" if a.get("force") else ""))
        res = self.offload_engine.offload(cid, a.get("files"), who=who, reason=reason, rules=rules,
                                          cancel=job.cancel, oplog_kind=kind)
        if ctx.dry_run and sync_errors:              # even with nothing left to plan: go-live must not see a clean run
            res["errors"] = [f"{res['container']}: {x}" for x in sync_errors]
        if not res.get("dry_run"):
            self.backup_state(quiet=True)
        return res

    def _job_restore(self, job: Job) -> dict:
        ctx = self.ctx
        cid = job.container_id
        c = ctx.row(cid)
        who = job.who if job.who in ("user", "app", "auto") else "user"
        prep = self.restore_engine.prepare(cid, include_user_deleted=bool(job.args.get("include_user_deleted")))
        n = self._room_numbers(c, prep.needed_bytes)
        if n["shortfall_bytes"] > 0:
            plan = n["plan"]
            if plan is None or n["could_free_bytes"] < n["shortfall_bytes"]:
                raise Refused("area full: not enough room and nothing eligible to offload", code="area_full",
                              data={k: v for k, v in n.items() if k != "plan"})
            if ctx.clock_guard.paused():                     # Q4: making room is an automatic offload
                raise Refused(f"this restore needs room first. {ctx.clock_guard.why()}", code="clock_hold")
            self._execute_plan(plan, who="auto", reason=f"restore of {c['name']} needs {human(prep.needed_bytes)}, "
                               f"{human(n['free_bytes'])} free", cancel=job.cancel)
            if ctx.free_bytes() < prep.needed_bytes:
                raise Refused("area full: making room did not free enough", code="area_full")
        kind = "undo" if job.args.get("undo_of") else "restore"
        reason = job.args.get("reason") or ("resumed after interruption" if job.args.get("resume") else f"requested by {who}")
        res = self.restore_engine.run(cid, prep, who=who, reason=reason, cancel=job.cancel, oplog_kind=kind)
        if not res.get("dry_run") and not res.get("cancelled"):
            self.catalog.reconcile_pin(ctx.row(cid))
            now_c = ctx.row(cid)
            if now_c["state"] == "LOCAL" and not now_c["locked"] and not now_c["attention"]:
                ctx.hooks.onboard(cid, "restore")                  # after the restore is verified and unlocked
            self.backup_state(quiet=True)
            self.enforce_quotas_soon()
        return res

    def _job_cleaner(self, job: Job) -> dict:
        ctx = self.ctx
        if ctx.clock_guard.paused():                         # Q4: also a job queued or parked before the jump
            return {"actions": [], "notices": [], "freed_bytes": 0, "shortfall_bytes": 0, "skipped": "clock_hold"}
        if job.kind == "quota":
            plan = plan_quota(self.views(), self.params())
            reason = "collection quota exceeded"
        else:
            need = job.args["need"]
            if job.parked:                      # it waited: free what is needed NOW, never what was needed then
                free = ctx.free_bytes()
                if "want" in job.args:
                    need = max(0, job.args["want"] - free)
                elif job.who == "auto":
                    need = cleaner_need(free, gb(self.cfg.eviction.low_free_gb), gb(self.cfg.eviction.target_free_gb))
                if need <= 0:
                    return {"actions": [], "notices": [], "freed_bytes": 0, "shortfall_bytes": 0, "not_needed": True}
            plan = plan_eviction(self.views(), need, self.params())
            reason = job.args.get("reason", f"free space low, need {human(need)}")
        for n in plan.notices:
            if n.data.get("reason") == "clock_set_back" and self._set_back_told(n):
                continue
            ctx.notice(n.kind, "urgent", n.message, data=n.data)
        res = self._execute_plan(plan, who="auto", reason=reason, cancel=job.cancel,
                                 kind="quota_offload" if job.kind == "quota" else "auto_offload")
        skipped = [a for a in res["actions"] if a.get("skipped") or a.get("refused")]
        if skipped and not ctx.dry_run:              # D45: planned, then found in use (or refused) at offload time
            ctx.notice("cleaner_short", "urgent", f"space was needed but {len(skipped)} planned offload(s) did not run: "
                       + "; ".join(f"{a['container']}: {a.get('skipped') or a.get('refused')}" for a in skipped[:3]),
                       data={"skipped": skipped[:10]})
        return res

    # ---- D75: nothing to offload because the clock was set back -----------------------------------------------------------
    def _set_back_told(self, n) -> bool:
        """The same containers and dates were named before, and the user has read it: not again at every tick."""
        ctx = self.ctx
        mine = [[c["id"], int(c["until"])] for c in n.data["containers"]]
        if all(ctx.set_back_noted(cid, until, n.kind) for cid, until in mine):
            return not ctx.db.one("SELECT id FROM notices WHERE kind=? AND delivered=0", (n.kind,))
        noted = ctx.db.get_json(SET_BACK_NOTED) or {}
        noted[n.kind] = noted.get(n.kind, []) + [x for x in mine if x not in noted.get(n.kind, [])]
        ctx.db.set_json(SET_BACK_NOTED, noted)
        ctx.clear_notice(n.kind)                             # a new reason is a new notice, not a quiet change of an old one
        return False

    def _set_back_over(self) -> None:
        """The date has caught up with every container a notice named (or a new change ended it): the notice goes."""
        ctx = self.ctx
        noted = ctx.db.get_json(SET_BACK_NOTED)
        if not noted:
            return
        late = {(r["id"], int(until)) for r in ctx.db.q("SELECT * FROM containers WHERE managed=1")
                if (until := ctx.set_back_until(r)) is not None}
        left = {k: seen for k, seen in noted.items() if any(tuple(x) in late for x in seen)}
        for kind in noted.keys() - left.keys():
            ctx.clear_notice(kind)
        if left != noted:
            ctx.db.set_meta(SET_BACK_NOTED, None) if not left else ctx.db.set_json(SET_BACK_NOTED, left)

    def _execute_plan(self, plan, *, who: str, reason: str, cancel, kind: str = "auto_offload") -> dict:
        """Carry out (or, in dry-run, log) a policy plan. Each container = its own transaction. A container that was touched or
        started since the plan was made is left alone (B92); while its offload runs this counts as a cancel."""
        ctx = self.ctx
        done = []
        for a in plan.actions:
            if cancel.cancelled:
                break
            c = ctx.row(a.container_id)
            token = _UnlessUsed(cancel, self.db, a)
            if token.used:
                done.append({"container": c["name"], "skipped": USED_MEANWHILE})
                continue
            if a.kind == "disposable":
                done.append(self._delete_disposables(c, reason))
                continue
            files = [r for r, _s in a.files]
            if a.complete:
                files += [r["rel"] for r in ctx.file_rows(c["id"], ("SYNCED",)) if r["type"] == "symlink"]
            rules = f"{a.rule}: " + {"rule2": "container already PARTIAL, largest files first",
                                      "rule3": "most evictable bytes among containers idle >= idle_days"}.get(a.rule, a.rule)
            try:
                r = self.offload_engine.offload(c["id"], files, who=who, reason=reason, rules=rules, cancel=token,
                                                oplog_kind=kind)
                if token.used and r.get("cancelled") and not r.get("files"):
                    r["skipped"] = USED_MEANWHILE
            except (Refused, VerifyMismatch) as e:
                done.append({"container": c["name"], "skipped": e.message})
                continue
            done.append(r)
        return {"actions": done, "notices": [n.kind for n in plan.notices], "freed_bytes": plan.freed_bytes,
                "shortfall_bytes": plan.shortfall_bytes}

    def _delete_disposables(self, c, reason: str) -> dict:
        ctx = self.ctx
        disp = json.loads(c["disp_json"] or "[]")
        if ctx.dry_run:
            ctx.oplog.record("auto", "auto_offload", f"dry-run: would delete disposable folders of {c['name']}: "
                             f"{', '.join(d[0] for d in disp)} ({reason})", container_id=c["id"], after={"dry_run": True})
            return {"container": c["name"], "dry_run": True, "disposables": [d[0] for d in disp]}
        hs = ctx.handles_fn(c["path"])
        if hs:
            return {"container": c["name"], "skipped": "in use"}
        if ctx.other_daemon():                       # Q2
            return {"container": c["name"], "skipped": "another daemon is using the area"}
        import shutil
        root = os.path.realpath(c["path"])
        freed = 0
        with window(c["path"]):
            for rel, b in disp:
                p = os.path.join(root, rel)
                if os.path.islink(p) or not os.path.realpath(p).startswith(root + os.sep) or not os.path.isdir(p):
                    continue
                shutil.rmtree(p, ignore_errors=True)
                freed += b
        ctx.db.update("containers", "id", c["id"], disp_bytes=0, disp_json="[]")
        ctx.oplog.record("auto", "auto_offload", f"{c['name']}: deleted disposable folders ({freed} bytes): {reason}; "
                         "a rebuild brings them back", container_id=c["id"])
        return {"container": c["name"], "disposables_freed": freed}

    def cmd_make_room(self, args, who) -> dict:
        self._need_area()
        if self.ctx.clock_guard.paused():                    # Q4: it picks by idle time, like the cleaner
            raise Refused(self.ctx.clock_guard.why(), code="clock_hold")
        need = int(args.get("bytes") or gb(float(args["gb"])))
        free = self.ctx.free_bytes()
        absolute = args.get("absolute", True)
        job = self._submit("cleaner", None, who, {"need": max(0, need - free) if absolute else need,
                                                  **({"want": need} if absolute else {}),
                                                  "reason": f"make-room {human(need)} requested (free {human(free)})"})
        return self._job_reply(job, args)

    # ---- verify (read-only) ---------------------------------------------------------------------------------------------
    def cmd_verify(self, args, who) -> dict:
        """Re-hash every local file and compare with the recorded hash, the live Drive MD5 and the manifest. Writes
        nothing. Runs on the worker so that no offload, restore or sync of the container runs at the same time."""
        self._need_area()
        if args.get("all"):
            ids = [r["id"] for r in self.db.q("SELECT id FROM containers WHERE managed=1 ORDER BY name")]
        else:
            ids = [self.ctx.resolve(args.get("container", ""))["id"]]
        job = self._submit("verify", None, who, {"ids": ids})
        return self._job_reply(job, {"wait": args.get("wait", 3600)})

    def _job_verify(self, job: Job) -> dict:
        from .verify import verify_container
        reps = []
        for cid in job.args["ids"]:
            if job.cancel.cancelled:
                break
            c = self.ctx.db.one("SELECT * FROM containers WHERE id=?", (cid,))
            if c is None:
                continue
            reps.append(verify_container(self.ctx, c))
        total: dict = {}
        for r in reps:
            for k, v in r["counts"].items():
                total[k] = total.get(k, 0) + v
        return {"ok": all(r["ok"] for r in reps), "containers": reps, "counts": total,
                "problems": sum(r["problems"] for r in reps)}

    # ---- the tick -----------------------------------------------------------------------------------------------------------------------
    def tick(self, *, force_scan: bool = False) -> dict:
        """One pass of the loop: scan, sync jobs, user-delete grace, cleaner check, daily chores."""
        with self._work:                                     # B82: it writes manifests and finishes Drive operations too
            return self._tick(force_scan)

    def _tick(self, force_scan: bool) -> dict:
        ctx = self.ctx
        rep: dict = {}
        ctx.check_live()
        ctx.clock_guard.observe(tick=True)                   # Q4, D58
        st = ctx.area.check()
        if not st.ok:
            self.state = "AREA_UNMOUNTED"
            self._area_notice()
            return {"area": st.to_dict()}
        self.state = "READY"
        self._area_notified = False
        ctx.clear_notice("area_unmounted")
        ctx.heartbeat.beat()                                 # Q2
        if not ctx.other_daemon():
            ctx.clear_notice("other_daemon")
        now = self.clock.now()
        if force_scan or now - self._last_scan >= self.cfg.activity.scan_interval_min * 60 or now < self._last_scan:
            self._last_scan = now
            rep["scan"] = self.scan_all()
        if now - self._last_pscan >= self.cfg.activity.process_scan_sec or now < self._last_pscan:
            self._last_pscan = now
            rep["process_scan"] = self.process_scan()
        self._set_back_over()                                # D75
        rep["hooks"] = self.hooks_reconcile()
        online = self._drive_up()
        if online:
            ctx.clear_notice("drive_unreachable")
            if self.ctx.cfg.mode.mode == "live":
                ctx.hooks.upload_dirty()
            rep["deletes"] = self.sync.propagate_user_deletes()
            self.sync.process_remote_deletes()
            self.recovery.recover_remote()
            for c in ctx.db.q("SELECT * FROM containers WHERE managed=1 AND state='LOCAL' AND attention IS NULL"):
                if ctx.db.scalar("SELECT COUNT(*) FROM files WHERE container_id=? AND state IN ('NEW','DIRTY')", (c["id"],), 0) \
                        or c["generation"] > c["manifest_gen"]:
                    try:
                        self._submit("sync", c["id"], "auto")
                    except Refused:
                        pass
        else:
            ctx.notice("drive_unreachable", "info", "Drive is unreachable: uploads queue, the cleaner is disabled")
        mono = self.clock.monotonic()
        if force_scan or self._last_cleaner is None or not 0 <= mono - self._last_cleaner < 60:
            self._last_cleaner = mono
            rep["cleaner"] = self.cleaner_check(online)
        if now - self._last_daily >= DAY or not self._last_daily or now < self._last_daily:     # B74: clock set back
            self._last_daily = now
            rep["daily"] = self.daily()
        elif self._purge_waiting and online and not ctx.clock_guard.paused():
            rep["history"] = self.purge_history()
        return rep

    def _drive_up(self) -> bool:
        try:
            return self.ctx.store.reachable()
        except Exception:
            return False

    def scan_all(self) -> dict:
        ctx = self.ctx
        out = {"containers": 0, "new_containers": [], "blocked": [], "moves": []}
        out["moves"] = self.catalog.detect_moves()
        for col in ctx.db.q("SELECT * FROM collections WHERE active=1"):
            r = self.catalog.scan_collection(col)
            out["new_containers"] += r["created"]
            out["blocked"] += r["blocked"]
        for c in ctx.db.q("SELECT * FROM containers WHERE managed=1"):
            try:
                res = scan_container(ctx.db, ctx.journal, ctx.cfg, ctx.clock, c)
            except OSError:
                continue
            out["containers"] += 1
            if res.mass_delete:
                ctx.notice("mass_delete", "urgent", f"{c['name']}: a large share of its files vanished at once; nothing was "
                           "propagated to Drive. Restore from Drive or confirm the deletion (resolve).", container_id=c["id"])
            if res.problems and not res.skipped_locked:
                bad = res.problems.get("bad_name")
                if bad:
                    ctx.notice("bad_names", "info", f"{c['name']}: some file names cannot be kept on Drive as they are (invalid UTF-8, control "
                               "characters, U+201B, or two names that differ only by Unicode normal form); they are not "
                               "synced and the container is not offloaded until they are renamed",
                               container_id=c["id"], data={"names": bad[:5]})
            if not res.skipped_locked and not res.root_missing:
                self.catalog.reconcile_pin(ctx.row(c["id"]))
        self.recovery.reconcile_locks()
        self.catalog.check_names()                           # B42: after the renames were followed
        for r in ctx.db.q("SELECT id FROM containers WHERE managed=1"):
            ctx.journal.recompute_container_state(r["id"])
        return out

    def process_scan(self) -> int:
        """Sample /proc (the tick calls this; it runs about once every process_scan_sec). A container in use gets
        last_active = now, written at most once every LAST_ACTIVE_WRITE_S per container: idle is counted in days, so
        a 10-minute resolution costs nothing and spares the disk a write a minute. Reads leave no trace on a
        noatime mount; this sample is how a game that is only read counts as used (D46)."""
        ctx = self.ctx
        hidx = self.handles_index()
        now = self.clock.now()
        n = 0
        for cid in hidx:
            r = ctx.db.one("SELECT last_active FROM containers WHERE id=?", (cid,))
            if r is not None and (r["last_active"] is None or now - r["last_active"] >= LAST_ACTIVE_WRITE_S
                                  or r["last_active"] > now):
                ctx.db.update("containers", "id", cid, last_active=now)
                n += 1
        return len(hidx)

    def cleaner_check(self, online: bool) -> dict:
        ctx = self.ctx
        if self.clock_hold:
            return {"skipped": "clock_hold"}
        if not online:
            return {"skipped": "offline"}
        _size, _free = ctx.space()
        free = ctx.free_bytes()
        need = cleaner_need(free, gb(self.cfg.eviction.low_free_gb), gb(self.cfg.eviction.target_free_gb))
        out = {"free": free, "need": need}
        if need > 0:
            try:
                j = self._submit("cleaner", None, "auto", {"need": need, "reason": f"free space {human(free)} below "
                                 f"low_free_gb {self.cfg.eviction.low_free_gb:g} GB, need {human(need)}"})
                out["job"] = j.id
            except Refused:
                out["skipped"] = "already_queued"
        elif self.cfg.quotas:
            qp = plan_quota(self.views(), self.params())
            if qp.actions or qp.notices:
                try:
                    j = self._submit("quota", None, "auto", {})
                    out["quota_job"] = j.id
                except Refused:
                    pass
        pw = pinned_warning(self.views(), ctx.space()[0], self.cfg.keep.pinned_warn_pct)
        if pw:
            ctx.notice("pinned_warn", "info", pw.message, data=pw.data)
        return out

    def enforce_quotas_soon(self) -> None:
        if self.cfg.quotas:
            try:
                self._submit("quota", None, "auto", {})
            except Refused:
                pass

    def daily(self) -> dict:
        ctx = self.ctx
        out = {"oplog_pruned": ctx.oplog.prune(self.cfg.log.log_keep_days)}
        if ctx.store.reachable():
            out["history"] = self.purge_history()
            self.backup_state(quiet=True)
        return out

    def purge_history(self) -> dict:
        ctx = self.ctx
        self._purge_waiting = False                          # a purge that fails waits for the next day, as before
        rep = ctx.store.purge(dry_run=ctx.dry_run)
        self._purge_waiting = rep["paused"]
        if rep["warn"]:
            ctx.notice("history_usage", "info", "Drive history usage is above 80% of max_gb and auto_purge is "
                       f"{'off' if not self.cfg.history.auto_purge else 'unable to free more (newest versions are kept)'}")
        return rep

    def backup_state(self, quiet: bool = False) -> bool:
        """Copy the state DB to Drive (`<area-id>/_state/state.db`); the old copy goes to history like any overwrite."""
        ctx = self.ctx
        if ctx.dry_run or not ctx.area_id:
            return False
        tmp = os.path.join(self.paths.state_dir, "state-backup.db")
        try:
            os.makedirs(self.paths.state_dir, exist_ok=True)
            if os.path.exists(tmp):
                os.unlink(tmp)
            dst = sqlite3.connect(tmp)
            with ctx.db.lock:
                ctx.db.conn.backup(dst)
            dst.execute("DELETE FROM uploads")       # D70: they name what THIS daemon was about to create; in a backup
            dst.commit()                             # put back later they could name a file recorded long since
            dst.close()
            md5 = md5_file(tmp)
            ctx.store.put_file(tmp, "_state/state.db", md5=md5, size=os.path.getsize(tmp))
            return True
        except (RemoteError, Offline, OSError):
            return False
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    # ---- sync commands ----------------------------------------------------------------------------------------------------------------
    def cmd_sync(self, args, who) -> dict:
        """Sync one container (or all with pending changes) now, ignoring the settle period. Runs on the caller's thread, but
        never beside the worker (B82): it waits for the job or tick in hand, container by container."""
        ctx = self.ctx
        self._need_area()
        ids = [ctx.resolve(args["container"])["id"]] if args.get("container") else \
            [r["id"] for r in ctx.db.q("SELECT id FROM containers WHERE managed=1 AND state='LOCAL'")]
        scan = args.get("scan", True)
        out = {}
        for cid in ids:
            with self._turn(f"{ctx.row(cid)['name']} was not synced", {"synced": out}):
                if scan:
                    scan_container(ctx.db, ctx.journal, ctx.cfg, ctx.clock, ctx.row(cid))
                out[ctx.row(cid)["name"]] = self.sync.sync_container(cid, force=bool(args.get("force", True))).to_dict()
        return {"synced": out}

    def cmd_scan(self, args, who) -> dict:
        self._need_area()
        with self._turn("nothing was scanned"):
            return self.scan_all()

    def cmd_tick(self, args, who) -> dict:
        return self.tick(force_scan=bool(args.get("force")))

    # ---- log, undo -----------------------------------------------------------------------------------------------------------------------
    def cmd_log(self, args, who) -> dict:
        ctx = self.ctx
        since = args.get("since")
        if isinstance(since, str):
            since = self.clock.now() - _parse_age(since)
        cid = ctx.resolve(args["container"], managed=False)["id"] if args.get("container") else None
        entries = ctx.oplog.list(since=since, container_id=cid, kind=args.get("kind"), who=args.get("who"),
                                 limit=int(args.get("limit", 200)))
        out = {"entries": entries}
        if args.get("txns"):
            out["txns"] = [dict(t) for t in ctx.db.q("SELECT * FROM txns ORDER BY id DESC LIMIT ?", (int(args.get("limit", 200)),))]
        return out

    def cmd_undo(self, args, who) -> dict:
        ctx = self.ctx
        e = ctx.oplog.get(int(args["id"]))
        if e is None:
            raise Refused("no such log entry", code="not_found")
        if e["undone_by"] is not None:
            raise Refused(f"entry {e['id']} was already undone by entry {e['undone_by']}", code="already_undone")
        if not e["undo_json"]:
            raise Refused("this entry cannot be undone", code="not_undoable")
        r = json.loads(e["undo_json"])
        op = r["op"]
        if op not in UNDOABLE_OPS:
            raise Refused(f"cannot undo '{op}'", code="not_undoable")
        cid = r.get("container")
        if op in ("offload", "restore"):
            if op == "restore":
                m = self.ctx.db.one("SELECT 1 FROM containers WHERE id=?", (cid,))
                if not m:
                    raise Refused("unknown container", code="not_found")
                # the Drive copy must still be there (history retention may have removed what the undo needs)
                try:
                    ctx.store.read_json(manifest_rel(ctx.row(cid)["drive_path"]))
                except RemoteError:
                    raise Refused("the Drive copy is no longer available (history retention passed?)", code="undo_unavailable")
            inner = {"container": cid, "_undo_of": e["id"], "force": True, "confirm_large": True, "wait": args.get("wait")}
            res = self.cmd_offload(inner, who) if op == "offload" else self.cmd_restore(inner, who)
            return {"undone": e["id"], "async": True, **res}
        # what runs on this thread takes its turn (B89); the two above are jobs, and who holds the turn must not wait for a job
        if cid and op in ("unmark", "mark", "move"):
            self._refuse_if_queued(cid)
        with self._turn(f"entry {e['id']} was not undone", area=op not in ("pin", "unpin")):
            return self._undo_now(e["id"], who)

    def _undo_now(self, entry: int, who) -> dict:
        """The undo itself; the caller has the turn. Asked again: the entry may have been undone during the wait."""
        ctx = self.ctx
        e = ctx.oplog.get(entry)
        if e["undone_by"] is not None:
            raise Refused(f"entry {e['id']} was already undone by entry {e['undone_by']}", code="already_undone")
        r = json.loads(e["undo_json"])
        op, cid = r["op"], r.get("container")
        if cid and op in ("unmark", "mark", "move"):
            self._refuse_if_queued(cid)
        if op == "unmark":
            self.catalog.unregister(cid, who=who, log=False)
            inverse = {"op": "mark", "container": cid}
            summary = f"undo of #{e['id']}: container unmarked"
        elif op == "mark":
            self.catalog.remanage(cid, who, log=False)
            inverse = {"op": "unmark", "container": cid}
            summary = f"undo of #{e['id']}: container marked again"
        elif op == "pin":
            self.catalog.keep(cid, who, log=False)
            inverse = {"op": "unpin", "container": cid}
            summary = f"undo of #{e['id']}: pinned"
        elif op == "unpin":
            self.catalog.unkeep(cid, who, log=False)
            inverse = {"op": "pin", "container": cid}
            summary = f"undo of #{e['id']}: unpinned"
        elif op == "move":
            cur = ctx.row(cid)["path"]
            self.catalog.move_back(cid, r["to"], who)
            inverse = {"op": "move", "container": cid, "to": cur}
            summary = f"undo of #{e['id']}: moved back to {r['to']}"
        else:
            raise Refused(f"cannot undo '{op}'", code="not_undoable")
        nid = ctx.oplog.record(who, "undo", summary, container_id=cid, undo=inverse, undoes=e["id"])
        ctx.db.update("oplog", "id", e["id"], undone_by=nid)
        ctx.state_changed(cid)
        return {"undone": e["id"], "entry": nid, "summary": summary}

    def _link_undo(self, job: Job) -> None:
        """An undo that ran as a job (offload / restore reversal): link its log entry to the one it undid."""
        ctx = self.ctx
        oid = job.args["undo_of"]
        txn = (job.result or {}).get("txn")
        if not txn:
            return
        e = ctx.db.one("SELECT id FROM oplog WHERE txn_id=? AND kind='undo' ORDER BY id DESC", (txn,))
        if e:
            ctx.db.update("oplog", "id", e["id"], undoes=oid)
            ctx.db.update("oplog", "id", oid, undone_by=e["id"])

    # ---- Drive history ------------------------------------------------------------------------------------------------------------------------
    def cmd_history_list(self, args, who) -> dict:
        ctx = self.ctx
        self._need_area()
        prefix = path = None
        if args.get("container"):
            c = ctx.resolve(args["container"], managed=False)
            prefix = c["drive_path"] + "/"
            if args.get("path"):
                path, prefix = f"{c['drive_path']}/{args['path']}", None
        elif args.get("path"):
            path = args["path"]
        vs = ctx.store.versions(path=path, prefix=prefix)
        usage = sum(v.size for v in ctx.store.versions())
        return {"versions": [v.to_dict() for v in vs], "usage_bytes": usage, "max_bytes": gb(self.cfg.history.max_gb),
                "keep_days": self.cfg.history.keep_days, "auto_purge": self.cfg.history.auto_purge}

    def cmd_history_restore(self, args, who) -> dict:
        """Put a version from the history back on Drive (and on the disk). Runs on the caller's thread, but never beside the
        worker (B84): both would move the live copy to the history and write the same name. What can be refused is refused
        at once; after the wait for its turn everything is looked up and asked again."""
        ctx = self.ctx
        self._need_area()
        at = args.get("at")
        if isinstance(at, str):                            # before the wait: "30s" counts from the moment it was typed
            at = self.clock.now() - _parse_age(at) if at.endswith(("d", "h", "m", "s")) and at[:-1].replace(".", "").isdigit() else float(at)
        c, f, rel, path = self._history_target(args)
        asked = self._local_sign(c, rel)                     # B90: what the user said may be replaced
        if args.get("replace_local") and (asked is not None or f is not None and f["state"] in ("SYNCED", "DIRTY", "NEW")):
            self._refuse_if_held(c, rel, "when it was typed")    # B96: before the wait, and in dry-run too
        if ctx.dry_run:
            return {"dry_run": True, "message": "dry-run: the current Drive copy would move to history and the chosen "
                    "version would be put back", "path": path}
        with self._turn(f"{rel} in {c['name']}: nothing was restored"):
            return self._history_restore(args, who, at, self._refuse_if_changed(c["id"], rel, asked))

    def _local_sign(self, c, rel: str):
        """The `sign` of the file at that name. None: no file (or a locked folder)."""
        try:
            return sign(os.lstat(os.path.join(c["path"], rel) if c["kind"] == "dir" else c["path"]))
        except OSError:
            return None

    def _refuse_if_changed(self, cid: str, rel: str, asked):
        """B90: a `history-restore` that has its turn now, perhaps after a long wait. Another file at that name than when it was
        typed, or none any more: the user confirmed replacing something else. Gone because hotswap offloaded it meanwhile
        (verified on Drive first) is no change of the user's. Returns the sign of the file that may be replaced."""
        ctx = self.ctx
        c = ctx.row(cid)
        now = self._local_sign(c, rel)
        if now == asked:
            if now is None and c["locked"] and c["kind"] == "dir":      # only the daemon can look into it
                with window(c["path"]):
                    return self._local_sign(c, rel)
            return now
        if now is None:
            f = ctx.db.one("SELECT state FROM files WHERE container_id=? AND rel=?", (cid, rel))
            if c["locked"] or f is not None and f["state"] == "EVICTED":
                with window(c["path"]) if c["kind"] == "dir" else _Null():
                    return self._local_sign(c, rel)
        raise Refused(f"{rel} in {c['name']}: the file changed meanwhile, while this waited for its turn. Nothing was restored, "
                      "uploaded or moved. Ask again if you still want the older version.", code="file_changed",
                      data={"path": rel})

    def _holders(self, c, rel: str) -> list:
        """B96 (D85): the programs that hold the file at `rel` itself: open, mapped or run from it. A working folder in the
        container, or another file of it, does not count. Found by the path /proc shows, or for a program in another mount
        namespace by the inode (D47)."""
        path = os.path.join(c["path"], rel) if c["kind"] == "dir" else c["path"]
        real = os.path.realpath(path)
        try:
            ino = os.lstat(path).st_ino
        except OSError:                                      # a locked folder: the inode the database knows
            r = self.ctx.db.one("SELECT inode FROM files WHERE container_id=? AND rel=?", (c["id"], rel))
            ino = r["inode"] if r else 0
        return [h for h in self.ctx.handles_fn(c["path"])
                if h.kind != "cwd" and (h.target == real or ino and h.ino == ino)]

    def _refuse_if_held(self, c, rel: str, when: str) -> None:
        """B96 (D85): refuse while a program holds the file that would be replaced, and name it, as an offload does."""
        hs = self._holders(c, rel)
        if hs:
            raise Refused(f"{rel} in {c['name']} is open in {describe(hs)}: nothing was restored. A program that keeps the "
                          "file open would write its next save into the old file, and that save would be lost. Close the "
                          f"program, then ask again (checked {when}).", code="in_use",
                          data={"path": rel, "handles": [h.__dict__ for h in hs[:5]]})

    def _history_target(self, args):
        """(container, file record or None, path inside the container, path on Drive) of a history-restore, or Refused."""
        ctx = self.ctx
        if not isinstance(args.get("path"), str):
            raise Refused("path is required", code="bad_request")
        try:
            split_rel(args["path"])                       # B18: no '..', '.', empty or absolute components
        except UnsafePath:
            raise Refused(f"not a plain relative path: {args['path']!r}", code="bad_request")
        if args.get("container"):
            c = ctx.resolve(args["container"], managed=False)
            rel = args["path"]
            path = f"{c['drive_path']}/{rel}"
        else:
            path = args["path"]
            c = ctx.db.one("SELECT * FROM containers WHERE substr(?, 1, length(drive_path) + 1) = drive_path || '/'", (path,))
            if c is None:
                raise Refused("that path does not belong to a known container", code="not_found")
            rel = path[len(c["drive_path"]) + 1:]
        self._refuse_if_queued(c["id"])
        f = ctx.db.one("SELECT * FROM files WHERE container_id=? AND rel=?", (c["id"], rel))
        if f and f["state"] in ("SYNCED", "DIRTY", "NEW") and not args.get("replace_local"):
            if c["locked"]:
                raise Refused("the container is locked with this file still present; confirm with replace_local",
                              code="needs_confirmation")
            raise Refused(f"{rel} exists locally in {c['name']}; the local file would be replaced. Confirm with replace_local.",
                          code="needs_confirmation", data={"path": rel})
        return c, f, rel, path

    def _history_restore(self, args, who, at, seen) -> dict:
        """The restore itself; the caller has the turn. `seen`: the sign of the local file that may be replaced."""
        ctx = self.ctx
        c, f, rel, path = self._history_target(args)
        local_present = bool(f and f["state"] in ("SYNCED", "DIRTY", "NEW") and not c["locked"])
        confirmed = bool(args.get("replace_local"))
        if confirmed and seen is not None:
            self._refuse_if_held(c, rel, "when its turn came")   # B96: before anything on Drive moves
        held: list = []

        def busy():                                          # B96: the last look at /proc, right before the rename
            held[:] = self._holders(c, rel)
            return bool(held)
        v = ctx.store.restore_version(path, version=args.get("version"), at=at, container_id=c["id"])
        entry = ctx.store.stat(path)
        with ctx.db.tx():
            if f is None:
                ctx.db.exec("INSERT INTO files(container_id,rel,state,type,size,mtime_ns,inode,mode,drive_md5) "
                            "VALUES(?,?,?,?,?,?,0,420,?)", (c["id"], rel, "EVICTED" if c["state"] != "LOCAL" else "NEW",
                                                            "file", entry.size, 0, entry.md5))
                f = ctx.db.one("SELECT * FROM files WHERE container_id=? AND rel=?", (c["id"], rel))
            else:
                ctx.db.update("files", "id", f["id"], size=entry.size, drive_md5=entry.md5)
            ctx.db.update("containers", "id", c["id"], generation=c["generation"] + 1)
        replaced_local = False
        local_outcome = None
        if local_present or confirmed and f["state"] in ("SYNCED", "DIRTY", "NEW"):
            local_outcome = self._replace_local(c, f, entry, replace=confirmed, seen=seen, busy=busy)
        elif f["state"] == "NEW" and c["state"] == "LOCAL":
            local_outcome = self._replace_local(c, f, entry, replace=False)
        elif c["state"] == "LOCAL" and f["state"] in ("USER_DELETED",):
            local_outcome = self._replace_local(c, f, entry, replace=False)
        replaced_local = local_outcome in ("placed", "same")
        if local_outcome in ("changed", "in_use"):
            self._kept_the_save(c, f, rel, v, entry, who, held if local_outcome == "in_use" else None)
        self.sync.write_manifest(ctx.row(c["id"]))
        ctx.oplog.record(who, "history_restore", f"{rel} in {c['name']} put back from history version {v.version}",
                         container_id=c["id"], subject=rel, after={"version": v.version, "md5": entry.md5})
        return {"restored": rel, "version": v.version, "container": c["name"], "replaced_local": replaced_local,
                "local_outcome": local_outcome, "next_restore_downloads_it": not replaced_local and c["state"] != "LOCAL"}

    def _kept_the_save(self, c, f, rel: str, v, entry, who, held=None) -> None:
        """B91: the file was saved (or deleted) while the older version was fetched, so nothing on the disk was replaced. On
        Drive the older version is live by now and the copy before it is in the history; the next sync uploads the save and
        moves the older version back to the history. DIRTY at once: a save that keeps size and date is not seen by a scan.
        B96: the same when a program opened the file meanwhile (`held`: the handles found by the last look)."""
        ctx = self.ctx
        why = (f"{describe(held)} opened the file while version {v.version} was fetched" if held else
               f"the file changed while version {v.version} was fetched")
        with ctx.db.tx():
            if ctx.db.one("SELECT state FROM files WHERE id=?", (f["id"],))["state"] == "SYNCED":
                ctx.journal.set_file_state(f["id"], "DIRTY")
            ctx.oplog.record(who, "history_restore", f"{rel} in {c['name']}: {why}, so the local file was kept; the next sync "
                             "uploads it", container_id=c["id"],
                             subject=rel, after={"version": v.version, "md5": entry.md5, "kept_local": True})
        try:
            self.sync.write_manifest(ctx.row(c["id"]))
        except (RemoteError, Offline):
            pass                                             # the generation is ahead of it: the next tick writes it
        if held:
            raise Refused(f"{rel} in {c['name']}: {describe(held)} opened the file while the older version was being fetched. "
                          "Your file was kept and nothing on this computer was replaced. The next sync puts your file on Drive; "
                          "the older version stays in the history. Close the program, then ask again if you still want the "
                          "older version.", code="in_use",
                          data={"path": rel, "kept_local": True, "handles": [h.__dict__ for h in held[:5]]})
        raise Refused(f"{rel} in {c['name']}: the file changed while the older version was being fetched. Your file was kept and "
                      "nothing on this computer was replaced. The next sync puts your file on Drive; the older version stays "
                      "in the history. Close the program that writes the file, then ask again if you still want the older "
                      "version.", code="file_changed", data={"path": rel, "kept_local": True})

    def _replace_local(self, c, f, entry, *, replace: bool, seen=None, busy=None) -> str:
        """Download the restored Drive version to the local name (stage, verified, then placed). An existing local
        file is replaced only when the user confirmed it (`replace`); otherwise a file that appeared since the last
        scan is kept (B9), and nothing is written through a symlinked folder (B8). `seen`: the sign of the file that was
        confirmed; any other one is kept too (B91). `busy`: asked right before the rename whether a program holds the file
        (B96). Returns the place() outcome."""
        ctx = self.ctx
        stage = os.path.join(ctx.stage_dir, "hist")
        os.makedirs(stage, exist_ok=True)
        tmp = os.path.join(stage, f"{f['id']}.part")
        ctx.store.download(f"{c['drive_path']}/{f['rel']}", tmp)
        if md5_file(tmp) != entry.md5:
            os.unlink(tmp)
            raise VerifyMismatch("downloaded history version does not match")
        base, rel = (c["path"], f["rel"]) if c["kind"] == "dir" else (os.path.dirname(c["path"]), os.path.basename(c["path"]))
        with window(c["path"]) if c["kind"] == "dir" else _Null():
            outcome, st = place(tmp, base, rel, want_md5=entry.md5, replace=replace,
                                **({"expect": seen, "busy": busy} if replace else {}))
        if outcome in ("changed", "in_use"):
            return outcome
        if outcome not in ("placed", "same"):
            ctx.notice("restore_conflict", "urgent", f"{c['name']}: {f['rel']} was not replaced locally ("
                       f"{'an entry appeared at that name' if outcome == 'conflict' else 'its folder is a symlink'}); "
                       "the Drive copy holds the restored version", container_id=c["id"])
            return outcome
        ctx.db.update("files", "id", f["id"], size=st.st_size, mtime_ns=st.st_mtime_ns, inode=st.st_ino,
                      local_md5=entry.md5, drive_md5=entry.md5, verified_at=ctx.clock.now(), error=None, deleted_at=None)
        cur = ctx.db.one("SELECT state FROM files WHERE id=?", (f["id"],))["state"]
        if cur != "SYNCED":
            ctx.db.update("files", "id", f["id"], state="SYNCED")      # content now equals Drive by construction
        return outcome

    # ---- rebuild, resolve, notices, reload, doctor -------------------------------------------------------------------------------------------------
    def cmd_rebuild(self, args, who) -> dict:
        if args.get("dry", False):
            return self.rebuilder.rebuild(apply=False, who=who)      # only reads
        with self._turn("nothing was rebuilt"):
            return self.rebuilder.rebuild(apply=True, who=who)

    def cmd_resolve(self, args, who) -> dict:
        ctx = self.ctx
        action = args.get("action")
        if action == "clock-ok":                             # D60: about the clock, not about one container
            done = ctx.clock_guard.confirm(who)
            if done is None:
                raise Refused("there is no unconfirmed clock jump to confirm", code="bad_state")
            return done
        if not args.get("container"):
            raise Refused(f"'resolve --action {action}' needs a container", code="bad_request")
        c = self._resolvable(args["container"])
        with self._turn(f"{c['name']} was not resolved"):
            try:
                res = self._resolve(self._resolvable(c["id"]), action, who)
            finally:
                self.catalog.check_names()                   # B42: a cleared reason must not leave a bad name unflagged
        # `restore` is a job: its answer may wait for it, and the worker needs the turn to run it
        return self._job_reply(res, args) if isinstance(res, Job) else res

    def _resolvable(self, ref: str):
        c = self.ctx.resolve(ref)
        if not c["attention"]:
            raise Refused("this container does not need attention", code="bad_state")
        self._refuse_if_queued(c["id"])
        return c

    def _resolve(self, c, action, who) -> "dict | Job":
        """One action; the caller has the turn."""
        ctx = self.ctx
        reason = c["attention"]
        if reason == "bad_folder_name":
            raise Refused(c["last_error"] or "rename the folder or unregister it", code="bad_request")
        if action == "rewrite_manifest":
            return self._rewrite_manifest(c, who)
        if action == "restore":
            if reason not in ("mass_delete", "root_missing", "lost_files", "unverified_files"):
                raise Refused(f"'restore' does not apply to {reason}", code="bad_request")
            if reason == "root_missing":
                if c["kind"] == "dir" and not os.path.isdir(c["path"]):
                    os.makedirs(c["path"], exist_ok=True)         # an empty root to restore into
                    st0 = os.lstat(c["path"])
                    ctx.db.update("containers", "id", c["id"], dev=st0.st_dev, inode=st0.st_ino)
                for r in ctx.db.q("SELECT id,rel FROM files WHERE container_id=? AND state IN ('SYNCED','DIRTY')", (c["id"],)):
                    p = os.path.join(c["path"], r["rel"]) if c["kind"] == "dir" else c["path"]
                    if not os.path.lexists(p):
                        ctx.journal.set_file_state(r["id"], "USER_DELETED", deleted_at=ctx.clock.now())
            ctx.db.update("containers", "id", c["id"], attention=None)
            job = self._submit("restore", c["id"], who, {"include_user_deleted": True, "reason": f"resolve: restore after {reason}"})
            ctx.oplog.record(who, "resolve", f"{c['name']}: chose to restore from Drive ({reason})", container_id=c["id"])
            return job
        if action == "confirm_delete":
            if reason == "root_missing":
                ctx.db.update("containers", "id", c["id"], attention=None, managed=0)
                ctx.journal.begin_txn("REMOTE_DELETE", c["id"], who=who, reason=f"deletion of {c['name']} confirmed",
                                      rules="user_confirmed", rows=[(c["drive_path"], 0, None)],
                                      due_at=ctx.clock.now() + self.cfg.sync.delete_grace_hours * 3600,
                                      params={"whole_container": True, "drive_path": c["drive_path"]}, dry_run=ctx.dry_run)
            else:
                ctx.db.update("containers", "id", c["id"], attention=None)
            ctx.oplog.record(who, "resolve", f"{c['name']}: deletion confirmed ({reason}); Drive copy goes to history after "
                             "the grace period", container_id=c["id"])
            return {"container": c["name"], "confirmed": True}
        if action in ("reupload", "clear"):
            if action == "reupload":
                for r in ctx.db.q("SELECT id FROM files WHERE container_id=? AND state='SYNCED' AND error IS NOT NULL", (c["id"],)):
                    ctx.journal.set_file_state(r["id"], "DIRTY")
            ctx.db.update("containers", "id", c["id"], attention=None)
            ctx.oplog.record(who, "resolve", f"{c['name']}: {action} ({reason})", container_id=c["id"])
            return {"container": c["name"], "action": action}
        raise Refused("action must be restore, confirm_delete, reupload, clear or rewrite_manifest", code="bad_request")

    def _rewrite_manifest(self, c, who: str) -> dict:
        """Q5: the manifest of an offloaded container is gone from Drive (deleted there by hand): write it again from the
        database. Only ever on request. Files that really are missing become LOST at the next restore."""
        ctx = self.ctx
        cid, name = c["id"], c["name"]
        if c["state"] not in ("OFFLOADED", "PARTIAL"):
            raise Refused(f"{name} is {c['state']}: rewrite_manifest is for an offloaded or partly offloaded container "
                          "(a local one gets its manifest from the next sync)", code="bad_state")
        if c["attention"] != "manifest_missing":
            raise Refused(f"'rewrite_manifest' does not apply to {c['attention']}", code="bad_request")
        self._need_area()
        if ctx.dry_run:                                      # dry-run may add Drive objects: not this one
            raise Refused("dry-run: the manifest is not written. Run this in live mode (see `hotswap go-live`).",
                          code="dry_run")
        hs = ctx.handles_fn(c["path"]) or self.handles_index().get(cid)
        if hs:
            raise Refused(f"{name} is in use by {describe(hs)}", code="in_use")
        if not ctx.store.reachable():
            raise Offline("Drive is unreachable: the manifest cannot be written and checked")
        ctx.busy[cid] = "resolve"
        try:
            missing, differs = self._check_listing(c)
            md5 = self.sync.write_manifest(c, verify=True)
        finally:
            ctx.busy.pop(cid, None)
        now_c = ctx.row(cid)
        rows = [r for r in ctx.file_rows(cid) if r["type"] == "file"]
        ctx.oplog.record(who, "resolve", f"{name}: manifest written again from the database and checked on Drive "
                         f"({len(missing)} file(s) missing there, {len(differs)} different)", container_id=cid,
                         after={"md5": md5, "missing": missing[:50], "differs": differs[:50]})
        return {"container": name, "action": "rewrite_manifest", "files": len(rows), "md5": md5,
                "missing_on_drive": missing, "differs_on_drive": differs, "state": now_c["state"],
                "attention": now_c["attention"],
                "next": f"run `hotswap restore {name}`" + ("; the files listed as missing will be marked LOST"
                                                           if missing or differs else "")}

    def _check_listing(self, c) -> tuple[list, list]:
        """Does the database describe what is in this container's Drive folder? Refuse with the reason when it does not:
        a manifest written from the wrong database (or for the wrong folder) would be worse than none. Returns the
        offloaded files that are not on Drive, and those that are there with other content."""
        ctx = self.ctx

        def no(why: str):
            raise Refused(f"{c['name']}: not writing the manifest: {why}", code="listing_mismatch")

        live: dict = {}
        for e in ctx.store.lsjson(c["drive_path"], recursive=True):
            if e.is_dir or e.path.endswith(SCRATCH_SUFFIX):
                continue
            if e.path in live:
                no(f"two objects on Drive have the name {e.path}")
            live[e.path] = e
        old = live.pop(MANIFEST, None)
        rows = {r["rel"]: r for r in ctx.file_rows(c["id"])}
        if not rows:
            no("the database has no files for this container")
        unknown = sorted(set(live) - set(rows))
        if unknown:                                          # a leftover upload, or a file this database forgot
            no(f"Drive holds {len(unknown)} object(s) the database does not know: {', '.join(unknown[:5])}. Look at "
               f"them in {ctx.store.p(c['drive_path'])}; if you do not need them, move them out of that folder and run "
               "this again")

        def same(r) -> bool:
            e = live.get(r["rel"])
            return e is not None and e.size == r["size"] and e.md5 == r["drive_md5"]

        expected = [r for r in rows.values() if r["type"] == "file" and r["drive_md5"] and r["rel"] not in MARKERS
                    and r["state"] in ("SYNCED", "EVICTING", "EVICTED", "RESTORING", "LOST", "UNVERIFIED")]
        if expected and not any(same(r) for r in expected):
            no(f"none of the {len(expected)} file(s) the database expects on Drive is there as recorded")
        if old is not None:                                  # unreadable, or put back by hand since the flag
            try:
                man = ctx.store.read_json(manifest_rel(c["drive_path"]))
            except ValueError:
                man = None
            if isinstance(man, dict):
                if man.get("container_id") != c["id"]:
                    no("the manifest now on Drive belongs to another container")
                if isinstance(man.get("generation"), int) and man["generation"] > c["generation"]:
                    no(f"the manifest now on Drive is newer than the database (generation {man['generation']} against "
                       f"{c['generation']})")
        gone = [r for r in rows.values() if r["type"] == "file" and r["state"] in ("EVICTED", "RESTORING", "LOST")]
        return (sorted(r["rel"] for r in gone if r["rel"] not in live),
                sorted(r["rel"] for r in gone if r["rel"] in live and not same(r)))

    def cmd_notices(self, args, who) -> dict:
        rows = self.db.q("SELECT * FROM notices WHERE delivered=0 ORDER BY id")
        out = [dict(r) for r in rows]
        if args.get("ack"):                                  # B93: only what this answer shows. A notice that says something
            with self.db.tx():                               # new by now keeps its id, so its time and text count too
                for n in out:
                    self.db.exec("UPDATE notices SET delivered=1 WHERE id=? AND ts=? AND message=?",
                                 (n["id"], n["ts"], n["message"]))
        return {"notices": out}

    def cmd_reload(self, args, who) -> dict:
        """A bad value stops the reload and keeps the old settings, with a notice naming the line."""
        try:
            new = load_config(self.config_path, live_allowed=True)
            if new.mode.mode == "live":
                v = golive.judge(self.db.get_meta(golive.RECORD_KEY), new, self.ctx.remote)
                if not v.ok and not v.safety:
                    raise ConfigError(f'mode = "live" is not allowed: {v.why} (see `hotswap go-live`)', key="mode")
                if not v.ok:                         # D34: the new settings apply, in dry-run (never live with them)
                    new = self.ctx.held_back(new, v)
        except ConfigError as e:
            self.ctx.notice("bad_config", "urgent", f"config not reloaded: {e.message}", data={"line": e.line})
            raise Refused(f"config not reloaded, old settings kept: {e.message}", code="bad_config",
                          data={"line": e.line, "key": e.key})
        self.ctx.set_config(new)
        self.ctx.clear_notice("bad_config")
        return {"reloaded": True, "mode": new.mode.mode}

    # ---- go-live (D33) ---------------------------------------------------------------------------------------------------
    def cmd_go_live(self, args, who) -> dict:
        if args.get("revoke"):
            return self._revoke_live(who)
        if self.cfg.mode.mode == "live":
            return {"live": True, "already": True, "record": self.db.get_json(golive.RECORD_KEY)}
        drive_up = self._drive_up()                            # the probe and `rclone version` run outside the job lock
        vers = golive.versions(self.db, self.ctx.remote)
        with self._jl:                                         # no job can start between the checks and the switch
            checks = golive.preflight(self, drive_up=drive_up, unit_file=self.unit_file)
            listed = [c.to_dict() for c in checks]
            failed = [c for c in checks if not c.ok]
            if args.get("check"):
                return {"live": False, "ready": not failed, "checks": listed}
            if failed:
                raise Refused("go-live refused, nothing was changed:\n" +
                              "\n".join(f"  - {c.name}: {c.detail}" for c in failed),
                              code="preflight_failed", data={"checks": listed})
            record = golive.make_record(self.cfg, self.clock.now(), vers, by=who,
                                        dry_run=self.db.get_json(golive.DRY_RUN_KEY))
            changes = self._live_changes()
            self.db.set_json(golive.RECORD_KEY, record)        # record first: alone it changes nothing
            try:
                golive.rewrite_mode(self.config_path, "live")
                self.ctx.set_config(load_config(self.config_path, live_allowed=True))
            except (OSError, ValueError, ConfigError) as e:
                self.db.set_meta(golive.RECORD_KEY, None)
                raise Refused(f"go-live stopped, still in dry-run: {e}", code="go_live_failed")
        self.ctx.clear_notice("live_refused")
        self.ctx.oplog.record(who, "go_live", "hotswap is live: offloads delete verified local files; hooks run",
                              after={"config_hash": record["config_hash"], "versions": vers})
        return {"live": True, "record": record, "checks": listed, "changes": changes,
                "not_checked": list(golive.NOT_CHECKED), "config": self.config_path}

    def _live_changes(self) -> list:
        """What is different from now on, with today's numbers. Reads only."""
        ctx, cfg, db = self.ctx, self.cfg, self.db
        low, target = gb(cfg.eviction.low_free_gb), gb(cfg.eviction.target_free_gb)
        out = [f'{self.config_path}: [mode] mode = "live"',
               "evictions are real: once every file of a transaction is verified on Drive by MD5, the local copies are "
               "deleted and the folder is locked (offload, make-room, quotas and the automatic cleaner)",
               "restores are real: files are downloaded, verified and put back"]
        free = ctx.free_bytes()
        need = cleaner_need(free, low, target)
        if need > 0:
            names = [ctx.row(a.container_id)["name"] for a in plan_eviction(self.views(), need, self.params()).actions]
            out.append(f"free space is {human(free)}, below {human(low)}: the cleaner will offload now: "
                       f"{', '.join(names) or 'nothing is eligible'}")
        else:
            out.append(f"free space is {human(free)}; the cleaner starts below {human(low)} and frees up to {human(target)}")
        dirty = db.scalar("SELECT COUNT(*) FROM files WHERE state='DIRTY'", (), 0)
        gone = db.scalar("SELECT COUNT(*) FROM files WHERE state='USER_DELETED'", (), 0)
        whole = len(ctx.journal.unfinished("REMOTE_DELETE"))
        out.append(f"Drive copies are overwritten and removed, the old version moved into history first: {dirty} changed "
                   f"file(s) to upload, {gone} file(s) you deleted (removed {cfg.sync.delete_grace_hours:g} h after the "
                   f"deletion), {whole} scheduled container removal(s)")
        out.append("history is purged by its settings and the state database is backed up to Drive")
        hooked = [r["name"] for r in db.q("SELECT id,name FROM containers WHERE managed=1 ORDER BY name")
                  if ctx.hooks._has_anything(r["id"])]
        out.append("hooks now run automatically (they write launchers and links outside the area)"
                   + (f": {', '.join(hooked)}" if hooked else "; no container has hooks yet"))
        return out

    def _revoke_live(self, who) -> dict:
        """Back to dry-run at once: stop what deletes, switch the running mode, then drop the record and the line."""
        stopped = []
        with self._jl:
            for j in self.jobs:
                if j.kind not in ("offload", "cleaner", "quota"):
                    continue
                if j.state == "running":
                    j.cancel.cancel()
                    stopped.append(j.id)
                elif j.state in ("queued", "waiting_network"):
                    j.state, j.finished = "cancelled", self.clock.now()
                    stopped.append(j.id)
            was = self.cfg.mode.mode
            if was == "live":
                self.ctx.set_config(self.cfg.with_changes(mode={"mode": "dry-run"}))
            had_record = self.db.get_meta(golive.RECORD_KEY) is not None
            self.db.set_meta(golive.RECORD_KEY, None)
            self._cv.notify_all()
        changed, problem = False, None
        if self.config_path and os.path.isfile(self.config_path):
            try:
                if load_config(self.config_path, live_allowed=True).mode.mode == "live":
                    changed = golive.rewrite_mode(self.config_path, "dry-run")
            except (OSError, ValueError, ConfigError) as e:
                problem = f'could not edit {self.config_path}: {e}. Set mode = "dry-run" there by hand.'
        if had_record or was == "live":
            self.ctx.oplog.record(who, "go_live", "go-live revoked: back to dry-run", after={"stopped_jobs": stopped})
        return {"live": False, "revoked": had_record or was == "live", "mode": self.cfg.mode.mode, "stopped_jobs": stopped,
                "config_changed": changed, "problem": problem}

    def cmd_doctor(self, args, who) -> dict:
        ctx = self.ctx
        return {"area": ctx.area.check().to_dict(), "unfinished_txns": [dict(t) for t in ctx.journal.unfinished()],
                "attention": [{"id": r["id"], "name": r["name"], "why": r["attention"]} for r in
                              ctx.db.q("SELECT id,name,attention FROM containers WHERE attention IS NOT NULL")],
                "drive_reachable": self._drive_up(), "clock_hold": self.clock_hold,
                "remote_ops_pending": ctx.db.scalar("SELECT COUNT(*) FROM remote_ops WHERE status IN ('PLANNED','MOVED')", (), 0),
                "stage_dirs": os.listdir(ctx.stage_dir) if os.path.isdir(ctx.stage_dir) else []}

    def close(self) -> None:
        self.db.close()


def _used(r) -> tuple:
    """What `hotswap touch` and `hotswap run` write down."""
    return r["last_touch"], r["last_launch"]


class _UnlessUsed:
    """The cancel token of one planned automatic offload (B92): also cancelled once its container was touched or started after
    the plan was made. The values are compared, not the times: the clock may have been set back."""

    def __init__(self, cancel, db, action):
        self._cancel, self._db, self._a = cancel, db, action

    @property
    def used(self) -> bool:
        r = self._db.one("SELECT last_touch, last_launch FROM containers WHERE id=?", (self._a.container_id,))
        return self._a.used is not None and r is not None and _used(r) != self._a.used

    @property
    def cancelled(self) -> bool:
        return self._cancel.cancelled or self.used


class _Null:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _parse_age(s: str) -> float:
    s = s.strip()
    unit = s[-1]
    mult = {"d": 86400, "h": 3600, "m": 60, "s": 1}.get(unit)
    if mult is None:
        return float(s)
    return float(s[:-1]) * mult
