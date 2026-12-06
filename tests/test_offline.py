"""Phase 6b stage 2: a bounded "is Drive there?" probe, rclone time limits, and jobs that wait instead of failing.

B29 (the probe's own flags were overridden by the common ones), B30 (no network with an expired token looked like a
broken login), D31, D32.
"""
import json
import os
import tempfile
import threading
import time

import pytest

from hotswap.errors import AuthBroken, Offline, RemoteError
from hotswap.rclone import RcloneRemote, _classify
from tests.conftest import sandbox_root
from tests.harness.env import MB, Env

# ---- a fake dead remote: a stub `rclone` that hangs, or records how it was called -----------------------------------------------
STUB = '''#!/usr/bin/env python3
import json, sys, time
open(__file__ + ".argv", "a").write(json.dumps(sys.argv[1:]) + "\\n")
time.sleep(%s)
'''


def stub(sleep=0, **kw):
    d = tempfile.mkdtemp(prefix="off-", dir=sandbox_root())
    exe = os.path.join(d, "rclone")
    with open(exe, "w") as fh:
        fh.write(STUB % sleep)
    os.chmod(exe, 0o755)
    return RcloneRemote("fake:Base", binary=exe, **kw), exe


def argv(exe):
    return [json.loads(x) for x in open(exe + ".argv")]


def flag(a, name):
    assert a.count(name) == 1, (name, a)
    return a[a.index(name) + 1]


def test_probe_gives_up_after_its_total_time_even_if_rclone_hangs():
    rem, _ = stub(sleep=30, probe_timeout_s=1.5)
    t = time.time()
    assert rem.reachable() is False
    assert time.time() - t < 3


def test_probe_flags_are_not_overridden_by_the_common_ones():
    rem, exe = stub(probe_timeout_s=10)
    assert rem.reachable()
    a = argv(exe)[-1]
    assert flag(a, "--retries") == "1" and flag(a, "--low-level-retries") == "1"
    assert flag(a, "--timeout") == "10s" and flag(a, "--contimeout") == "8s"


def test_every_call_carries_time_limits():
    rem, exe = stub()
    rem.mkdir("x")
    a = argv(exe)[-1]
    assert (flag(a, "--contimeout"), flag(a, "--timeout"), flag(a, "--retries"), flag(a, "--low-level-retries")) == \
        ("5s", "60s", "2", "3")


@pytest.mark.parametrize("stderr,cls", [
    ('couldn\'t fetch token: Post "https://oauth2.googleapis.com/token": proxyconnect tcp: dial tcp 1.2.3.4:1: i/o timeout', Offline),
    ("couldn't fetch token: oauth2: cannot fetch token: 400 Bad Request: invalid_grant", AuthBroken),
    ("couldn't fetch token - maybe it has expired?", AuthBroken),
    ('Get "https://x": net/http: timeout awaiting response headers', Offline),
    ('read tcp: read: connection reset by peer', Offline),
])
def test_no_network_is_offline_even_when_a_token_refresh_was_needed(stderr, cls):
    assert type(_classify(stderr, 1)) is cls


# ---- the real rclone binary through a dead proxy (made-up remote and token: nothing leaves this machine) -----------------------------
@pytest.mark.parametrize("proxy,limit", [("http://127.0.0.1:9", 17), ("http://192.0.2.1:3128", 17)])  # refused / unroutable
def test_real_rclone_through_a_dead_proxy_reports_offline_quickly(monkeypatch, proxy, limit):
    d = tempfile.mkdtemp(prefix="dead-", dir=sandbox_root())
    conf = os.path.join(d, "rclone.conf")
    with open(conf, "w") as fh:
        fh.write('[deadgd]\ntype = drive\ntoken = {"access_token":"x","token_type":"Bearer","refresh_token":"y",'
                 '"expiry":"2020-01-01T00:00:00Z"}\n')
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.setenv(var, proxy)
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    rem = RcloneRemote("deadgd:HotSwap", config=conf, probe_timeout_s=5, contimeout_s=3, watch_after_s=4)
    t = time.time()
    assert rem.reachable() is False
    assert time.time() - t < 6.5
    t = time.time()
    with pytest.raises(Offline):
        rem.stat("area/file")
    assert time.time() - t < limit


def test_a_hung_call_is_ended_once_the_probe_fails_and_a_slow_healthy_one_is_not():
    rem, _ = stub(sleep=30, watch_after_s=0.5, probe_timeout_s=0.5)          # the probe hangs too: the remote is dead
    t = time.time()
    with pytest.raises(Offline):
        rem.mkdir("x")
    assert time.time() - t < 4
    rem, _ = stub(sleep=2, watch_after_s=0.5)
    rem.reachable = lambda: True                                             # the remote answers: leave the call alone
    rem.mkdir("x")


# ---- jobs wait; nothing is failed or undone ------------------------------------------------------------------------------------------
@pytest.fixture
def e():
    env = Env(name="off")
    env.start()
    env.add_collection("Games")
    return env


def queued_offload(e, name="g"):
    c = e.make("Games", name, {"a.bin": 20_000, "b.bin": 30_000})
    r = e.svc.handle("offload", {"container": name, "force": True})
    assert r["state"] == "queued"
    return c, e.svc._job(r["job"])


