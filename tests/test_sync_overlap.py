"""A sync typed by hand (`hotswap sync`, on the connection's thread) and the daemon's own sync of the same container (a job on the
worker) must never run beside each other (B82).

Every case holds one of the two at a crash point, edits the file, lets the other one start, and lets the first go on. After
both are done:

  - at no moment did two syncs of the container run at once;
  - Drive saw no overwrite or removal without a history move, and no second object of the same name;
  - everything that was ever live on Drive is still there, live or in the history;
  - every SYNCED row equals the live object, and the manifest lists the same hashes;
  - neither of the two reports an error, and the container has no back-off (which B81 would then sit out).
"""
import os
import threading
import time

import pytest

from hotswap import faults, service, service_containers, service_jobs, service_tick
from hotswap.errors import AreaUnmounted, Refused
from tests.harness.env import Env
from tests.test_crash import child
from tests.harness.overlap import AUTO, POINTS, STUCK_S, TYPED, Pair

V0, A, B, C = (b"version 0 " * 50, b"version A, changed " * 60, b"version B, a second later " * 70,
              b"version C, saved once more " * 80)

# the file is hashed and not sent yet: an edit here is what gets sent, and that ONE sync reports that the hashes differ
EDIT_IS_SENT = ("history.after_op_planned", "history.after_move", "upload.after_planned", "drive.upload_started")
NEW_FILE = [p for p in POINTS if p not in ("history.after_op_planned", "history.after_move")]


def put(e, path, data):
    with open(path, "wb") as fh:
        fh.write(data)
    e.clock.advance(seconds=1)


def world(kind, fresh):
    """A container with one file the two syncs fight over. `fresh`: it was never uploaded."""
    e = Env(name="ovl")
    e.start()
    if kind == "dir":
        e.add_collection("Games")
        c = e.make("Games", "g1", {"save.dat": V0, "other.bin": 3000}, sync=not fresh)
        return e, c["id"], os.path.join(c["path"], "save.dat"), "save.dat"
    d = e.add_collection("Files", mode="file")
    path = os.path.join(d, "report.pdf")
    put(e, path, V0)
    e.svc.handle("scan", {})
    cid = e.svc.db.one("SELECT id FROM containers WHERE kind='file'")["id"]
    if not fresh:
        e.sync(cid)
    return e, cid, path, e.svc.db.one("SELECT rel FROM files WHERE container_id=?", (cid,))["rel"]


def check(p, rel):
    e, cid = p.e, p.cid
    wrong = []
    if p.syncs["most"] > 1:
        wrong.append(f"{p.syncs['most']} syncs of one container ran at once")
    if e.fd.violations:
        wrong.append(f"overwritten without a history move: {e.fd.violations}")
    if e.fd.duplicates:
        wrong.append(f"two objects of one name on Drive: {sorted(e.fd.duplicates)}")
    objs = e.fd.all_objects()
    for path, md5s in p.live.items():
        for m in md5s:
            if path.endswith(".hotswap-manifest.json"):
                continue                                    # an old manifest is kept too, checked by the violations
            if m not in objs.values():
                wrong.append(f"a version of {path} that was live on Drive is gone (not live, not in the history)")
    row = e.svc.ctx.row(cid)
    base = f"{e.svc.ctx.area_id}/{row['drive_path']}"
    for f in e.svc.ctx.file_rows(cid):
        if f["state"] == "SYNCED" and f["type"] == "file":
            if objs.get(f"{base}/{f['rel']}") != f["drive_md5"]:
                wrong.append(f"{f['rel']} is SYNCED with {f['drive_md5']}, live is {objs.get(base + '/' + f['rel'])}")
            if f["error"]:
                wrong.append(f"{f['rel']} is SYNCED and carries an error: {f['error']}")
    man = {}
    try:
        man = {m["path"]: m["md5"] for m in e.svc.sync.live_manifest(row)["files"]}
    except TypeError:
        wrong.append("no live manifest")
    f = e.svc.db.one("SELECT * FROM files WHERE container_id=? AND rel=?", (cid, rel))
    if man and man.get(rel) != f["drive_md5"]:
        wrong.append(f"the manifest says {man.get(rel)}, the record {f['drive_md5']}")
    if row["attention"]:
        wrong.append(f"attention: {row['attention']}")
    if row["retry_count"]:
        wrong.append(f"a back-off was set: {row['last_error']}")
    for who in (AUTO, TYPED):
        out = p.out[who]
        if who == AUTO:
            out = {**(out["result"] or {}), "raised": out["error"]}
        errors = list(out.get("errors", []))
        if who == p.first and p.point in EDIT_IS_SENT:      # its own business: it says so, and the next sync proves it
            errors = [x for x in errors if not (x.startswith(f"{rel}: ") and "does not match" in x)]
        if errors or out.get("raised"):
            wrong.append(f"the {who} sync failed: {out}")
    assert not wrong, "\n".join(wrong)


