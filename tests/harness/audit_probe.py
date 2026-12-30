"""Run b83-b84, Stage 3: commands that write from the connection's thread without taking turns with the worker.

Each case holds one side at a step, lets the other side run, lets the first go on, and prints what is there afterwards. It
judges nothing and is not part of the suite: the outcomes are findings that wait for a decision (docs/reports/REPORT-b83-b84.md).

usage:  python3 -m tests.harness.audit_probe
"""
from __future__ import annotations

import os
import sys
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def stop_before(obj, name: str, point: str) -> None:
    """`obj.name` passes the crash point `point` before it runs (where the code has no crash point of its own)."""
    from hotswap import faults
    real = getattr(obj, name)

    def passing(*a, **kw):
        faults.crashpoint(point)
        return real(*a, **kw)
    setattr(obj, name, passing)


def overlap(first, point, second, patience=3.0):
    """`first` held at `point`, `second` run meanwhile. Returns (first's result, second's result, did second finish?)."""
    from tests.test_sync_overlap import STUCK_S, Held
    out = []

    def run():
        try:
            out.append(second())
        except Exception as x:                               # noqa: BLE001 - the outcome
            out.append(x)
    with Held(first, point) as h:
        t = threading.Thread(target=run, daemon=True)
        t.start()
        t.join(patience)
        beside = not t.is_alive()
        one = h.release()
        t.join(STUCK_S)
    return one, out[0] if out else None, beside


def short(x) -> str:
    """A result or an error cut to one short line."""
    return (repr(x) if isinstance(x, Exception) else str(x))[:230]


def tick_of(e):
    """A callable that does one forced tick."""
    return lambda: e.svc.tick(force_scan=True)


def problems(e, cid) -> str:
    """What `verify` finds wrong in a container."""
    rep = e.svc.handle("verify", {"container": cid, "wait": 60})["result"]
    bad = [(f["path"], f["status"], f.get("detail") or f.get("why")) for c in rep["containers"] for f in c["files"] if f["status"] != "OK"]
    return f"verify ok={rep['ok']} {bad[:3]}"


def case_scan_scan(E):
    """`hotswap scan` beside the tick's scan: a new file in a container."""
    e, c = E()
    open(os.path.join(c["path"], "new.dat"), "wb").write(b"n" * 100)
    one, two, beside = _scan_held(e, tick_of(e), lambda: e.svc.handle("scan", {}))
    return beside, f"tick: {short(one)} | scan: {short(two)} | rows {e.files(c['id'])}"


def _scan_held(e, first, second):
    """`first` held inside scan_container after it read the rows and before it writes."""
    from hotswap import faults
    q = e.svc.db.q

    def q_(sql, args=()):
        out = q(sql, args)
        if sql == "SELECT * FROM files WHERE container_id=?":
            faults.crashpoint("probe.rows_read")
        return out
    e.svc.db.q = q_
    try:
        return overlap(first, "probe.rows_read", second)
    finally:
        e.svc.db.q = q


def case_scan_sync(E):
    """`hotswap scan` beside the daemon's sync: the scan read the container before the sync and writes after it."""
    from tests.test_sync_overlap import put
    e, c = E()
    for n in ("a.bin", "b.bin"):
        put(e, os.path.join(c["path"], n), os.urandom(500))
    e.svc.handle("scan", {})
    open(os.path.join(c["path"], "new.dat"), "wb").write(b"n" * 100)

    def sync():
        e.svc._submit("sync", c["id"], "auto", {"force": True})
        return e.svc.run_jobs()
    one, _two, beside = _scan_held(e, lambda: e.svc.handle("scan", {}), sync)
    r = e.svc.ctx.row(c["id"])
    txt = f"scan: {short(one)} | generation {r['generation']}, manifest_gen {r['manifest_gen']}"
    for _ in range(3):
        e.clock.advance(minutes=31)
        e.svc.tick(force_scan=True)
        e.svc.run_jobs()
    man = {m["path"] for m in e.svc.sync.live_manifest(e.svc.ctx.row(c["id"]))["files"]}
    r = e.svc.ctx.row(c["id"])
    return beside, f"{txt} | after 3 more ticks: rows {e.files(c['id'])}, generation {r['generation']}, manifest_gen " \
                   f"{r['manifest_gen']}, in the manifest {sorted(man)} | {problems(e, c['id'])}"


