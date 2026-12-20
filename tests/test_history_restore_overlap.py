"""`hotswap history-restore` (on the connection's thread) and the daemon's own sync of the same container (a job on the worker)
must never run beside each other (B84). They take turns with the lock a typed sync takes (D74, D78).

As in test_sync_overlap.py, one of the two is held at a step, the other is started, and the first goes on. The history is the
owner's undo, so after both are done: every version that was ever live on Drive is still there, live or in the history;
nothing was overwritten without its history move; there is one object per name; record, manifest and Drive agree.
"""
import os
import threading
import time

import pytest

from hotswap import service
from hotswap.errors import AreaUnmounted, Refused
from hotswap.util import md5_bytes
from tests.harness.overlap import AUTO, POINTS, RESTORE_POINTS, STUCK_S, TYPED, Pair
from tests.test_crash import child
from tests.test_sync_overlap import A, B, V0, Held, beside, check, put, typed_sync, world, worker_sync

V1 = b"version 1, the one Drive holds now " * 55


def history_world(kind):
    """V0 is in the history, V1 is live, A is saved and not uploaded yet. Returns also the arguments that put V0 back."""
    e, cid, path, rel = world(kind, fresh=False)
    put(e, path, V1)
    e.svc.handle("sync", {"container": cid})
    vs = e.svc.handle("history-list", {"container": cid, "path": rel})["versions"]
    assert [v["md5"] for v in vs] == [md5_bytes(V0)]
    put(e, path, A)
    e.svc.handle("scan", {})
    return e, cid, path, rel, {"container": cid, "path": rel, "version": vs[0]["version"], "replace_local": True}


def restore(e, ask):
    return lambda: e.svc.handle("history-restore", ask)


def on_drive(e, *versions):
    have = set(e.fd.all_objects().values())
    return [v[:12] for v in versions if md5_bytes(v) not in have]


def key(e, cid, rel):
    return f"{e.svc.ctx.area_id}/{e.svc.ctx.row(cid)['drive_path']}/{rel}"


@pytest.mark.parametrize("kind", ["dir", "file"])
@pytest.mark.parametrize("first,point", [(AUTO, p) for p in POINTS] + [(TYPED, p) for p in RESTORE_POINTS])
def test_a_history_restore_and_the_daemons_sync_take_turns(first, point, kind):
    e, cid, path, rel, ask = history_world(kind)
    p = Pair(e, cid, first=first, point=point, typed=restore(e, ask)).run(lambda: None)
    assert p.was_held, f"the first one never reached {point}: {p.out}"
    assert not p.overtook, f"the second ran beside the first: {p.out}"
    assert p.out[TYPED].get("local_outcome") == "placed", p.out
    check(p, rel)
    assert on_drive(e, V0, V1) == [], "a version that Drive held is gone"
    if first == AUTO:
        assert on_drive(e, A) == [], "the sync had put A on Drive; it must be in the history now"
    assert open(path, "rb").read() == V0 and e.fd.peek(key(e, cid, rel)) == V0
    e.svc.handle("sync", {"container": cid})                # and nothing is left to do or to undo
    assert open(path, "rb").read() == V0 and e.fd.peek(key(e, cid, rel)) == V0
    assert set(e.files(cid).values()) == {"SYNCED"}
    assert e.svc.handle("verify", {"container": cid, "wait": 60})["result"]["ok"]
    check(p, rel)


@pytest.mark.parametrize("kind", ["dir", "file"])
@pytest.mark.parametrize("point", RESTORE_POINTS)
def test_saved_again_while_it_is_put_back(point, kind):
    """The file is saved during the restore, and the daemon's sync wants to upload it."""
    e, cid, path, rel, ask = history_world(kind)
    p = Pair(e, cid, first=TYPED, point=point, typed=restore(e, ask)).run(lambda: put(e, path, B))
    assert p.was_held and not p.overtook, p.out
    assert e.fd.violations == [] and not e.fd.duplicates
    for _ in range(2):
        e.svc.handle("sync", {"container": cid})
    assert on_drive(e, V0, V1) == []
    assert e.fd.peek(key(e, cid, rel)) == open(path, "rb").read()
    assert set(e.files(cid).values()) == {"SYNCED"}


