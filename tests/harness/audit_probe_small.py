"""Run lock-writers, Stage 4: what the audit of run b83-b84 had only READ, now forced to overlap with the daemon: the six commands
with one small write (touch, launch, notices --ack, reload, go-live, cancel) and the other actions of resolve, undo and hook.

As in audit_probe.py: one side is held at a step, the other runs, the first goes on, and what is there afterwards is printed.
It judges nothing and is not part of the suite (docs/reports/REPORT-lock-all-writers.md).

usage:  python3 -m tests.harness.audit_probe_small [name...]
"""
from __future__ import annotations

import os
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tests.harness.audit_probe import overlap, problems, short, stop_before, tick_of  # noqa: E402

PATIENCE = 1.0


def both(first, point, second):
    """Overlap two actions with the harness's patience."""
    return overlap(first, point, second, PATIENCE)


def job(e, kind, cid, args):
    """A callable that queues one job and waits for it."""
    def run():
        j = e.svc._submit(kind, cid, "user", args)
        e.svc.run_jobs()
        return j.state, (j.error or {}).get("message") or {k: v for k, v in (j.result or {}).items() if k in ("files", "refused", "cancelled")}
    return run


def ticks(e, n=2):
    """Let time pass and tick, a few times."""
    for _ in range(n):
        e.clock.advance(minutes=31)
        e.svc.tick(force_scan=True)
        e.svc.run_jobs()


def state(e, cid):
    """The container's state and flags on one line."""
    r = e.svc.ctx.row(cid)
    return f"state {r['state']}, locked {r['locked']}, pinned {r['pinned']}, managed {r['managed']}, attention {r['attention']}"


# ---- the six small writes ----------------------------------------------------------------------------------------------------
def _cleaner(E, cmd):
    """The cleaner planned two containers; while it works on the first, the user touches / starts the second."""
    e, c = E()
    c2 = e.make("Games", "g2", {"z.bin": 900})
    ticks(e, 1)
    stop_before(e.svc.offload_engine, "offload", "probe.next")
    planned = []
    real = e.svc._execute_plan

    def plan_(plan, **kw):
        planned.extend(e.svc.ctx.row(a.container_id)["name"] for a in plan.actions)
        return real(plan, **kw)
    e.svc._execute_plan = plan_
    e.clock.advance(days=40)
    need = 50_000_000
    j = e.svc._submit("cleaner", None, "auto", {"need": need, "reason": "probe"})
    one, two, beside = both(e.svc.run_jobs, "probe.next", lambda: [e.svc.handle(cmd, {"container": x["id"]}) for x in (c, c2)])
    return beside, f"planned {planned} | {cmd} while the cleaner is about to start on them: {short(two)} | cleaner {j.state} | " \
                   f"g1: {state(e, c['id'])} | g2: {state(e, c2['id'])}"


def case_touch_cleaner(E):
    """`hotswap touch` while the cleaner is already working through its plan."""
    return _cleaner(E, "touch")


def case_launch_cleaner(E):
    """`hotswap run` records the launch while the cleaner is already working through its plan."""
    return _cleaner(E, "launch")


def case_touch_sync(E):
    """`hotswap touch` while the daemon syncs the same container."""
    e, c = E()
    with open(os.path.join(c["path"], "a.bin"), "wb") as fh:
        fh.write(b"edited")
    e.svc.handle("scan", {})
    one, two, beside = both(job(e, "sync", c["id"], {"force": True}), "upload.after_transfer", lambda: e.svc.handle("touch", {"container": c["id"]}))
    return beside, f"sync {short(one)} | touch {short(two)} | last_touch set {e.svc.ctx.row(c['id'])['last_touch'] is not None} | {problems(e, c['id'])}"


