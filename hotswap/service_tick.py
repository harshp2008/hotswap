"""What the daemon does by itself: the tick (scan, sync, cleaner, quotas) and the daily upkeep.

Part of `Service` (see `service.py`).
"""

from __future__ import annotations

import os
import sqlite3

from .errors import Offline, Refused, RemoteError
from .policy import cleaner_need, pinned_warning, plan_quota
from .scan import scan_container
from .service_common import LAST_ACTIVE_WRITE_S
from .util import DAY, gb, human, md5_file


class PeriodicWork:
    """`Service`'s periodic work."""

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
        """Find new and moved containers and scan each one."""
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
        """Queue a cleaner run when free space is low."""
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
        """Queue a quota run if any quota is set."""
        if self.cfg.quotas:
            try:
                self._submit("quota", None, "auto", {})
            except Refused:
                pass

    def daily(self) -> dict:
        """Prune the log, purge Drive history and back up the database."""
        ctx = self.ctx
        out = {"oplog_pruned": ctx.oplog.prune(self.cfg.log.log_keep_days)}
        if ctx.store.reachable():
            out["history"] = self.purge_history()
            self.backup_state(quiet=True)
        return out

    def purge_history(self) -> dict:
        """Apply the age and size limits to Drive history."""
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
