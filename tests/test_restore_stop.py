"""A revoke (or a reload into dry-run) stops a running restore within seconds, also in the middle of a transfer.

Real rclone binary with a local folder as the remote, slowed with --bwlimit; the revoke comes from another thread.
"""
import os
import threading
import time

import pytest

from hotswap import restore as restore_module
from hotswap.rclone import RcloneRemote
from tests.harness.env import Env
from tests.test_decisions_minor import assert_all_back, assert_consistent_partial, offloaded

SIZE = 600_000                                      # at 100 KiB/s one file takes about 6 s


def slow_world(files, batch_files, name, size=SIZE):
    e = Env(name=name, cfg={"sync": {"batch_files": batch_files}})
    e.fd = RcloneRemote(os.path.join(e.root, "rclone-remote"), tpslimit=100)
    e.restart()
    e.start()
    e.add_collection("Games")
    c = e.make("Games", "g1", dict.fromkeys(files, size))
    from hotswap.lock import window
    with window(c["path"]):
        want = {r: open(os.path.join(c["path"], r), "rb").read() for r in files}
    e.offload(c["id"])
    assert e.container(c["id"])["state"] == "OFFLOADED"
    e.fd.bwlimit = "100k"
    return e, c, want


def revoke_during(monkeypatch, e, method, call_number, after=1.5):
    """Revoke `after` seconds into the nth call of the remote's `method`, from another thread."""
    real = getattr(e.fd, method)
    seen = {"calls": 0}

    def wrapper(*a, **kw):
        seen["calls"] += 1
        if seen["calls"] == call_number:
            def revoke():
                seen["revoked_at"] = time.monotonic()
                e.svc.handle("go-live", {"revoke": True})
            seen["timer"] = threading.Timer(after, revoke)
            seen["timer"].start()
        return real(*a, **kw)
    monkeypatch.setattr(e.fd, method, wrapper)
    return seen


def finish(monkeypatch, e, c, want):
    monkeypatch.undo()
    e.fd.bwlimit = ""
    e.restart()
    e.start()
    assert_all_back(e, c, want)


def test_revoke_in_the_middle_of_a_batch_stops_within_seconds(monkeypatch):
    e, c, want = slow_world([f"f{i}.bin" for i in range(6)], batch_files=2, name="stopm")
    # f0+f1 arrive (about 12 s); the revoke comes while the second batch is on its way
    seen = revoke_during(monkeypatch, e, "download_many", 2)
    r = e.restore(c["id"])
    took = time.monotonic() - seen["revoked_at"]
    assert took < 4, f"stopped {took:.1f} s after the revoke"
    assert r["state"] == "cancelled" and r["result"]["files"] == 2 and seen["calls"] == 2
    assert_consistent_partial(e, c, want, 2)
    finish(monkeypatch, e, c, want)


def test_revoke_in_the_middle_of_one_large_file_stops_within_seconds(monkeypatch):
    e, c, want = slow_world(["big.bin"], batch_files=1000, name="stopb", size=2_000_000)
    seen = revoke_during(monkeypatch, e, "download_many", 1)
    r = e.restore(c["id"])
    took = time.monotonic() - seen["revoked_at"]
    assert took < 4, f"stopped {took:.1f} s after the revoke"
    assert r["state"] == "cancelled" and r["result"]["files"] == 0
    d = e.container(c["id"])
    assert d["state"] == "OFFLOADED" and d["locked"], "nothing arrived, so nothing is counted as present"
    assert e.files(c["id"])["big.bin"] == "EVICTED"
    from hotswap.lock import window
    with window(c["path"]):
        assert not os.path.lexists(os.path.join(c["path"], "big.bin"))
    assert not e.svc.ctx.journal.unfinished() and e.svc.ctx.journal.reserved_bytes() == 0
    assert not os.path.isdir(e.svc.ctx.stage_dir) or os.listdir(e.svc.ctx.stage_dir) == []
    finish(monkeypatch, e, c, want)


def test_revoke_between_two_files_of_a_batch_stops_before_the_next(monkeypatch):
    e = Env(name="stopf")
    e.start()
    e.add_collection("Games")
    c, want = offloaded(e)
    real = restore_module.place

    def place(*a, **kw):
        out = real(*a, **kw)
        e.svc.handle("go-live", {"revoke": True})
        return out
    monkeypatch.setattr(restore_module, "place", place)
    r = e.restore(c["id"])
    assert r["state"] == "cancelled" and r["result"]["files"] == 1
    assert_consistent_partial(e, c, want, 1)
    monkeypatch.undo()
    e.restart()
    e.start()
    assert_all_back(e, c, want)