def case_notices_ack(E):
    """`hotswap notices` with ack: the daemon writes a new notice between the list and the mark."""
    from hotswap import faults
    e, c = E()
    e.svc.ctx.notice("first", "info", "an old notice")
    real = e.svc.db.exec

    def exec_(sql, args=()):
        if sql.startswith("UPDATE notices SET delivered=1 WHERE"):
            faults.crashpoint("probe.acking")
        return real(sql, args)
    e.svc.db.exec = exec_
    one, _two, beside = both(lambda: [n["message"] for n in e.svc.handle("notices", {"ack": True})["notices"]], "probe.acking",
                             lambda: e.svc.ctx.notice("area_changed", "urgent", "an urgent notice of the daemon"))
    e.svc.db.exec = real
    left = [n["message"] for n in e.svc.handle("notices", {})["notices"]]
    return beside, f"shown: {one} | unread afterwards: {left}"


def case_cancel_offload(E):
    """`hotswap cancel` at each step of a running offload."""
    out = []
    for point in ("evict.after_lock", "evict.after_evicting_marks", "evict.after_verify_all", "evict.after_batch_done"):
        e, c = E()
        one, two, beside = both(job(e, "offload", c["id"], {"manual": True, "force": True}), point, lambda: e.svc.handle("cancel", {"container": c["id"]}))
        ticks(e, 1)
        out.append(f"at {point}: offload {short(one)}, cancel {short(two)}, {state(e, c['id'])}, {problems(e, c['id'])}")
    return beside, " || ".join(out)


def case_cancel_sync(E):
    """`hotswap cancel` of the daemon's running sync."""
    e, c = E()
    with open(os.path.join(c["path"], "a.bin"), "wb") as fh:
        fh.write(b"edited")
    e.svc.handle("scan", {})
    one, two, beside = both(job(e, "sync", c["id"], {"force": True}), "upload.after_transfer", lambda: e.svc.handle("cancel", {"container": c["id"]}))
    return beside, f"sync {short(one)} | cancel {short(two)} | files {set(e.files(c['id']).values())} | {problems(e, c['id'])}"


def case_golive(E):
    """`hotswap go-live` and `go-live --revoke`, and `reload`, while the daemon works."""
    import tests.test_golive as g
    out = []
    for what in ("go-live beside a tick", "revoke beside an offload", "reload beside an offload", "reload beside a tick"):
        w = g.world()
        e = w.e
        c = g.dry_run(w)
        stop_before(e.svc, "cleaner_check", "probe.ticking")
        if what.startswith("go-live"):
            first, point, second = tick_of(e), "probe.ticking", lambda: g.go(w)
        else:
            g.go(w)
            first, point = (tick_of(e), "probe.ticking") if what.endswith("tick") else \
                (job(e, "offload", c["id"], {"manual": True, "force": True}), "evict.after_verify_all")

            def second():
                if what.startswith("revoke"):
                    return g.go(w, revoke=True)
                g.write_config(w, mode="dry-run")
                return e.svc.handle("reload", {})
        one, two, beside = both(first, point, second)
        seen = {k: two.get(k) for k in ("live", "revoked", "mode", "stopped_jobs")} if isinstance(two, dict) else short(two)
        out.append(f"{what}: beside {beside}, first {short(one)[:110]}, command {seen}, mode now {e.svc.cfg.mode.mode}, {state(e, c['id'])}, "
                   f"{problems(e, c['id'])}")
        w.srv.stop()
    return beside, " || ".join(out)