# ---- the turn --------------------------------------------------------------------------------------------------------------
def test_it_waits_for_the_sync_and_status_still_answers():
    e, cid, path, rel, ask = history_world("dir")
    with Held(worker_sync(e, cid), "upload.after_transfer") as h:
        t, out = beside(restore(e, ask))
        assert t.is_alive() and out == [], f"it did not wait: {out}"
        began = time.time()
        assert e.svc.handle("status", {}) and e.svc.handle("jobs", {}) and e.svc.handle("list", {})
        assert time.time() - began < 2
        h.release()
        t.join(STUCK_S)
    assert out[0]["local_outcome"] == "placed" and open(path, "rb").read() == V0
    assert on_drive(e, V0, V1, A) == []


@pytest.mark.parametrize("other", ["typed sync", "tick", "second restore"])
def test_everything_else_that_takes_turns_waits_for_it(other):
    e, cid, _path, _rel, ask = history_world("dir")
    what = {"typed sync": typed_sync(e, cid), "tick": lambda: e.svc.tick(force_scan=True),
            "second restore": restore(e, ask)}[other]
    with Held(restore(e, ask), "history_restore.after_move") as h:
        t, out = beside(what)
        assert t.is_alive() and out == [], out
        assert h.release()["local_outcome"] == "placed"
        t.join(STUCK_S)
    if other == "second restore":                            # the first one replaced the file it was asked to replace (B90)
        assert isinstance(out[0], Refused) and out[0].code == "file_changed", out
    else:
        assert isinstance(out[0], dict), out
    assert e.fd.violations == [] and not e.fd.duplicates and on_drive(e, V0, V1) == []


def test_it_gives_up_with_busy_and_changes_nothing(monkeypatch):
    monkeypatch.setattr(service, "SYNC_WAIT_S", 0.2)
    e, cid, path, _rel, ask = history_world("dir")
    with Held(worker_sync(e, cid), "upload.after_planned") as h:
        t, out = beside(restore(e, ask))
        t.join(STUCK_S)
        assert isinstance(out[0], Refused) and out[0].code == "busy" and "nothing was restored" in str(out[0]), out
        assert open(path, "rb").read() == A
        h.release()
    assert restore(e, ask)()["local_outcome"] == "placed"


def test_the_area_is_checked_again_after_the_wait():
    e, cid, _path, _rel, ask = history_world("dir")
    marker = os.path.join(e.svc.ctx.mount, ".hotswap-area-id")
    with Held(worker_sync(e, cid), "manifest.after_rename") as h:
        t, out = beside(restore(e, ask))
        assert t.is_alive() and out == [], out
        os.rename(marker, marker + ".away")
        h.release()
        before = e.fd.all_objects()
        t.join(STUCK_S)
    os.rename(marker + ".away", marker)
    assert isinstance(out[0], AreaUnmounted) and e.fd.all_objects() == before, out


def test_an_offload_queued_during_the_wait_refuses_it():
    """What was true before the wait is asked again after it: the container has an offload in the queue by then."""
    e, cid, path, _rel, ask = history_world("dir")
    with Held(worker_sync(e, cid), "upload.after_transfer") as h:
        t, out = beside(restore(e, ask))
        assert t.is_alive() and out == [], out
        job = e.svc._submit("offload", cid, "user", {"manual": True, "force": True})
        job.state, job.wake_at = "waiting_network", e.clock.now() + 3600       # the held worker must not simply run it
        h.release()
        t.join(STUCK_S)
    assert isinstance(out[0], Refused) and out[0].code == "busy", out
    assert open(path, "rb").read() == A


def test_a_container_offloaded_during_the_wait_is_seen_as_it_is_now():
    e, cid, path, _rel, ask = history_world("dir")
    with e.svc._work:                                        # this thread is the worker
        t, out = beside(restore(e, ask))
        assert t.is_alive() and out == [], out
        e.svc._submit("offload", cid, "user", {"manual": True, "force": True})
        e.svc.run_jobs()
        assert e.svc.ctx.row(cid)["state"] == "OFFLOADED"
    t.join(STUCK_S)
    assert isinstance(out[0], dict) and out[0]["next_restore_downloads_it"] and not out[0]["replaced_local"], out
    assert not os.path.exists(path) and e.svc.ctx.row(cid)["state"] == "OFFLOADED"
    e.svc.handle("restore", {"container": cid, "wait": 60})
    assert open(path, "rb").read() == V0 and on_drive(e, V0, V1, A) == []


def test_what_is_refused_is_refused_at_once():
    """A question or a refusal must not need an hour of waiting."""
    e, cid, _path, _rel, ask = history_world("dir")
    with Held(worker_sync(e, cid), "upload.after_transfer") as h:
        for bad, code in (({**ask, "replace_local": False}, "needs_confirmation"), ({**ask, "path": "../x"}, "bad_request"),
                          ({**ask, "container": "nope"}, "not_found")):
            t, out = beside(restore(e, bad))
            assert not t.is_alive() and isinstance(out[0], Refused) and out[0].code == code, (bad, out)
        h.release()


