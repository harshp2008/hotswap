"""Phase 6b stage 1: batch transfers (D29), the verify-everything-before-deleting pass of the offload (D30), B28.

Two layers: the real `rclone` binary with a plain folder as the remote (the real command lines, no network), and the
whole service on the fake Drive, whose batch calls behave like `rclone copy --immutable`.
"""
import os
import tempfile

import pytest

from hotswap.errors import AuthBroken, DuplicateName, Offline, RateLimited, RemoteError
from hotswap.rclone import RcloneRemote, _classify
from hotswap.util import md5_file
from tests.conftest import sandbox_root
from tests.harness.env import Env

# names that `--files-from` would mangle or an error classifier could misread
ODD = ["plain.bin", " leading.txt", "trailing ", "#hash.txt", ";semi.txt", "back\\slash.txt", "a:b.txt", "ünï-日本語.txt",
       "-dash.txt", ".hidden", "sub dir/deeper/x429 duplicate rate limit.bin", "UPPER.TXT", "upper.txt"]


# ---- the real rclone command lines -----------------------------------------------------------------------------------------
def tree(names):
    d = tempfile.mkdtemp(prefix="batch-", dir=sandbox_root())
    src = os.path.join(d, "src")
    for i, n in enumerate(names):
        p = os.path.join(src, n)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as fh:
            fh.write(f"content {i} of {n}".encode())
    return d, src


def test_batch_upload_and_download_keep_every_odd_name():
    d, src = tree(ODD)
    rem = RcloneRemote(os.path.join(d, "remote"))
    rem.upload_many(src, "c", ODD)
    got = {e.path: e for e in rem.lsjson("c", recursive=True) if not e.is_dir}
    assert set(got) == set(ODD)
    for n in ODD:
        assert got[n].md5 == md5_file(os.path.join(src, n)), n
    back = os.path.join(d, "back")
    rem.download_many("c", back, ODD)
    for n in ODD:
        assert md5_file(os.path.join(back, n)) == md5_file(os.path.join(src, n)), n


def test_only_the_listed_files_travel():
    d, src = tree(["a", "b", "c"])
    rem = RcloneRemote(os.path.join(d, "remote"))
    rem.upload_many(src, "c", ["a", "c"])
    assert sorted(e.path for e in rem.lsjson("c", recursive=True)) == ["a", "c"]


def test_batch_upload_never_overwrites_an_existing_object():
    d, src = tree(["a", "b"])
    rem = RcloneRemote(os.path.join(d, "remote"))
    rem.write_bytes("c/a", b"someone else's bytes, a different length")
    with pytest.raises(RemoteError):
        rem.upload_many(src, "c", ["a", "b"])
    assert rem.read_bytes("c/a") == b"someone else's bytes, a different length"
    assert rem.read_bytes("c/b") == open(os.path.join(src, "b"), "rb").read(), "the other files still go"
    rem.upload_many(src, "c", ["b"])                            # identical already there: not an error


def test_a_line_break_in_a_name_cannot_smuggle_a_second_entry_into_the_list():
    d, src = tree(["a"])
    rem = RcloneRemote(os.path.join(d, "remote"))
    with pytest.raises(RemoteError):
        rem.upload_many(src, "c", ["a\nb"])
    assert rem.lsjson("c", recursive=True) == []


# ---- B28: file names must not decide the error class ---------------------------------------------------------------------------
@pytest.mark.parametrize("stderr,cls", [
    ("2026/12/07 ERROR : x429 duplicate rate limit.bin: Failed to copy: permission denied", RemoteError),
    ('ERROR : invalid_grant.txt: Failed to copy: open "x": permission denied', RemoteError),
    ('Get "https://www.googleapis.com/drive/v3/files?q=name%3D%27429+duplicate%27": dial tcp: i/o timeout', Offline),
    ("ERROR : a.bin: Failed to copy: googleapi: Error 403: User Rate Limit Exceeded., userRateLimitExceeded", RateLimited),
    ("googleapi: got HTTP response code 429 with body: slow down", RateLimited),
    ("ERROR : a.bin: Failed to copy: couldn't fetch token: invalid_grant", AuthBroken),
    ("NOTICE: a.bin: Duplicate object found in destination - ignoring", DuplicateName),
])
def test_error_class_ignores_file_names(stderr, cls):
    assert type(_classify(stderr, 1)) is cls


# ---- the service: one call per transaction, per-file results ----------------------------------------------------------------------
@pytest.fixture
def e():
    env = Env(name="bat")
    env.start()
    env.add_collection("Games")
    return env


def many(n=30, size=4000):
    return {f"d{i % 3}/f{i:03d}.bin": size + i for i in range(n)}


def calls(e, *ops):
    return {o: e.fd.calls.get(o, 0) for o in ops}


def delta(e, before):
    return {o: e.fd.calls.get(o, 0) - n for o, n in before.items()}


