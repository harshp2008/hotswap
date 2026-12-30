"""Commands about containers: status, list, register, pin, offload, restore, make-room, verify and sync.

Part of `Service` (see `service.py`); each `cmd_*` method is one command of the control socket.
"""

from __future__ import annotations

import os

from .errors import Offline, Refused
from .lock import describe
from .policy import pinned_warning, plan_eviction
from .scan import scan_container
from .service_common import TRANSFER_KINDS, TRIAL_CONTAINER, HOOK_UPLOADS
from .util import gb, human


class ContainerCommands:
    """`Service`'s commands that look at containers or ask for something to be done to them."""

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
        """`list`: the managed containers."""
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
        """`detail`: one container with its signals and journal."""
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
        """`preflight`: check a path before registering it."""
        kind = args.get("kind", "container")
        pf = self.catalog.preflight(args["path"], kind, args.get("mode", "dir"))
        return pf.to_dict()

    def cmd_register(self, args, who) -> dict:
        """`register`: start managing a folder or a collection."""
        self._need_area()
        path = args.get("path")
        if not path:
            raise Refused("path is required", code="bad_request")
        with self._turn(f"{path} was not registered"):
            if args.get("kind") == "collection" or args.get("collection"):
                return self.catalog.register_collection(path, mode=args.get("mode", "dir"), who=who)
            return self.catalog.register_container(path, who=who, mode=args.get("mode", "dir"))

    def cmd_unregister(self, args, who) -> dict:
        """`unregister`: stop managing a container."""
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
        """`unkeep`: remove a pin."""
        c = self.ctx.resolve(args.get("container", ""))
        if not c["pinned"]:
            return self.catalog.unkeep(c["id"], who)         # nothing to change
        with self._turn(f"{c['name']} is still pinned", area=False):
            return self.catalog.unkeep(c["id"], who)

    def cmd_touch(self, args, who) -> dict:
        """`touch`: count the container as just used."""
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
        """`launch`: a program in the container is being started."""
        c = self.ctx.resolve(args.get("container", ""))
        self.db.update("containers", "id", c["id"], last_launch=self.clock.now())
        self._drop_auto_offload(c["id"])
        return {"container": c["name"]}

    # ---- offload ---------------------------------------------------------------------------------------------------------
    def cmd_offload(self, args, who) -> dict:
        """`offload`: queue an offload, after the checks."""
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
        """`restore`: queue a restore, after the checks."""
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

    def cmd_make_room(self, args, who) -> dict:
        """`make-room`: offload the longest idle containers until enough is free."""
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
        """`scan`: scan every container now."""
        self._need_area()
        with self._turn("nothing was scanned"):
            return self.scan_all()

    def cmd_tick(self, args, who) -> dict:
        """`tick`: do the periodic work now."""
        return self.tick(force_scan=bool(args.get("force")))