# ---- the other actions of resolve and undo -------------------------------------------------------------------------------------
def case_resolve_actions(E):
    """`resolve` restore, confirm_delete, reupload, clear: the daemon's tick held, then the command held."""
    out = []
    for action, why in (("restore", "lost_files"), ("confirm_delete", "mass_delete"), ("reupload", "drive_differs"), ("clear", "mass_delete")):
        for first in ("tick", "command"):
            e, c = E()
            e.svc.db.update("containers", "id", c["id"], attention=why)
            stop_before(e.svc, "cleaner_check", "probe.ticking")
            stop_before(e.svc.ctx.oplog, "record", "probe.resolving")

            def ask():
                return e.svc.handle("resolve", {"container": c["id"], "action": action})
            one, two, beside = both(tick_of(e), "probe.ticking", ask) if first == "tick" else both(ask, "probe.resolving", tick_of(e))
            ticks(e, 1)
            out.append(f"{action}, {first} first: beside {beside}, {short(two if first == 'tick' else one)[:90]}, {state(e, c['id'])}, "
                       f"{problems(e, c['id'])}")
    return False, " || ".join(out)


def case_resolve_clock_ok(E):
    """`resolve --action clock-ok` beside a tick (it does not wait): at the end of the tick, and while the tick counts the hours."""
    from hotswap import faults
    from hotswap.clockguard import PENDING
    out = []
    for point in ("probe.ticking", "probe.counting"):
        e, c = E()
        g = e.svc.ctx.clock_guard
        e.svc.tick()
        e.svc.close()
        e.clock.reboot(off_seconds=8 * 86400)                # a jump that cannot be classified
        e.restart()
        e.start()
        g = e.svc.ctx.clock_guard
        e.svc.tick()
        pending = bool(g.pending())
        stop_before(e.svc, "cleaner_check", "probe.ticking")
        real = e.svc.db.set_json

        def set_json_(k, v):
            if k == PENDING:
                faults.crashpoint("probe.counting")
            return real(k, v)
        e.svc.db.set_json = set_json_
        e.clock.advance(seconds=30)
        one, two, beside = both(tick_of(e), point, lambda: e.svc.handle("resolve", {"action": "clock-ok"}))
        del e.svc.db.set_json
        now = f"still pending {bool(g.pending())}, automatic offloads held {e.svc.clock_hold}"
        ticks(e, 1)
        out.append(f"{point}: pending before {pending}, beside {beside}, tick ok={isinstance(one, dict)}, clock-ok {short(two)[:70]}, {now}, "
                   f"after one tick pending {bool(g.pending())}, {problems(e, c['id'])}")
    return beside, " || ".join(out)


def case_undo_actions(E):
    """`undo` of a pin, an unpin, an unmark, a mark, an offload and a restore beside the daemon's sync of the container."""
    out = []
    for kind in ("pin", "unpin", "unmark", "mark", "offload", "restore"):
        e, c = E()
        cid = c["id"]
        if kind in ("pin", "unpin"):
            e.svc.handle("keep", {"container": cid})
            if kind == "unpin":
                e.svc.handle("unkeep", {"container": cid})
        elif kind == "unmark":
            e.svc.handle("unregister", {"container": cid})
        elif kind == "offload":
            e.offload("g1")
        elif kind == "restore":
            e.offload("g1")
            e.restore("g1")
        n = e.svc.db.one("SELECT id FROM oplog WHERE kind=? AND undo_json IS NOT NULL ORDER BY id DESC", (kind,))["id"]
        g0 = e.make("Games", "g0", {"s.bin": 100})
        target = cid if kind in ("pin", "unpin", "mark") else g0["id"]
        with open(os.path.join(e.svc.ctx.row(target)["path"], "fresh.bin"), "wb") as fh:
            fh.write(b"x" * 99)
        e.svc.handle("scan", {})
        one, two, beside = both(job(e, "sync", target, {"force": True}), "upload.after_transfer", lambda: e.svc.handle("undo", {"id": n}))
        e.svc.run_jobs()
        ticks(e, 1)
        out.append(f"undo of {kind}: beside {beside}, sync {short(one)}, undo {short(two)[:100]}, {state(e, cid)}"
                   + (f", {problems(e, cid)}" if e.svc.ctx.row(cid)["managed"] else ""))
    return False, " || ".join(out)