@pytest.mark.parametrize("kind", ["dir", "file"])
@pytest.mark.parametrize("first", [AUTO, TYPED])
@pytest.mark.parametrize("point", POINTS)
def test_an_edit_and_a_second_sync_while_the_first_replaces_a_file(point, first, kind):
    e, cid, path, rel = world(kind, fresh=False)
    put(e, path, A)
    e.svc.handle("scan", {})
    p = Pair(e, cid, first=first, point=point).run(lambda: put(e, path, B))
    assert p.was_held, f"the first sync never reached {point}: {p.out}"
    check(p, rel)
    e.svc.handle("sync", {"container": cid})                # whatever is left to do is an ordinary sync
    e.svc.handle("sync", {"container": cid})
    assert set(e.files(cid).values()) == {"SYNCED"}
    key = f"{e.svc.ctx.area_id}/{e.svc.ctx.row(cid)['drive_path']}/{rel}"
    assert e.fd.peek(key) == B, "the newest version is the one on Drive"
    check(p, rel)


@pytest.mark.parametrize("kind", ["dir", "file"])
@pytest.mark.parametrize("first", [AUTO, TYPED])
@pytest.mark.parametrize("point", NEW_FILE)
def test_an_edit_and_a_second_sync_during_the_very_first_upload(point, first, kind):
    """Runbook step 3.3: the container has just been registered and the owner types `hotswap sync`."""
    e, cid, path, rel = world(kind, fresh=True)
    p = Pair(e, cid, first=first, point=point).run(lambda: put(e, path, B))
    assert p.was_held, f"the first sync never reached {point}: {p.out}"
    check(p, rel)
    e.svc.handle("sync", {"container": cid})
    e.svc.handle("sync", {"container": cid})
    assert set(e.files(cid).values()) == {"SYNCED"}
    check(p, rel)


@pytest.mark.parametrize("kind", ["dir", "file"])
@pytest.mark.parametrize("first", [AUTO, TYPED])
@pytest.mark.parametrize("fresh", [True, False])
@pytest.mark.parametrize("point", ["upload.after_planned", "drive.upload_started"])
def test_a_version_the_second_sync_proved_is_never_lost(point, fresh, first, kind):
    """Saved three times: the first sync is held just before its transfer, the second one uploads and proves version B,
    and the file is saved again. The held transfer reads the file NOW, and must not put it over B without keeping B."""
    e, cid, path, rel = world(kind, fresh)
    if not fresh:
        put(e, path, A)
        e.svc.handle("scan", {})
    p = Pair(e, cid, first=first, point=point).run(lambda: put(e, path, B), then=lambda: put(e, path, C))
    assert p.was_held
    for _ in range(3):
        e.svc.handle("sync", {"container": cid})
    objs = set(e.fd.all_objects().values())
    gone = {k: m - objs for k, m in p.live.items() if not k.endswith(".hotswap-manifest.json") and m - objs}
    assert not gone, f"LOST: versions that were live on Drive are neither live nor in the history: {gone}"
    assert p.syncs["most"] == 1 and e.fd.violations == [] and not e.fd.duplicates, \
        f"{p.syncs['most']} at once; {e.fd.violations}; duplicates {e.fd.duplicates}"
    assert set(e.files(cid).values()) == {"SYNCED"}
    assert e.fd.peek(f"{e.svc.ctx.area_id}/{e.svc.ctx.row(cid)['drive_path']}/{rel}") == C


@pytest.mark.parametrize("first", [AUTO, TYPED])
@pytest.mark.parametrize("point", NEW_FILE)
def test_the_same_with_no_edit_at_all(point, first):
    """Nobody changes anything: the daemon is uploading a new container and the owner types `sync`."""
    e, cid, path, rel = world("dir", fresh=True)
    p = Pair(e, cid, first=first, point=point).run(lambda: None)
    assert p.was_held
    check(p, rel)