def test_a_relative_time_means_the_moment_it_was_typed():
    """`--at 30s`, then a long wait: still 30 seconds before the command, not before its turn."""
    e, cid, path, _rel, ask = history_world("dir")
    e.clock.advance(seconds=3600)
    ask = {k: v for k, v in ask.items() if k != "version"} | {"at": "30s"}
    with Held(worker_sync(e, cid), "manifest.after_rename") as h:      # A is live, V1 went to the history a moment ago
        t, out = beside(restore(e, ask))
        assert t.is_alive() and out == [], out
        e.clock.advance(seconds=600)
        h.release()
        t.join(STUCK_S)
    assert isinstance(out[0], dict), out
    assert open(path, "rb").read() == V1, "V1 was the live version 30 seconds before the command"


def test_the_real_worker_loop_and_a_history_restore():
    e, cid, path, _rel, ask = history_world("dir")
    stop = threading.Event()
    e.svc._submit("sync", cid, "auto", {"force": True})
    with Held(lambda: e.svc.serve_jobs(stop, 3600), "upload.after_transfer") as h:
        t, out = beside(restore(e, ask))
        assert t.is_alive() and out == [], out
        stop.set()
        h.release()
        t.join(STUCK_S)
    assert out[0]["local_outcome"] == "placed" and open(path, "rb").read() == V0 and on_drive(e, V0, V1, A) == []


# ---- killed while both are under way ------------------------------------------------------------------------------------
def both_have_work(kind, first):
    """As history_world. Restore first: a second file waits to be uploaded (a folder only), or the sync after it has nothing
    to do and only the steps of the restore are tried."""
    e, cid, path, rel, ask = history_world(kind)
    if (kind, first) == ("dir", TYPED):
        put(e, os.path.join(os.path.dirname(path), "other.dat"), b"saved too " * 99)
        e.svc.handle("scan", {})
    return e, cid, path, rel, {"first": first, "edit": {}, "restore": ask}


def steps_of_both(kind, first):
    e, cid, _path, _rel, extra = both_have_work(kind, first)
    trace = os.path.join(e.root, "trace.txt")
    r = child(e, "overlap", cid, extra, trace=trace)
    assert r.returncode == 0, r.stderr[-2000:]
    hits: dict[str, int] = {}
    for name in open(trace).read().split():
        hits[name] = hits.get(name, 0) + 1
    assert hits.get("history_restore.after_move") == 1, f"the restore did not run: {hits} {r.stdout[-800:]}"
    return [(n, i) for n, k in sorted(hits.items()) for i in range(1, k + 1)]


@pytest.mark.parametrize("kind", ["dir", "file"])
@pytest.mark.parametrize("first", [AUTO, TYPED])
def test_killed_at_every_step_of_both(first, kind):
    killed, steps = 0, steps_of_both(kind, first)
    for name, n in steps:
        at = f"{name}#{n}"
        e, cid, path, rel, extra = both_have_work(kind, first)
        r = child(e, "overlap", cid, extra, crash=at)
        assert r.returncode in (0, -9), (at, r.stderr[-2000:])
        killed += r.returncode == -9
        assert on_drive(e, V0, V1) == [], f"{at}: a version is gone right after the kill"
        e.restart()
        e.start()
        for _ in range(3):
            e.clock.advance(minutes=31)
            e.svc.tick(force_scan=True)
            e.svc.run_jobs()
        e.svc.handle("sync", {"container": cid})
        assert on_drive(e, V0, V1) == [], f"{at}: a version that Drive held is gone"
        assert open(path, "rb").read() in (A, V0), at
        assert e.fd.peek(key(e, cid, rel)) == open(path, "rb").read(), f"{at}: the live object is not the file"
        assert set(e.files(cid).values()) == {"SYNCED"}, f"{at}: {e.files(cid)}"
        assert e.fd.violations == [] and not e.fd.duplicates, at
        assert not e.svc.db.q("SELECT * FROM uploads"), at
        assert not e.svc.db.q("SELECT * FROM remote_ops WHERE status IN ('PLANNED','MOVED')"), at
        rep = e.svc.handle("verify", {"container": cid, "wait": 60})["result"]
        assert rep["ok"], f"{at}: {[f for c in rep['containers'] for f in c['files'] if f['status'] != 'OK']}"
        e.svc.close()
    assert killed == len(steps) >= 9, f"{killed} kills at {len(steps)} steps"
    print(f"killed at {killed} steps")