def case_register_tick(E):
    """`hotswap register` of a new folder beside the tick's scan, which registers it too."""
    e, c = E()
    p = os.path.join(os.path.dirname(c["path"]), "g2")
    os.makedirs(p)
    open(os.path.join(p, "x.bin"), "wb").write(b"x" * 99)
    stop_before(e.svc.catalog, "collection_for", "probe.registering")
    one, two, beside = overlap(lambda: e.svc.handle("register", {"path": p}), "probe.registering", tick_of(e))
    rows = e.svc.db.q("SELECT id FROM containers WHERE path=?", (p,))
    same = bool(rows) and open(os.path.join(p, ".hotswap-id")).read().strip() == rows[0]["id"]
    return beside, f"register: {short(one)} | tick ok={isinstance(two, dict)} | {len(rows)} row(s), marker names it: {same}"


def case_rebuild_tick(E):
    """`hotswap rebuild` after a lost database, with the daemon ticking meanwhile."""
    e, c = E()
    e.lose_database()
    e.start()
    stop_before(e.svc.rebuilder, "_insert", "probe.inserting")
    one, two, beside = overlap(lambda: e.svc.handle("rebuild", {}), "probe.inserting", tick_of(e))
    rows = e.svc.db.q("SELECT * FROM containers")
    marker = open(os.path.join(c["path"], ".hotswap-id")).read().strip()
    for _ in range(2):
        e.clock.advance(minutes=31)
        e.svc.tick(force_scan=True)
        e.svc.run_jobs()
    folders = sorted({k.split("/")[2] for k in e.fd.all_objects() if k.split("/")[1] == "Games"})
    return beside, f"rebuild: {short(one)} | tick ok={isinstance(two, dict)} | id before {c['id'][:8]}, row now " \
                   f"{[r['id'][:8] for r in rows]}, marker now {marker[:8]} | Drive folders of the container: {folders}"


FORM = {"desktop_entry": {"enabled": True, "name": "G", "exec": "run.sh"}}


def case_hook_tick(E):
    """`hotswap hook upload` (also part of form, reset, approve) beside the tick's upload of the same scripts."""
    from tests.harness.overlap import drive_like_google
    out = []
    for fresh in (True, False):
        e, c = E()
        hk = e.svc.ctx.hooks
        d = hk.dir_for(c["id"])
        os.makedirs(d, exist_ok=True)

        def script(text):
            with open(hk.script_path(c["id"], "onboard"), "w") as fh:
                fh.write(text)
            hk._set(c["id"], meta_dirty=1)
        script("#!/bin/sh\n# one\n")
        if not fresh:
            hk.upload_meta(c["id"])
            script("#!/bin/sh\n# two\n")
        drive_like_google(e.fd)
        point = "drive.upload_started"
        one, two, beside = overlap(lambda: e.svc.handle("hook", {"op": "upload", "container": c["id"]}), point, tick_of(e))
        out.append(f"{'first upload' if fresh else 'replace'}: hook {short(one)} | tick ok={isinstance(two, dict)} | "
                   f"violations {e.fd.violations} | two objects of one name: {sorted(e.fd.duplicates)}")
    return beside, " || ".join(out)


def case_keep_offload(E):
    """`hotswap keep` (pin) while an offload of the container runs."""
    e, c = E()

    def off():
        j = e.svc._submit("offload", c["id"], "user", {"manual": True, "force": True})
        e.svc.run_jobs()
        return j.state
    one, two, beside = overlap(off, "evict.after_lock", lambda: e.svc.handle("keep", {"container": c["id"]}))
    r = e.svc.ctx.row(c["id"])
    return beside, f"offload: {short(one)} | keep: {short(two)} | pinned {r['pinned']}, state {r['state']}"


def case_unkeep_restore(E):
    """`hotswap unkeep` opens and closes a locked folder; a restore starts inside that moment."""
    import hotswap.catalog as cat
    e, c = E()
    e.offload("g1")
    e.svc.db.update("containers", "id", c["id"], pinned=1, pin_source="api")
    from hotswap import faults
    real = cat.KEEP_MARKER
    exists = os.path.exists

    def exists_(p):
        if str(p).endswith(real):
            faults.crashpoint("probe.window")
        return exists(p)

    def res():
        j = e.svc._submit("restore", c["id"], "user", {})
        e.svc.run_jobs()
        return j.to_dict()["state"], j.error
    cat.os.path.exists = exists_
    try:
        one, two, beside = overlap(lambda: e.svc.handle("unkeep", {"container": c["id"]}), "probe.window", res)
    finally:
        cat.os.path.exists = exists
    r = e.svc.ctx.row(c["id"])
    mode = os.lstat(c["path"]).st_mode & 0o777
    for _ in range(3):
        e.clock.advance(seconds=61)
        e.svc.tick(force_scan=True)
        e.svc.run_jobs()
    later = os.lstat(c["path"]).st_mode & 0o777
    return beside, (f"unkeep: {short(one)} | restore: {short(two)} | state {r['state']}, locked {r['locked']}, folder mode {mode:o}"
                    f" | after 3 more ticks: state {e.svc.ctx.row(c['id'])['state']}, folder mode {later:o}")


