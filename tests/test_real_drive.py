"""Phase 6: the same ideas against the REAL Google Drive, inside ONE throwaway folder `HotSwap-TEST-<timestamp>`.

Skipped unless HOTSWAP_REAL_DRIVE_BASE is set to `<remote>:HotSwap-TEST-YYYYMMDD-HHMMSS` (any other value is refused:
the real `HotSwap/` folder can never be the target). Small files only (the module asserts it stays under 50 MB of
uploads). Timings go to the JSON-lines file named by HOTSWAP_REAL_DRIVE_OUT.

    HOTSWAP_REAL_DRIVE_BASE=gdrive:HotSwap-TEST-20261207-004613 HOTSWAP_REAL_DRIVE_OUT=/tmp/x.jsonl \
        python3 -m pytest tests/test_real_drive.py -q

The folder is created beforehand and removed afterwards by scripts/real_drive_cleanup.py (verified listing).
Local side: the usual sandbox area; nothing here can reach /mnt/hotswap.
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time

import pytest

from hotswap.config import default_config
from hotswap.errors import DuplicateName, Offline, RateLimited, RemoteError
from hotswap.history import DriveStore
from hotswap.rclone import RcloneRemote, _classify
from hotswap.util import FakeClock, md5_file
from tests.conftest import sandbox_root
from tests.harness.env import MB, Env

BASE = os.environ.get("HOTSWAP_REAL_DRIVE_BASE", "")
OUT = os.environ.get("HOTSWAP_REAL_DRIVE_OUT", "")
OK_BASE = re.fullmatch(r"[A-Za-z0-9_.-]+:HotSwap-TEST-\d{8}-\d{6}", BASE) is not None
pytestmark = pytest.mark.skipif(not OK_BASE, reason="set HOTSWAP_REAL_DRIVE_BASE=<remote>:HotSwap-TEST-YYYYMMDD-HHMMSS")
if OK_BASE and not os.environ.get("RCLONE_CONFIG"):
    # conftest points HOME / XDG_* at the sandbox; only rclone's own config (the Drive login) is taken from the real home,
    # by path. It is only read by rclone, never copied, printed or written.
    from tests.harness.realhome import real_home
    os.environ["RCLONE_CONFIG"] = os.path.join(real_home(), ".config", "rclone", "rclone.conf")
LIMIT = 50 * MB
UPLOADED = [0]


def rec(label: str, secs: float, **extra) -> None:
    line = json.dumps({"label": label, "seconds": round(secs, 2), **extra})
    print(f"[real-drive] {line}", file=sys.stderr)
    if OUT:
        with open(OUT, "a") as fh:
            fh.write(line + "\n")


class Counting(RcloneRemote):
    """RcloneRemote that adds up the bytes it uploads (the 50 MB budget) and times every call."""

    kill_after = None                 # seconds: the next batch `rclone copy` is SIGKILLed after this long

    def _run(self, args, **kw):
        if args[0] == "copy" and self.kill_after:
            secs, self.kill_after = self.kill_after, None
            p = subprocess.Popen([self.binary, *args, *self._common()], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
            try:
                p.communicate(kw.get("stdin"), timeout=secs)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
                rec("batch rclone killed", secs)
                raise Offline("connection lost (the test killed rclone mid-batch)")
            raise AssertionError("the batch finished before it could be killed")
        return super()._run(args, **kw)

    def upload_many(self, local_root, prefix, rels, *, nbytes=0):
        UPLOADED[0] += nbytes
        assert UPLOADED[0] < LIMIT, "real-Drive test budget (50 MB of uploads) exceeded"
        t = time.time()
        super().upload_many(local_root, prefix, rels, nbytes=nbytes)
        rec("upload batch", time.time() - t, files=len(rels), bytes=nbytes)

    def download_many(self, prefix, local_root, rels, *, nbytes=0):
        t = time.time()
        super().download_many(prefix, local_root, rels, nbytes=nbytes)
        rec("download batch", time.time() - t, files=len(rels), bytes=nbytes)

    def lsjson(self, path="", recursive=False):
        t = time.time()
        out = super().lsjson(path, recursive)
        if recursive:
            rec("recursive listing", time.time() - t, entries=len(out))
        return out

    def upload(self, local, path):
        UPLOADED[0] += os.path.getsize(local)
        assert UPLOADED[0] < LIMIT, "real-Drive test budget (50 MB of uploads) exceeded"
        t = time.time()
        super().upload(local, path)
        rec("upload", time.time() - t, bytes=os.path.getsize(local))

    def write_bytes(self, path, data):
        UPLOADED[0] += len(data)
        t = time.time()
        super().write_bytes(path, data)
        rec("write_bytes (rcat)", time.time() - t, bytes=len(data))

    def download(self, path, local):
        t = time.time()
        super().download(path, local)
        rec("download", time.time() - t, bytes=os.path.getsize(local))

    def stat(self, path):
        t = time.time()
        try:
            return super().stat(path)
        finally:
            rec("stat (list parent)", time.time() - t)

    def moveto(self, src, dst):
        t = time.time()
        super().moveto(src, dst)
        rec("moveto (server side)", time.time() - t)


RUN_ID = os.urandom(3).hex()        # every run uses its own sub-folders, so leftovers of an earlier run can never leak in


def remote(sub: str, **kw) -> Counting:
    assert BASE.split(":", 1)[1].startswith("HotSwap-TEST-")
    # the daemon's own default transfer settings, so that the recorded timings are the ones a user would see
    s = default_config().sync
    return Counting(f"{BASE}/{sub}-{RUN_ID}", tpslimit=s.tpslimit, transfers=s.transfers, checkers=s.checkers,
                    bwlimit=s.bwlimit_while_active, **kw)


def rclone(*args, timeout=300) -> subprocess.CompletedProcess:
    t = time.time()
    r = subprocess.run(["rclone", *args], capture_output=True, text=True, timeout=timeout)
    rec("rclone " + args[0], time.time() - t)
    return r


def tmpdir() -> str:
    return tempfile.mkdtemp(prefix="real-", dir=sandbox_root())


def put(d: str, name: str, data: bytes) -> str:
    p = os.path.join(d, name)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as fh:
        fh.write(data)
    return p


# ---- 1. the basic operations and the model's assumptions about them ---------------------------------------------------------
def test_copyto_check_md5sum_lsjson_and_download_agree():
    d = tmpdir()
    rem = remote("t1")
    files = {"empty.bin": b"", "small.txt": os.urandom(1000), "one-mib.bin": os.urandom(1 * MB), "with space.txt": b"spaced"}
    for n, data in files.items():
        p = put(d, "src/" + n, data)
        t = time.time()
        rem.upload(p, n)
        e = rem.stat(n)
        assert e is not None and e.size == len(data) and e.md5 == md5_file(p), (n, e)      # model: size+md5 from lsjson
    es = {x.path: x for x in rem.lsjson("", recursive=True)}
    assert {n: x.md5 for n, x in es.items()} == {n: md5_file(os.path.join(d, "src", n)) for n in files}
    r = rclone("check", os.path.join(d, "src"), f"{BASE}/t1-{RUN_ID}")
    assert r.returncode == 0, r.stderr
    r = rclone("md5sum", f"{BASE}/t1-{RUN_ID}")
    assert sorted(ln.split()[0] for ln in r.stdout.splitlines()) == sorted(md5_file(os.path.join(d, "src", n)) for n in files)
    for n, data in files.items():
        out = os.path.join(d, "dl-" + n.replace(" ", "_"))
        rem.download(n, out)
        assert open(out, "rb").read() == data
    # absent things: model says None / [] and never an exception
    assert rem.stat("nope.txt") is None and rem.stat("nodir/nope.txt") is None and rem.lsjson("nodir") == []
    assert rem.reachable() is True
    t = time.time()
    rem.reachable()
    rec("reachable()", time.time() - t)


def test_server_side_move_into_history_keeps_bytes_and_does_not_reupload():
    from hotswap.config import build
    from hotswap.db import Database
    cfg = build({"mode": {"mode": "live"}}, live_allowed=True)
    db = Database(":memory:")
    clock = FakeClock(1_800_000_000.0)
    rem = remote("t2")
    store = DriveStore(rem, db, cfg, clock, "area1")
    d = tmpdir()
    v1 = os.urandom(1 * MB)
    v2 = os.urandom(1 * MB)
    p1, p2 = put(d, "v1", v1), put(d, "v2", v2)
    store.put_file(p1, "G/f.bin", md5=md5_file(p1), size=len(v1))
    clock.advance(60)
    before = UPLOADED[0]
    t = time.time()
    store.put_file(p2, "G/f.bin", md5=md5_file(p2), size=len(v2))
    rec("put_file overwrite (history move + upload, 1 MiB)", time.time() - t)
    assert UPLOADED[0] - before == len(v2), "only the NEW version is uploaded; the old one moves server side"
    live = store.stat("G/f.bin")
    assert live.md5 == md5_file(p2)
    vs = store.versions(path="G/f.bin")
    assert len(vs) == 1 and vs[0].md5 == md5_file(p1) and re.fullmatch(r"\d{8}-\d{6}-\d{6}", vs[0].version)
    # small-object write path used for manifests: rcat to a scratch name, history move, rename
    t = time.time()
    store.put_bytes("G/manifest.json", b'{"v": 1}')
    store.put_bytes("G/manifest.json", b'{"v": 2}')
    rec("put_bytes x2 (manifest path)", time.time() - t)
    assert store.read_json("G/manifest.json") == {"v": 2}
    assert [v.md5 for v in store.versions(path="G/manifest.json")] and store.stat("G/manifest.json.hotswap-tmp") is None


# ---- 2. offline, simulated --------------------------------------------------------------------------------------------------
def test_offline_by_bad_remote_name_and_by_dead_proxy(monkeypatch):
    bad = RcloneRemote("no-such-remote-xyz:HotSwap-TEST-x", tpslimit=4)
    t = time.time()
    assert bad.reachable() is False
    rec("reachable() with a remote name that does not exist", time.time() - t)
    with pytest.raises(RemoteError) as ei:
        bad.stat("a.txt")
    rec("error class for an unknown remote", 0, cls=type(ei.value).__name__, text=str(ei.value)[:120])
    # a real network failure: every HTTPS request goes to a proxy that is closed (refused) or unroutable (silence)
    for label, proxy in (("closed port", "http://127.0.0.1:9"), ("unroutable", "http://192.0.2.1:3128")):
        for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
            monkeypatch.setenv(k, proxy)
        rem = remote("t3")
        t = time.time()
        assert rem.reachable() is False
        rec(f"reachable() through a dead proxy ({label})", time.time() - t)
        assert time.time() - t < 11.5, "the probe is bounded by probe_timeout_s (10 s)"
        t = time.time()
        with pytest.raises(Offline) as ei2:
            rem.stat("a.txt")
        rec(f"stat through a dead proxy raises Offline ({label})", time.time() - t, text=str(ei2.value)[:120])
        assert time.time() - t < 45, "watchdog: about watch_after_s + two probes at worst"


# ---- 3. an upload that is killed half way, then resumed ----------------------------------------------------------------------
def test_interrupted_upload_leaves_nothing_under_the_final_name_and_the_retry_completes():
    d = tmpdir()
    big = put(d, "big.bin", os.urandom(10 * MB))
    rem = remote("t4")
    UPLOADED[0] += os.path.getsize(big)                           # counted once for the killed attempt
    cmd = ["rclone", "copyto", big, f"{BASE}/t4-{RUN_ID}/big.bin", "--checksum", "--transfers", "1", "--drive-chunk-size", "8M",
           "--bwlimit", "2M"]
    t = time.time()
    p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(4)
    assert p.poll() is None, "the throttled upload must still be running when it is killed"
    p.kill()
    p.wait()
    rec("upload killed after 4 s (2 MB/s limit)", time.time() - t)
    left = rem.stat("big.bin")
    assert left is None or left.size != 10 * MB or left.md5 != md5_file(big), "a half upload must never look like the file"
    rec("what a killed upload leaves under the final name", 0, left=None if left is None else {"size": left.size, "md5": left.md5})
    t = time.time()
    rem.upload(big, "big.bin")                                    # the daemon's retry: a full upload again
    rec("retry upload 10 MiB", time.time() - t, bytes=10 * MB)
    got = rem.stat("big.bin")
    assert got.size == 10 * MB and got.md5 == md5_file(big)
    names = [e.path for e in rem.lsjson("", recursive=True)]
    assert names == ["big.bin"], f"no partial leftovers next to it: {names}"


# ---- 4. the whole daemon on the real Drive ------------------------------------------------------------------------------------
@pytest.fixture(scope="module")
def world():
    e = Env(name="realdrive", capacity_mb=64)
    e.fd = remote("svc")
    e.restart()
    e.start()
    e.add_collection("Games")
    return e


def test_service_sync_offload_restore_roundtrip_on_real_drive(world):
    e = world
    files = {"a.bin": 200_000, "b/c.bin": 50_000, "empty": b"", "small.txt": b"hi there", "link": ("link", "a.bin")}
    t = time.time()
    c = e.make("Games", "g1", files, idle=40, sync=False)
    e.svc.handle("scan", {})
    rec("register+scan", time.time() - t)
    before = e.snapshot_tree(c["path"])
    t = time.time()
    r = e.sync(c["id"])
    rec("sync of 4 files + manifest (real Drive)", time.time() - t, files=4)
    assert e.container("g1")["unsynced"] == 0 and all(s in ("SYNCED",) for s in e.files("g1").values()), e.files("g1")
    objs = {x.path: x for x in e.fd.lsjson(f"{e.area_id}/{e.svc.ctx.resolve('g1')['drive_path']}", recursive=True)}
    assert {"a.bin", "b/c.bin", "empty", "small.txt", ".hotswap-manifest.json", ".hotswap-id"} <= set(objs), set(objs)
    for rel in ("a.bin", "b/c.bin", "small.txt"):
        assert objs[rel].md5 == md5_file(os.path.join(c["path"], rel))
    t = time.time()
    assert e.offload("g1")["state"] == "done"
    rec("offload (verify against live Drive MD5, then delete)", time.time() - t)
    assert e.container("g1")["state"] == "OFFLOADED" and (os.stat(c["path"]).st_mode & 0o777) == 0
    t = time.time()
    assert e.restore("g1")["state"] == "done"
    rec("restore 4 files", time.time() - t)
    assert e.snapshot_tree(c["path"]) == before, "the round trip through the real Drive is byte-exact"
    assert e.fd is not None


def test_edit_after_sync_moves_the_old_version_into_history_on_real_drive(world):
    e = world
    c = e.svc.ctx.resolve("g1")
    p = os.path.join(c["path"], "small.txt")
    old = md5_file(p)
    open(p, "wb").write(b"edited content, longer than before")
    e.clock.advance(minutes=30)
    t = time.time()
    e.sync(c["id"])
    rec("resync after one edit (history move + upload + manifest)", time.time() - t)
    vs = e.svc.ctx.store.versions(path=f"{c['drive_path']}/small.txt")
    assert [v.md5 for v in vs] == [old], vs
    assert e.svc.ctx.store.stat(f"{c['drive_path']}/small.txt").md5 == md5_file(p)


def test_verified_delete_refuses_when_the_drive_copy_changed_out_of_band(world):
    e = world
    c = e.make("Games", "g2", {"x.bin": 30_000, "y.bin": 20_000}, idle=40, sync=True)
    drive_path = e.svc.ctx.resolve("g2")["drive_path"]
    d = tmpdir()
    other = put(d, "other.bin", os.urandom(30_000))
    e.fd.upload(other, f"{e.area_id}/{drive_path}/x.bin")             # somebody edited x.bin on Drive, bypassing the daemon
    t = time.time()
    res = e.offload("g2")
    rec("offload with one tampered Drive object", time.time() - t)
    st = e.files("g2")
    assert st["x.bin"] == "SYNCED" and st["y.bin"] == "EVICTED", st
    row = e.svc.ctx.resolve("g2")
    assert row["attention"] == "drive_changed"
    assert any(n["kind"] == "drive_changed" for n in e.svc.handle("notices", {})["notices"])
    # a partly offloaded container is locked (chmod 0), so look inside only after unlocking it for a moment
    mode = os.stat(c["path"]).st_mode & 0o7777
    os.chmod(c["path"], 0o700)
    try:
        assert os.path.exists(os.path.join(c["path"], "x.bin")), "the file whose Drive MD5 differs is never deleted"
        assert not os.path.exists(os.path.join(c["path"], "y.bin"))
        assert md5_file(os.path.join(c["path"], "x.bin")) != md5_file(other)
    finally:
        os.chmod(c["path"], mode)


def test_google_doc_in_a_container_folder_has_no_md5_and_does_not_break_the_cycle(world):
    e = world
    c = e.make("Games", "gd", {"k.txt": 1000}, idle=40, sync=True)
    drive_path = e.svc.ctx.resolve("gd")["drive_path"]
    d = tmpdir()
    csvp = put(d, "doc.csv", b"a,b\n1,2\n")
    r = rclone("copyto", csvp, f"{BASE}/svc-{RUN_ID}/{e.area_id}/{drive_path}/doc.csv", "--drive-import-formats", "csv",
               "--drive-export-formats", "csv")
    assert r.returncode == 0, r.stderr
    es = {x.path: x for x in e.fd.lsjson(f"{e.area_id}/{drive_path}", recursive=True)}
    gdocs = [x for x in es.values() if x.md5 is None and not x.is_dir]
    rec("google-native document as the adapter sees it", 0, entries={k: [v.size, v.md5] for k, v in es.items() if v.md5 is None})
    assert gdocs and all(x.size == 0 for x in gdocs), "size -1 becomes 0 and md5 None: never equal to a real MD5"
    assert e.offload("gd")["state"] == "done"
    assert e.restore("gd")["state"] == "done"
    assert open(os.path.join(c["path"], "k.txt"), "rb").read()


# ---- 5. Drive quirks -----------------------------------------------------------------------------------------------------------
def test_odd_names_round_trip_except_control_characters():
    rem = remote("names")
    d = tmpdir()
    ok_names = ["trail .txt", "trailing ", " leading.txt", "dots..", "UPPER.TXT", "upper.txt", "Upper.txt", "ünï-日本語.txt",
                "a:b.txt", "back\\slash.txt", "q?.txt", "-dash.txt", ".hidden"]
    for i, n in enumerate(ok_names):
        p = put(d, "src/" + n, f"content {i}".encode())
        rem.upload(p, n)
        e = rem.stat(n)
        assert e is not None and e.md5 == md5_file(p), f"{n!r} did not come back under the same name"
    listed = sorted(x.path for x in rem.lsjson("", recursive=False))
    assert {"UPPER.TXT", "upper.txt", "Upper.txt"} <= set(listed), "Drive keeps names that differ only by case apart"
    # the measured exception: a control character comes back as a picture character -> B24
    p = put(d, "src/new\nline.txt", b"x")
    rem.upload(p, "new\nline.txt")
    assert rem.stat("new\nline.txt") is None
    assert "new␊line.txt" in [x.path for x in rem.lsjson("", recursive=False)]
    from hotswap.scan import has_bad_name
    assert has_bad_name("new\nline.txt") and has_bad_name("tab\there") and not has_bad_name("trail ")


def test_duplicate_names_are_seen_and_stop_every_write(world):
    e = world
    c = e.make("Games", "dup", {"d.bin": 5000, "other.bin": 3000}, idle=40, sync=True)
    drive_path = e.svc.ctx.resolve("dup")["drive_path"]
    full = f"{e.area_id}/{drive_path}/d.bin"
    # make a real duplicate: three uploads of a NEW name at the same moment (Drive then holds two objects called dup2.bin)
    d = tmpdir()
    srcs = [put(d, f"c{i}.bin", f"content {i} ".encode() * (i + 1)) for i in range(3)]
    procs = [subprocess.Popen(["rclone", "copyto", s, f"{BASE}/svc-{RUN_ID}/{e.area_id}/{drive_path}/race.bin", "--no-traverse",
                               "--no-check-dest"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) for s in srcs]
    for p in procs:
        p.wait(timeout=180)
    listing = [x for x in e.fd.lsjson(f"{e.area_id}/{drive_path}", recursive=True) if x.path == "race.bin"]
    if len(listing) < 2:
        pytest.skip("the race did not produce a duplicate this time")
    rec("duplicates created by racing uploads", 0, objects=len(listing))
    with pytest.raises(DuplicateName):
        e.fd.stat(f"{e.area_id}/{drive_path}/race.bin")
    t = time.time()
    try:
        res = e.offload("dup")                                       # a refused job is returned as a result, not raised
        code = (res.get("result") or {}).get("code") or res.get("state")
        rec("offload of a container whose Drive folder holds a duplicate", time.time() - t, result=str(res)[:300])
        assert res.get("state") != "done", res
    except Exception as x:
        code = getattr(x, "code", "?")
        rec("offload of a container whose Drive folder holds a duplicate", time.time() - t, code=code)
        assert code == "duplicate_names", code
    assert os.path.exists(os.path.join(c["path"], "d.bin")) and os.path.exists(os.path.join(c["path"], "other.bin")), \
        "nothing was deleted locally"
    assert e.svc.ctx.resolve("dup")["attention"] == "duplicate_names"


# ---- 6. rate limits and timing ---------------------------------------------------------------------------------------------------
def test_error_text_classification_and_sequential_call_cost():
    # real Google rate-limit texts as rclone prints them (not provoked: that would mean hammering the owner's quota)
    assert isinstance(_classify("googleapi: Error 403: Rate Limit Exceeded, rateLimitExceeded", 1), RateLimited)
    assert isinstance(_classify("googleapi: Error 403: User Rate Limit Exceeded., userRateLimitExceeded", 1), RateLimited)
    assert isinstance(_classify("Get \"https://www.googleapis.com/drive/v3/files\": dial tcp: lookup x: no such host", 1), Offline)
    rem = remote("t6")
    rem.mkdir("")
    times = []
    for _ in range(12):
        t = time.time()
        rem.stat("absent.txt")
        times.append(time.time() - t)
    rec("12 sequential stat calls", sum(times), min=round(min(times), 2), max=round(max(times), 2),
        avg=round(sum(times) / len(times), 2))
    assert max(times) < 60


# ---- 7. batches: 200 small files, interrupted and resumed (phase 6b) ------------------------------------------------------------
def small_files(n=200):
    return {f"d{i % 4}/f{i:03d}.bin": os.urandom(2000 + i * 31) for i in range(n)}


def listing(e, ref):
    prefix = f"{e.area_id}/{e.svc.ctx.resolve(ref)['drive_path']}"
    return {x.path: x for x in e.fd.lsjson(prefix, recursive=True) if not x.is_dir}


def test_batch_of_200_files_timed_end_to_end(world):
    e = world
    files = small_files()
    rec("batch settings", 0, transfers=e.fd.transfers, checkers=e.fd.checkers, tpslimit=e.fd.tpslimit, bwlimit=e.fd.bwlimit)
    c = e.make("Games", "b200", files, idle=40, sync=False)
    before = e.snapshot_tree(c["path"])
    t = time.time()
    e.sync(c["id"])
    rec("BATCH sync 200 files (upload + verify + manifest)", time.time() - t, files=200)
    assert set(e.files("b200").values()) == {"SYNCED"}, e.files("b200")
    drive = listing(e, "b200")
    for rel, data in files.items():
        assert drive[rel].md5 == hashlib.md5(data).hexdigest(), rel
    t = time.time()
    assert e.offload("b200")["state"] == "done"
    rec("BATCH offload 200 files (verify all, then delete)", time.time() - t)
    t = time.time()
    assert e.restore("b200")["state"] == "done"
    rec("BATCH restore 200 files (download + verify)", time.time() - t)
    assert e.snapshot_tree(c["path"]) == before


def test_batch_interrupted_mid_upload_and_mid_download_resumes(world):
    e = world
    files = small_files()
    c = e.make("Games", "b200x", files, idle=40, sync=False)
    before = e.snapshot_tree(c["path"])
    e.fd.kill_after = 30
    assert "offline" in str(e.sync(c["id"]))
    there = {r: x for r, x in listing(e, "b200x").items() if r in files}
    rec("files complete on Drive after the upload was killed", 0, complete=len(there), of=len(files))
    assert 0 < len(there) < len(files), len(there)
    for rel, x in there.items():
        assert x.md5 == hashlib.md5(files[rel]).hexdigest(), f"a partial object under a final name: {rel}"
    sent = UPLOADED[0]
    t = time.time()
    e.sync(c["id"])
    rec("resume sync after the kill", time.time() - t, already=len(there))
    assert set(e.files("b200x").values()) == {"SYNCED"}
    missing = sum(len(d) for r, d in files.items() if r not in there)
    assert UPLOADED[0] - sent < missing + 100_000, "only what was missing (plus the manifest) is uploaded again"
    assert e.offload("b200x")["state"] == "done"
    e.fd.kill_after = 25
    r = e.restore("b200x")
    assert r["state"] == "waiting_network", r
    st = e.files("b200x")
    placed = sum(1 for k, v in st.items() if k in files and v == "SYNCED")
    rec("files restored before the download was killed", 0, placed=placed, of=len(files))
    assert placed < len(files)
    assert os.stat(c["path"]).st_mode & 0o777 == 0, "a half restored container stays locked"
    e.clock.advance(seconds=31)
    t = time.time()
    e.svc.run_jobs()
    rec("resume restore after the kill", time.time() - t, remaining=len(files) - placed)
    assert e.snapshot_tree(c["path"]) == before


def test_old_per_file_path_on_ten_files_for_comparison():
    from hotswap.config import build
    from hotswap.db import Database
    cfg = build({"mode": {"mode": "live"}}, live_allowed=True)
    store = DriveStore(remote("old"), Database(":memory:"), cfg, FakeClock(1_800_000_000.0), "area1")
    d = tmpdir()
    srcs = [put(d, f"o{i}.bin", os.urandom(5000)) for i in range(10)]
    t = time.time()
    for i, p in enumerate(srcs):
        store.put_file(p, f"G/o{i}.bin", md5=md5_file(p), size=5000)
    rec("OLD per-file put_file x10", time.time() - t, files=10)
    t = time.time()
    for i in range(10):
        store.download(f"G/o{i}.bin", os.path.join(d, f"back{i}"))
    rec("OLD per-file download x10", time.time() - t, files=10)


def test_integrity_fidelity_subset_round_trips_on_real_drive(world):
    """Integrity campaign, Stage 2: the nasty tree (no big file; a 1 MiB sparse image; well under 5 MB) through the
    real Drive. Every recorded property comes back: mode, size, SHA-256, mtimes of files, folders, symlinks and the
    container folder, symlink targets, user xattrs, holes."""
    import random as _random
    from tests.harness import fidelity as F
    e = world
    root = os.path.join(e.area, "Games", "fid")
    F.nasty_tree(root, _random.Random(7), sparse_mb=1)
    cid = e.svc.handle("register", {"path": root})["container"]["id"]
    back = e.clock.now() - 40 * 86400
    e.svc.db.update("containers", "id", cid, registered_at=back, last_change_seen=back - 3600)
    before = F.manifest(root)
    assert sum(v["size"] or 0 for v in before.values() if v["type"] == "file") < 5 * MB
    t = time.time()
    e.sync(cid)
    assert set(e.files(cid).values()) == {"SYNCED"}, e.files(cid)
    assert e.offload(cid)["state"] == "done"
    assert e.restore(cid)["state"] == "done"
    rec("fidelity subset sync+offload+restore", time.time() - t)
    diffs = F.compare(before, F.manifest(root))
    assert diffs == [], diffs[:10]


def test_zz_the_budget_was_respected():
    rec("total bytes uploaded by this run", 0, bytes=UPLOADED[0])
    assert UPLOADED[0] < LIMIT