# ---- what else the one lock holds apart, and what it does not hold up --------------------------------------------------
class Held:
    """`what()` on a thread of its own, stopped at a crash point until the block ends."""

    def __init__(self, what, point):
        self.what, self.point = what, point
        self.at, self.go = threading.Event(), threading.Event()
        self.t = threading.Thread(target=self._run, name="held", daemon=True)
        self.out = None

    def _run(self):
        try:
            self.out = self.what()
        except Exception as x:                               # noqa: BLE001 - looked at by the test
            self.out = x

    def _hook(self, name):
        if name == self.point and threading.current_thread() is self.t and not self.at.is_set():
            self.at.set()
            self.go.wait(STUCK_S)

    def __enter__(self):
        faults.set_hook(self._hook)
        self.t.start()
        assert self.at.wait(5), f"{self.point} was never reached: {self.out}"
        return self

    def release(self):
        self.go.set()
        self.t.join(STUCK_S)
        assert not self.t.is_alive(), "the held thread is stuck"
        return self.out

    def __exit__(self, *a):
        self.go.set()
        self.t.join(STUCK_S)
        faults.set_hook(None)


def beside(what):
    """Start `what` on another thread and give it a moment. Returns (thread, results)."""
    out: list = []

    def run():
        try:
            out.append(what())
        except Exception as x:                               # noqa: BLE001
            out.append(x)
    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(0.5)
    return t, out


def edited():
    e, cid, path, _rel = world("dir", fresh=False)
    put(e, path, A)
    e.svc.handle("scan", {})
    return e, cid, path


def worker_sync(e, cid):
    e.svc._submit("sync", cid, "auto", {"force": True})
    return e.svc.run_jobs


def typed_sync(e, cid):
    return lambda: e.svc.handle("sync", {"container": cid})


def test_a_waiting_sync_does_not_hold_up_status_and_gets_its_turn():
    e, cid, path = edited()
    with Held(worker_sync(e, cid), "upload.after_transfer") as h:
        put(e, path, B)
        t, out = beside(typed_sync(e, cid))
        assert t.is_alive() and out == [], f"the typed sync did not wait: {out}"
        began = time.time()
        assert e.svc.handle("status", {}) and e.svc.handle("jobs", {}) and e.svc.handle("list", {})
        assert time.time() - began < 2, "status, jobs and list must answer while a sync waits"
        h.release()
        t.join(STUCK_S)
    assert out[0]["synced"]["g1"]["errors"] == [], out
    assert e.files(cid)["save.dat"] == "SYNCED"


def test_two_syncs_typed_at_once():
    e, cid, path = edited()
    with Held(typed_sync(e, cid), "upload.after_transfer") as h:
        put(e, path, B)
        t, out = beside(typed_sync(e, cid))
        assert t.is_alive() and out == [], out
        h.release()
        t.join(STUCK_S)
    assert out[0]["synced"]["g1"]["errors"] == [] and e.files(cid)["save.dat"] == "SYNCED"


def test_a_tick_waits_for_a_typed_sync():
    """A tick writes manifests too (deletions past their grace, an interrupted replace)."""
    e, cid, _path = edited()
    with Held(typed_sync(e, cid), "manifest.after_tmp_written") as h:
        t, out = beside(lambda: e.svc.tick(force_scan=True))
        assert t.is_alive() and out == [], out
        h.release()
        t.join(STUCK_S)
    assert isinstance(out[0], dict), out


def test_an_offload_waits_for_a_typed_sync_of_the_same_container():
    e, cid, _path = edited()
    with Held(typed_sync(e, cid), "upload.after_planned") as h:
        job = e.svc._submit("offload", cid, "user", {"manual": True, "force": True})
        t, _out = beside(e.svc.run_jobs)
        assert t.is_alive() and job.state == "queued", f"the offload ran beside the sync: {job.state}"
        h.release()
        t.join(STUCK_S)


def test_a_sync_that_never_gets_its_turn_says_busy_and_changes_nothing(monkeypatch):
    monkeypatch.setattr(service, "SYNC_WAIT_S", 0.2)
    e, cid, _path = edited()
    with Held(worker_sync(e, cid), "upload.after_planned") as h:
        t, out = beside(typed_sync(e, cid))
        t.join(STUCK_S)
        assert isinstance(out[0], Refused) and out[0].code == "busy" and "was not synced" in str(out[0]), out
        h.release()
    assert typed_sync(e, cid)()["synced"]["g1"]["errors"] == []