def case_unregister_sync(E):
    """`hotswap unregister --delete-from-drive` while the daemon's sync writes the container's manifest."""
    from tests.test_sync_overlap import put
    e, c = E()
    put(e, os.path.join(c["path"], "a.bin"), os.urandom(500))
    e.svc.handle("scan", {})

    def sync():
        j = e.svc._submit("sync", c["id"], "auto", {"force": True})
        e.svc.run_jobs()
        return j.state, (j.result or {}).get("errors")
    one, two, beside = overlap(sync, "manifest.after_tmp_written",
                               lambda: e.svc.handle("unregister", {"container": c["id"], "delete_from_drive": True}))
    return beside, f"sync: {short(one)} | unregister: {short(two)} | managed {e.svc.ctx.row(c['id'])['managed']} | " \
                   f"violations {e.fd.violations}"


def case_undo_move_sync(E):
    """`hotswap undo` of a rename moves the folder back while the daemon uploads from it."""
    from tests.test_sync_overlap import put
    e, c = E()
    new = c["path"] + "-renamed"
    os.rename(c["path"], new)
    e.svc.handle("scan", {})
    entry = e.svc.db.one("SELECT id FROM oplog WHERE kind='rename' ORDER BY id DESC")["id"]
    put(e, os.path.join(new, "a.bin"), b"edited" * 50)
    e.svc.handle("scan", {})

    def sync():
        j = e.svc._submit("sync", c["id"], "auto", {"force": True})
        e.svc.run_jobs()
        return j.state, (j.result or {}).get("errors")
    one, two, beside = overlap(sync, "upload.after_planned", lambda: e.svc.handle("undo", {"id": entry}))
    txt = f"sync: {short(one)} | undo: {short(two)} | back-off {e.svc.ctx.row(c['id'])['retry_count']}"
    for _ in range(3):
        e.clock.advance(minutes=31)
        e.svc.tick(force_scan=True)
        e.svc.run_jobs()
    return beside, f"{txt} | after 3 more ticks: {set(e.files(c['id']).values())}, {problems(e, c['id'])}"


def case_rewrite_tick(E):
    """`hotswap resolve --action rewrite_manifest` beside a tick."""
    e, c = E()
    e.offload("g1")
    key = f"{e.svc.ctx.area_id}/{e.svc.ctx.row(c['id'])['drive_path']}/.hotswap-manifest.json"
    e.fd.delete_raw(key)
    try:
        e.restore("g1")
    except Exception:                                        # noqa: BLE001 - it flags the container, as it should
        pass
    one, two, beside = overlap(lambda: e.svc.handle("resolve", {"container": c["id"], "action": "rewrite_manifest"}),
                               "manifest.after_tmp_written", tick_of(e))
    return beside, f"resolve: {short(one)} | tick ok={isinstance(two, dict)} | manifest live {key in e.fd.all_objects()}, " \
                   f"violations {e.fd.violations} | {problems(e, c['id'])}"


CASES = [case_scan_scan, case_scan_sync, case_register_tick, case_rebuild_tick, case_hook_tick, case_keep_offload,
         case_unkeep_restore, case_unregister_sync, case_undo_move_sync, case_rewrite_tick]


def main() -> int:
    """Run the named probes (all by default) and print what each saw."""
    from tests.harness import sandbox as _sb
    sb = _sb.create()
    os.environ["HOTSWAP_SANDBOX"] = sb
    os.environ["HOTSWAP_SANDBOX_OWNER"] = str(os.getpid())
    from tests.harness.campaign import XDG
    for var, sub in XDG:
        d = os.path.join(sb, sub)
        os.makedirs(d, mode=0o700, exist_ok=True)
        os.environ[var] = d
    from tests.test_integrity_faults import new_env

    def E():
        e = new_env("aud")
        return e, e.make("Games", "g1", {"a.bin": 3000, "b.bin": 2000, "save.dat": b"one " * 50})
    try:
        for case in CASES:
            print(f"{case.__name__[5:]}: {case.__doc__.splitlines()[0]}")
            try:
                beside, text = case(E)
                print(f"  ran beside each other: {beside}\n  " + text.replace(" | ", "\n  ").replace(" || ", "\n  "))
            except Exception as x:                           # noqa: BLE001 - a probe that broke says so
                import traceback
                print("  PROBE BROKE: " + "".join(traceback.format_exception(x))[-1500:])
            print(flush=True)
    finally:
        ok, why = _sb.remove(sb)
        if not ok:
            print(f"sandbox left: {sb}: {why}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