def test_sync_makes_one_transfer_call_and_two_listings(e):
    c = e.make("Games", "g", many(), sync=False)
    before = calls(e, "upload_many", "lsjson")
    e.sync(c["id"])
    assert delta(e, before) == {"upload_many": 1, "lsjson": 2}
    assert set(e.files("g").values()) == {"SYNCED"}
    for r in e.svc.ctx.file_rows(c["id"]):
        assert r["drive_md5"] == r["local_md5"] == md5_file(os.path.join(c["path"], r["rel"])), r["rel"]
    assert e.fd.violations == []


def test_batch_size_limit_splits_the_calls():
    e = Env(name="batl", cfg={"sync": {"batch_files": 10}})
    e.start()
    e.add_collection("Games")
    c = e.make("Games", "g", many(), sync=False)
    before = calls(e, "upload_many")
    e.sync(c["id"])
    assert delta(e, before) == {"upload_many": 4}                  # 31 files with the marker
    assert set(e.files("g").values()) == {"SYNCED"}
    e.offload("g")
    before = calls(e, "download_many", "download")
    e.restore("g")
    assert delta(e, before)["download_many"] == 3                  # the marker was never offloaded
    assert set(e.files("g").values()) == {"SYNCED"}


def test_one_failed_file_in_a_batch_is_the_only_one_left_dirty(e):
    c = e.make("Games", "g", many(9), sync=False)
    e.fd.fail_next("upload", RemoteError("403 forbidden"), match="*f004.bin")
    r = e.sync(c["id"])
    st = e.files("g")
    assert st.pop("d1/f004.bin") == "NEW" and set(st.values()) == {"SYNCED"}, st
    row = e.svc.ctx.db.one("SELECT error FROM files WHERE container_id=? AND rel='d1/f004.bin'", (c["id"],))
    assert "does not match" in row["error"]
    assert e.container("g")["last_error"], "backoff is armed"
    e.sync(c["id"])
    assert set(e.files("g").values()) == {"SYNCED"}, r


def test_a_corrupted_upload_in_a_batch_is_caught_by_the_listing(e):
    c = e.make("Games", "g", many(5), sync=False)
    e.fd.corrupt_next_upload = 1
    e.sync(c["id"])
    assert sorted(e.files("g").values()).count("NEW") == 1


def test_a_file_that_changes_during_the_batch_stays_unsynced(e):
    c = e.make("Games", "g", many(5), sync=False)
    victim = os.path.join(c["path"], "d0/f003.bin")
    e.fd.on_upload = lambda local, path: open(victim, "ab").write(b"more")
    e.sync(c["id"])
    assert e.files("g")["d0/f003.bin"] in ("NEW", "DIRTY")
    assert sum(s == "SYNCED" for s in e.files("g").values()) == 5


def test_network_drop_mid_batch_then_resume_does_not_upload_twice(e):
    c = e.make("Games", "g", many(12), sync=False)
    e.fd.fail_next("upload", Offline("connection dropped"), match="*f006.bin")
    r = e.sync(c["id"])
    assert "offline" in str(r)
    assert "SYNCED" not in e.files("g").values(), "nothing is recorded without a verification listing"
    files = {f"{e.area_id}/{e.svc.ctx.resolve('g')['drive_path']}/{rel}" for rel in e.files("g")}
    already = files & set(e.fd.all_objects())
    assert 0 < len(already) < len(files)
    n = e.fd.calls["upload"]
    e.sync(c["id"])
    assert set(e.files("g").values()) == {"SYNCED"}
    assert e.fd.calls["upload"] - n == len(files - already), "what arrived before the drop is recognised, not re-sent"
    assert e.fd.violations == []


def test_changed_files_go_to_history_before_the_batch(e):
    c = e.make("Games", "g", many(6))
    for rel in ("d0/f000.bin", "d1/f001.bin"):
        with open(os.path.join(c["path"], rel), "ab") as fh:
            fh.write(b"edit")
    e.svc.handle("scan", {})
    before = calls(e, "upload_many", "moveto")
    e.sync(c["id"])
    d = delta(e, before)
    assert d["upload_many"] == 1 and d["moveto"] >= 2
    assert e.fd.violations == [], "no object was overwritten without a history move"
    assert len([k for k in e.fd.all_objects(f"{e.area_id}/.history") if k.endswith(("f000.bin", "f001.bin"))]) == 2
    assert e.svc.db.scalar("SELECT COUNT(*) FROM remote_ops WHERE status<>'DONE'", (), 0) == 0


def test_dry_run_batch_adds_new_files_and_only_plans_overwrites():
    e = Env(name="batd", live=False)
    e.start()
    e.add_collection("Games")
    c = e.make("Games", "g", many(4))
    with open(os.path.join(c["path"], "d0/f000.bin"), "ab") as fh:
        fh.write(b"edit")
    with open(os.path.join(c["path"], "new.bin"), "wb") as fh:
        fh.write(b"brand new")
    e.svc.handle("scan", {})
    before = calls(e, "moveto", "trash")
    r = e.sync(c["id"])
    assert delta(e, before) == {"moveto": 0, "trash": 0}
    assert e.files("g")["new.bin"] == "SYNCED" and e.files("g")["d0/f000.bin"] == "DIRTY", r
    assert e.fd.violations == []