def test_the_area_is_checked_again_after_the_wait(monkeypatch):
    """Unmounted during the wait: the sync that gets its turn then touches nothing, not even the records."""
    e, cid, _path = edited()
    with Held(worker_sync(e, cid), "manifest.after_rename") as h:
        t, out = beside(typed_sync(e, cid))
        assert t.is_alive() and out == [], out
        scans = []
        for module in (service_containers, service_jobs, service_tick):      # every part of the service that scans
            monkeypatch.setattr(module, "scan_container", lambda *a, **k: scans.append(a))
        marker = os.path.join(e.svc.ctx.mount, ".hotswap-area-id")
        os.rename(marker, marker + ".away")
        h.release()
        t.join(STUCK_S)
    os.rename(marker + ".away", marker)
    assert isinstance(out[0], AreaUnmounted) and scans == [], (out, scans)


def test_the_real_worker_loop_and_a_typed_sync():
    """`serve_jobs` itself, as the daemon runs it."""
    e, cid, path = edited()
    stop = threading.Event()
    e.svc._submit("sync", cid, "auto", {"force": True})
    with Held(lambda: e.svc.serve_jobs(stop, 3600), "upload.after_transfer") as h:
        put(e, path, B)
        t, out = beside(typed_sync(e, cid))
        assert t.is_alive() and out == [], out
        stop.set()
        h.release()
        t.join(STUCK_S)
    assert out[0]["synced"]["g1"]["errors"] == [] and e.files(cid)["save.dat"] == "SYNCED"


# ---- killed while both are under way --------------------------------------------------------------------------------
def crash_world(kind):
    e, cid, path, rel = world(kind, fresh=False)
    put(e, path, A)
    e.svc.handle("scan", {})
    return e, cid, path, rel


def steps_of_both(kind, first):
    """Every crash point one clean run of the two goes through: [(name, how many times)]."""
    e, cid, path, rel = crash_world(kind)
    trace = os.path.join(e.root, "trace.txt")
    r = child(e, "overlap", cid, {"first": first, "edit": {path: B.decode()}}, trace=trace)
    assert r.returncode == 0, r.stderr[-2000:]
    hits: dict[str, int] = {}
    for name in open(trace).read().split():
        hits[name] = hits.get(name, 0) + 1
    assert hits["sync.before_upload"] >= 2, f"both syncs must have work to do: {hits}"
    return [(n, i) for n, k in sorted(hits.items()) for i in range(1, k + 1)]


@pytest.mark.parametrize("kind", ["dir", "file"])
@pytest.mark.parametrize("first", [AUTO, TYPED])
def test_killed_at_every_step_with_a_second_sync_waiting(first, kind):
    killed = 0
    for name, n in steps_of_both(kind, first):
        at = f"{name}#{n}"
        e, cid, path, rel = crash_world(kind)
        r = child(e, "overlap", cid, {"first": first, "edit": {path: B.decode()}}, crash=at)
        assert r.returncode in (0, -9), (at, r.stderr[-2000:])
        killed += r.returncode == -9
        e.restart()
        e.start()                                            # recovery first
        for _ in range(3):                                   # any back-off, and whatever waits for a tick
            e.clock.advance(minutes=31)
            e.svc.tick(force_scan=True)
            e.svc.run_jobs()
        e.svc.handle("sync", {"container": cid})
        objs = e.fd.all_objects()
        key = f"{e.svc.ctx.area_id}/{e.svc.ctx.row(cid)['drive_path']}/{rel}"
        assert open(path, "rb").read() in (A, B), at
        assert e.fd.peek(key) == open(path, "rb").read(), f"{at}: the live object is not the file"
        assert set(e.files(cid).values()) == {"SYNCED"}, f"{at}: {e.files(cid)}"
        assert any(e.fd.peek(k) == V0 for k in objs if "/.history/" in k), f"{at}: the first version is not in the history"
        assert not e.svc.db.q("SELECT * FROM uploads"), f"{at}: an upload entry was left"
        assert not e.svc.db.q("SELECT * FROM remote_ops WHERE status IN ('PLANNED','MOVED')"), f"{at}: an open Drive op"
        assert [k for k in objs if k.endswith(".hotswap-tmp")] == [], f"{at}: a scratch object was left"
        rep = e.svc.handle("verify", {"container": cid, "wait": 60})["result"]
        assert rep["ok"], f"{at}: {[f for c in rep['containers'] for f in c['files'] if f['status'] != 'OK']}"
        e.svc.close()
    assert killed >= 10, f"only {killed} kills happened"