# ---- the other operations of hook ----------------------------------------------------------------------------------------------
def case_hook_entries(E):
    """`hook desktop-entry` / `bin-link ensure` by hand after the offload took the launcher away and before it locks the folder."""
    from tests.test_hooks import entry, link, make_world, metro
    out = []
    for op in ("desktop-entry", "bin-link"):
        w = make_world()
        c = metro(w)
        e = w.e
        ticks(e, 1)
        stop_before(e.svc.ctx.inhibitor, "take", "probe.unlocked")
        args = {"op": op, "action": "ensure", "container": c["id"], "name": "metro" if op == "bin-link" else "Metro", "exec": "bin/metro.sh",
                "target": "bin/metro.sh"}
        one, two, beside = both(job(e, "offload", c["id"], {"manual": True, "force": True}), "probe.unlocked", lambda: e.svc.handle("hook", args))
        p = link(w) if op == "bin-link" else entry(w, c)
        now = os.path.lexists(p)
        ticks(e, 1)
        out.append(f"{op}: beside {beside}, offload {short(one)}, ensure {short(two)[:80]}, {state(e, c['id'])}, launcher there {now}, after one tick "
                   f"{os.path.lexists(p)}")
        w.srv.stop()
    return beside, " || ".join(out)


def case_hook_switch(E):
    """`hook enable`, `disable`, `run`, `watch`, `dismiss` while the tick runs the container's script."""
    from tests.test_hooks import entry, hook, make_world, metro
    out = []
    for op in ("disable", "enable", "run", "watch", "dismiss"):
        w = make_world()
        c = metro(w)
        e = w.e
        if op == "enable":
            hook(w, c, "disable")
            hook(w, c, "enable")
        stop_before(e.svc.ctx.hooks, "_log_run", "probe.script_ran")
        kw = {"event": "onboard"} if op == "run" else {"file": os.path.join(w.apps, "x.desktop")} if op == "dismiss" else {}
        one, two, beside = both(tick_of(e), "probe.script_ran", lambda: hook(w, c, op, **kw))
        here = os.path.exists(entry(w, c))
        ticks(e, 1)
        s = e.svc.handle("hook", {"op": "status", "container": c["id"]})
        out.append(f"{op}: beside {beside}, tick ok={isinstance(one, dict)}, {short(two)[:90]}, launcher there {here}, after one tick "
                   f"{os.path.exists(entry(w, c))}, enabled {s.get('enabled')}")
        w.srv.stop()
    return beside, " || ".join(out)


def case_hook_adopt(E):
    """`hook adopt` held after it looked the container up, while the daemon offloads the container."""
    import hotswap.hooks as hm
    from hotswap import faults
    from tests.test_hooks import make_world, metro
    w = make_world()
    c = metro(w, form=False)
    e = w.e
    os.makedirs(w.apps, exist_ok=True)
    p = os.path.join(w.apps, "inst.desktop")
    with open(p, "w") as fh:
        fh.write(f"[Desktop Entry]\nType=Application\nName=Inst\nExec={c['path']}/bin/metro.sh\n")
    real = hm._rewrite

    def rewrite_(*a):
        faults.crashpoint("probe.adopting")
        return real(*a)
    hm._rewrite = rewrite_
    try:
        one, two, beside = both(lambda: e.svc.handle("hook", {"op": "adopt", "file": p}), "probe.adopting",
                                job(e, "offload", c["id"], {"manual": True, "force": True}))
    finally:
        hm._rewrite = real
    here = os.path.exists(p)
    ticks(e, 1)
    after = os.path.exists(p)
    parked = os.listdir(w.parked) if os.path.isdir(w.parked) else []
    e.restore("metro")
    ticks(e, 1)
    w.srv.stop()
    return beside, f"adopt {short(one)} | offload {short(two)} | {state(e, c['id'])} | launcher there {here}, after one tick {after}, parked {parked}, " \
                   f"after a restore {os.path.exists(p)}"