def later(e):
    e.clock.advance(seconds=31)
    return e.svc.run_jobs()


def test_offload_job_waits_while_offline_and_runs_when_the_network_returns(e):
    c, job = queued_offload(e)
    e.fd.offline = True
    e.svc.run_jobs()
    assert job.state == "waiting_network", job
    assert set(e.files("g").values()) == {"SYNCED"} and e.container("g")["state"] == "LOCAL"
    assert os.path.exists(os.path.join(c["path"], "a.bin"))
    later(e)
    assert job.state == "waiting_network", "still offline: it keeps waiting"
    e.fd.offline = False
    later(e)
    assert job.state == "done" and e.container("g")["state"] == "OFFLOADED", job


def test_connection_lost_during_the_verification_deletes_nothing_and_waits(e):
    c, job = queued_offload(e)
    e.fd.fail_next("lsjson", Offline("dropped"), match="*g--*")
    e.svc.run_jobs()
    assert job.state == "waiting_network", job
    assert os.path.exists(os.path.join(c["path"], "a.bin")) and os.stat(c["path"]).st_mode & 0o777 != 0
    assert set(e.files("g").values()) == {"SYNCED"}
    later(e)
    assert job.state == "done"


def test_a_waiting_offload_is_dropped_if_the_container_was_used_meanwhile(e):
    c, job = queued_offload(e)
    e.fd.offline = True
    e.svc.run_jobs()
    e.clock.advance(minutes=30)
    with open(os.path.join(c["path"], "save.dat"), "wb") as fh:
        fh.write(b"played some more")
    e.fd.offline = False
    later(e)
    assert job.state == "cancelled" and job.result["reason"].startswith("used since"), job
    assert os.path.exists(os.path.join(c["path"], "a.bin"))
    assert any(n["kind"] == "offload_dropped" for n in e.svc.handle("notices", {})["notices"])


def test_sync_job_waits_and_ticks_do_not_pile_up_more(e):
    c = e.make("Games", "g", {"a.bin": 5000}, sync=False)
    job = e.svc._submit("sync", c["id"], "auto", {"force": True})
    e.fd.offline = True
    e.svc.run_jobs()
    assert job.state == "waiting_network"
    with pytest.raises(Exception) as x:
        e.svc._submit("sync", c["id"], "auto")
    assert x.value.code == "already_queued"
    e.fd.offline = False
    later(e)
    assert job.state == "done" and set(e.files("g").values()) == {"SYNCED"}


def test_sync_that_loses_the_network_half_way_waits_and_finishes(e):
    c = e.make("Games", "g", {f"f{i}": 3000 for i in range(8)}, sync=False)
    job = e.svc._submit("sync", c["id"], "auto", {"force": True})
    e.fd.fail_next("upload", Offline("dropped"), match="*f4")
    e.svc.run_jobs()
    assert job.state == "waiting_network", job
    later(e)
    assert job.state == "done" and set(e.files("g").values()) == {"SYNCED"}, (job, e.files("g"))


def test_waiting_cleaner_frees_only_what_is_needed_when_it_runs(e):
    for n in ("g1", "g2"):
        e.make("Games", n, {"data.bin": 8 * MB})
    r = e.svc.handle("make-room", {"bytes": e.svc.ctx.free_bytes() + 4 * MB})
    job = e.svc._job(r["job"])
    e.fd.offline = True
    e.svc.run_jobs()
    assert job.state == "waiting_network", job
    assert e.container("g1")["state"] == "LOCAL" and e.container("g2")["state"] == "LOCAL"
    e.space.extra = -5 * MB                              # room appeared by other means while it waited
    e.fd.offline = False
    later(e)
    assert job.state == "done" and job.result.get("not_needed"), job.result
    assert e.container("g1")["state"] == "LOCAL" and e.container("g2")["state"] == "LOCAL"


def test_a_waiting_job_can_be_cancelled(e):
    _c, job = queued_offload(e)
    e.fd.offline = True
    e.svc.run_jobs()
    e.svc.handle("cancel", {"job": job.id})
    e.fd.offline = False
    later(e)
    assert job.state == "cancelled" and e.container("g")["state"] == "LOCAL"


def test_a_network_looking_failure_with_drive_up_is_a_real_failure(e):
    _c, job = queued_offload(e)
    e.svc._job_offload = lambda j: (_ for _ in ()).throw(RemoteError("something odd"))
    e.svc.run_jobs()
    assert job.state == "failed"


def test_the_probe_for_waiting_jobs_does_not_block_other_commands(e):
    _c, job = queued_offload(e)
    e.fd.offline = True
    e.svc.run_jobs()
    e.clock.advance(seconds=31)
    started = threading.Event()

    def slow_probe():
        started.set()
        time.sleep(2)
        return False
    e.fd.reachable = slow_probe
    t = threading.Thread(target=e.svc.run_jobs)
    t.start()
    assert started.wait(5)
    t0 = time.time()
    e.svc.handle("jobs", {})
    with e.svc._jl:
        pass
    took = time.time() - t0
    t.join()
    assert took < 1, f"the job lock was held during the probe ({took:.1f}s)"
