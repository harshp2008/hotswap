"""The job queue and its one worker: offload, restore, cleaner, quota and verify jobs.

Part of `Service` (see `service.py`).
"""

from __future__ import annotations

import json
import os
import threading
import time

from . import golive
from .context import SET_BACK_NOTED
from .errors import AuthBroken, DuplicateName, HotswapError, Offline, RateLimited, Refused, RemoteError, VerifyMismatch
from .lock import window
from .policy import cleaner_need, plan_eviction, plan_quota
from .scan import scan_container
from .service_common import TRANSFER_KINDS, USED_MEANWHILE, NET_RETRY_S, NETWORK_JOBS, Job, _UnlessUsed
from .util import gb, human


class JobQueue:
    """`Service`'s job queue: submit, wait, cancel, run one at a time, park while offline."""

    # ---- cancel / jobs --------------------------------------------------------------------------------------------------------
    def cmd_cancel(self, args, who) -> dict:
        """`cancel`: stop the jobs of a container, or one job."""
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
        """`jobs`: the latest jobs."""
        return {"jobs": [j.to_dict() for j in self.jobs[-int(args.get("limit", 50)):]]}

    def cmd_job(self, args, who) -> dict:
        """`job`: one job, optionally waiting for it."""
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