def test_duplicate_name_on_a_target_stops_the_batch_before_any_write(e):
    c = e.make("Games", "g", many(4))
    with open(os.path.join(c["path"], "d0/f000.bin"), "ab") as fh:
        fh.write(b"edit")
    e.svc.handle("scan", {})
    e.fd.duplicates.add(f"{e.area_id}/{e.svc.ctx.resolve('g')['drive_path']}/d0/f000.bin")
    before = calls(e, "upload_many", "moveto")
    e.sync(c["id"])
    assert delta(e, before) == {"upload_many": 0, "moveto": 0}
    assert e.container("g")["attention"] == "duplicate_names"


# ---- restore ------------------------------------------------------------------------------------------------------------------
def offloaded(e, files):
    c = e.make("Games", "g", files)
    before = e.snapshot_tree(c["path"])
    assert e.offload("g")["state"] == "done"
    return c, before


def test_restore_makes_one_download_call(e):
    c, before = offloaded(e, many())
    n = calls(e, "download_many", "download")
    e.restore("g")
    assert delta(e, n) == {"download_many": 1, "download": 30}     # the fake's batch is a loop; one batch call
    assert e.snapshot_tree(c["path"]) == before


def test_network_drop_mid_restore_keeps_what_arrived_and_resumes(e):
    c, before = offloaded(e, many(12))
    e.fd.fail_next("download", Offline("connection dropped"), match="*f007.bin")
    e.restore("g")
    st = e.files("g")
    arrived = [r for r, s in st.items() if s == "SYNCED" and r.endswith(".bin")]
    assert 0 < len(arrived) < 12 and "EVICTED" in st.values(), st
    assert os.stat(c["path"]).st_mode & 0o777 == 0, "still locked"
    n = e.fd.calls["download"]
    e.clock.advance(seconds=31)                                   # the parked job wakes up and resumes by itself
    e.svc.run_jobs()
    assert e.snapshot_tree(c["path"]) == before
    assert e.fd.calls["download"] - n == 12 - len(arrived), "finished files are not downloaded again"


def test_a_bad_file_in_the_batch_is_fetched_again_on_its_own(e):
    c, before = offloaded(e, many(6))
    key = f"{e.area_id}/{e.svc.ctx.resolve('g')['drive_path']}/d0/f003.bin"
    real = e.fd.download
    hit = []

    def flaky(path, local):
        real(path, local)
        if path == key and not hit:
            hit.append(1)
            with open(local, "r+b") as fh:
                fh.write(b"\x00\xff\x00")
    e.fd.download = flaky
    e.restore("g")
    assert hit and e.snapshot_tree(c["path"]) == before


def test_a_hostile_manifest_path_never_reaches_the_staging_folder(e):
    c, _ = offloaded(e, many(2))
    row = e.svc.ctx.resolve("g")
    stage = tempfile.mkdtemp(dir=sandbox_root())
    seen = []
    e.svc.ctx.store.download_batch = lambda prefix, into, rels, nbytes=0: seen.extend(rels)
    bad = [{"path": p, "size": 1} for p in ("../escape", "/etc/passwd", "a/../../b", "x\ny", "fine/ok.bin")]
    e.svc.restore_engine._fetch_chunk(row, bad, stage)
    assert seen == ["fine/ok.bin"]


# ---- D30: every file of the transaction is verified before the first delete ---------------------------------------------------------
def spy(e, monkeypatch):
    engine = e.svc.offload_engine
    engine.batch_files = 1                          # delete one file per batch: the old order would interleave
    log = []
    real = engine._one

    def one(c, f, live, *, delete=True):
        out = real(c, f, live, delete=delete)
        log.append((delete, f["rel"], out[0]))
        return out
    monkeypatch.setattr(engine, "_one", one)
    return log


def test_all_files_are_verified_before_anything_is_deleted(e, monkeypatch):
    e.make("Games", "g", many(8))
    log = spy(e, monkeypatch)
    assert e.offload("g")["state"] == "done"
    flags = [d for d, _r, _o in log]
    assert flags == [False] * 8 + [True] * 8, log


def test_the_last_file_failing_is_known_before_the_first_is_deleted(e, monkeypatch):
    c = e.make("Games", "g", many(6))
    rows = sorted(r["rel"] for r in e.svc.ctx.file_rows(c["id"]) if r["rel"] != ".hotswap-id")
    last = rows[-1]
    e.fd.put_raw(f"{e.area_id}/{e.svc.ctx.resolve('g')['drive_path']}/{last}", b"changed on Drive")
    log = spy(e, monkeypatch)
    e.offload("g")
    first_delete = next(i for i, (d, _r, _o) in enumerate(log) if d)
    assert any(r == last and o != "done" for d, r, o in log[:first_delete]), "the failure was found before any delete"
    assert all(r != last for d, r, _o in log if d), "and the failed file is not in the delete pass at all"
    assert e.files("g")[last] == "SYNCED"
