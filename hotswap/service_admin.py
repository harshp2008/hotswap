"""Maintenance commands: rebuild, resolve, notices, reload, go-live and doctor.

Part of `Service` (see `service.py`).
"""

from __future__ import annotations

import os

from . import golive
from .config import load_config
from .errors import ConfigError, Offline, Refused
from .lock import describe
from .offload import MARKERS
from .policy import cleaner_need, plan_eviction
from .rclone import SCRATCH_SUFFIX
from .service_common import Job
from .sync import MANIFEST, manifest_rel
from .util import gb, human


class AdminCommands:
    """`Service`'s commands that repair, report on or switch the mode of the installation."""

    # ---- rebuild, resolve, notices, reload, doctor -------------------------------------------------------------------------------------------------
    def cmd_rebuild(self, args, who) -> dict:
        """`rebuild`: recover the database from Drive."""
        if args.get("dry", False):
            return self.rebuilder.rebuild(apply=False, who=who)      # only reads
        with self._turn("nothing was rebuilt"):
            return self.rebuilder.rebuild(apply=True, who=who)

    def cmd_resolve(self, args, who) -> dict:
        """`resolve`: clear an attention state or a clock hold with the chosen action."""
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
        """`notices`: what the user has not been told yet; `ack` marks them as told."""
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
        """`go-live`: check, switch to live mode, or revoke it."""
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
        """`doctor`: area, open transactions, attention and versions in one reply."""
        ctx = self.ctx
        return {"area": ctx.area.check().to_dict(), "unfinished_txns": [dict(t) for t in ctx.journal.unfinished()],
                "attention": [{"id": r["id"], "name": r["name"], "why": r["attention"]} for r in
                              ctx.db.q("SELECT id,name,attention FROM containers WHERE attention IS NOT NULL")],
                "drive_reachable": self._drive_up(), "clock_hold": self.clock_hold,
                "remote_ops_pending": ctx.db.scalar("SELECT COUNT(*) FROM remote_ops WHERE status IN ('PLANNED','MOVED')", (), 0),
                "stage_dirs": os.listdir(ctx.stage_dir) if os.path.isdir(ctx.stage_dir) else []}
