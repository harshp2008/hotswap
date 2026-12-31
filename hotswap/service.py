"""The daemon's brain. One writer: every state change and every Drive write goes through this object.

`handle(cmd, args, who)` is what the control socket calls; tests call it directly. Transfers (offload, restore,
sync, cleaner) run as jobs on one worker, one at a time ("two cleaner runs never overlap").

`Service` is one object written in several files. Here: start, dispatch, the policy's view and the lock every writing
command takes (`_turn`). Mixed in: `service_containers.py`, `service_jobs.py`, `service_tick.py`,
`service_history.py` and `service_admin.py`; names they share are in `service_common.py`.
"""

from __future__ import annotations

import json
import os
import threading
import time
from contextlib import contextmanager

from . import golive
from .catalog import Catalog
from .context import Ctx
from .db import Database
from .errors import AreaUnmounted, Refused
from .events import asker
from .journal import MISSING_ON_DRIVE
from .offload import MARKERS, OffloadEngine
from .policy import CView, Params
from .rebuild import Rebuilder
from .recovery import Recovery
from .restore import RestoreEngine
from .service_admin import AdminCommands
from .service_common import TRANSFER_KINDS, OBSERVE_REFUSED, Job, _used
from .service_containers import ContainerCommands
from .service_history import HistoryCommands
from .service_jobs import JobQueue
from .service_tick import PeriodicWork
from .sync import SyncEngine
from .util import gb

CLIENT_LOOK_S = 0.5                         # B94: how often a waiting command looks whether its client is still there
SYNC_WAIT_S = 3600                          # B82, B84: how long a typed command waits for its turn before it gives up (busy)


class Service(ContainerCommands, JobQueue, PeriodicWork, HistoryCommands, AdminCommands):
    """The daemon's brain: every command and every state change goes through this object."""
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
        """The current config."""
        return self.ctx.cfg

    @property
    def events(self):
        """The event bus."""
        return self.ctx.events

    def live_allowed(self, cfg=None) -> bool:
        """Does the go-live record still cover this config?"""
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
        """Run one command and return its reply."""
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

    def transfer_bwlimit(self) -> str:
        """B100 (DESIGN "Staying out of the way"): the rclone --bwlimit for the next transfer: `bwlimit_while_active`
        while a program has a file open in a managed container (a game or an editor runs), `bwlimit_idle` otherwise."""
        s = self.cfg.sync
        if s.bwlimit_while_active == s.bwlimit_idle:
            return s.bwlimit_idle
        return s.bwlimit_while_active if self.handles_index() else s.bwlimit_idle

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
        """The containers as the policy sees them."""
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
        """The policy settings from the config."""
        e = self.cfg.eviction
        return Params(idle_days=e.idle_days, max_txn_bytes=gb(e.max_txn_gb),
                      quotas={k: gb(v) for k, v in self.cfg.quotas.items()})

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

    def close(self) -> None:
        """Close the database."""
        self.db.close()