# ---- the turn itself -----------------------------------------------------------------------------------------------------------
def case_client_gone(E):
    """The user stops a waiting command with Ctrl-C (the connection closes). Does it run all the same when its turn comes?"""
    from hotswap.api import ApiServer, Client
    out = []
    for cmd in ("keep", "unregister"):
        e, c = E()
        srv = ApiServer(e.svc, e.paths.socket)
        srv.start()
        with e.svc._work:
            cl = Client(e.paths.socket, timeout=5)
            cl.f.write(f'{{"id": 1, "cmd": "{cmd}", "args": {{"container": "g1"}}}}\n'.encode())
            time.sleep(0.5)
            cl.close()
            time.sleep(0.5)
            before = state(e, c["id"])
        time.sleep(1.0)
        out.append(f"{cmd}: while waiting {before}, the client is gone, then {state(e, c['id'])}")
        srv.stop()
    return True, " || ".join(out)


def case_save_during_restore(E):
    """The file is saved while `history-restore` is at work (not while it waits): between its check and the replacement."""
    from hotswap.util import md5_bytes
    from tests.test_history_restore_overlap import B, V0, history_world, restore
    out = []
    for point in ("history.after_op_planned", "history_restore.after_move"):
        e, cid, path, _rel, ask = history_world("dir")

        def save():
            with open(path, "wb") as fh:
                fh.write(B)
        one, _two, beside = both(restore(e, ask), point, save)
        disk = open(path, "rb").read()
        have = set(e.fd.all_objects().values())
        out.append(f"saved at {point}: restore {short(one)[:60]}, the disk holds {'the save' if disk == B else 'the old version' if disk == V0 else '?'}, "
                   f"the save is on Drive: {md5_bytes(B) in have}")
    return beside, " || ".join(out)


def case_queue_turns(E):
    """How many queued jobs start before a waiting command gets its turn (the real worker loop, 200 jobs, asked 30 times)?"""
    e, c = E()
    ids = [e.make("Games", f"q{i}", {"s.bin": 100})["id"] for i in range(10)]
    began, stop = [], threading.Event()
    real = e.svc._execute

    def execute_(j):
        began.append(j.kind)
        real(j)
        time.sleep(0.02)
    e.svc._execute = execute_

    def fill():
        while not stop.is_set():
            for cid in ids:
                try:
                    e.svc._submit("sync", cid, "auto", {"force": True})
                except Exception:                            # noqa: BLE001 - it is queued already
                    pass
            time.sleep(0.005)
    threading.Thread(target=fill, daemon=True).start()
    t = threading.Thread(target=e.svc.serve_jobs, args=(stop, 3600), daemon=True)
    t.start()
    waits = []
    for n in range(30):
        while len(began) < 3 * (n + 1):
            time.sleep(0.001)
        was, t0 = len(began), time.time()
        e.svc.handle("keep" if n % 2 == 0 else "unkeep", {"container": c["id"]})
        waits.append((len(began) - was, round(time.time() - t0, 2)))
    stop.set()
    t.join(10)
    more = sorted(w for w, _s in waits)
    return True, f"jobs that started between the question and the answer, 30 times: {more} | longest wait {max(s for _w, s in waits)} s, a job takes 0.02 s"


CASES = [case_touch_sync, case_touch_cleaner, case_launch_cleaner, case_notices_ack, case_cancel_offload, case_cancel_sync, case_golive,
         case_resolve_actions, case_resolve_clock_ok, case_undo_actions, case_hook_entries, case_hook_switch, case_hook_adopt,
         case_client_gone, case_save_during_restore, case_queue_turns]


def main() -> int:
    """Run the named probes (all by default) and print what each saw."""
    from tests.harness import audit_probe
    only = sys.argv[1:]
    audit_probe.CASES = [c for c in CASES if not only or c.__name__[5:] in only]
    return audit_probe.main()


if __name__ == "__main__":
    sys.exit(main())
