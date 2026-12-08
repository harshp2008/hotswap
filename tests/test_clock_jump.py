"""Q4 (D51 to D53): a forward clock jump. The wall clock moving further than CLOCK_BOOTTIME (which counts suspend time)
is a clock fault, not elapsed time: the cleaner and every automatic offload pause at that tick, the jump is logged and
a notice is raised. Injected clocks only."""
import os

import pytest

from hotswap.config import build
from hotswap.errors import ConfigError, Refused
from hotswap.util import Clock, FakeClock
from tests.harness.env import Env

HOUR = 3600
FILES = {"a.bin": 30_000, "data/c.pak": 20_000}


def new_env(name="cj", **kw):
    e = Env(name=name, **kw)
    e.start()
    e.add_collection("Games")
    return e


def used_recently(name="cj", **kw):
    """One container used 2 days ago, and a ticked clock reference."""
    e = new_env(name, **kw)
    c = e.make("Games", "g1", FILES, idle=2)
    e.svc.tick()
    e.svc.run_jobs()
    return e, c


def low_space(e):
    e.space.extra = e.capacity


def tick(e):
    e.clock.advance(seconds=61)                   # the cleaner check is due once a minute
    rep = e.svc.tick()
    e.svc.run_jobs()
    return rep


def notices(e, kind):
    return [n for n in e.svc.handle("notices", {})["notices"] if n["kind"] == kind]


def local(e, c):
    return e.container(c["id"])["state"] == "LOCAL" and all(os.path.exists(os.path.join(c["path"], r)) for r in FILES)


def test_forty_days_forward_between_two_ticks_pauses_the_cleaner():
    e, c = used_recently()
    low_space(e)
    old = e.clock.now()
    e.clock.step(days=40)
    e.clock.advance(61)                          # D68: the cleaner's interval is running time, not the date
    rep = e.svc.tick()
    e.svc.run_jobs()
    assert rep["cleaner"] == {"skipped": "clock_hold"} and e.svc.clock_hold and local(e, c)
    st = e.svc.handle("status", {})
    assert st["clock_hold"] and any("forward" in w["message"] for w in st["warnings"] if w["kind"] == "clock_hold")
    n = notices(e, "clock_forward")
    assert n and n[0]["severity"] == "urgent", n
    new = e.clock.now()
    log = [x["summary"] for x in e.svc.handle("log", {})["entries"] if "clock" in x["summary"]]
    assert any(_stamp(old) in s and _stamp(new) in s for s in log), log


def _stamp(t):
    import time
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))


def test_make_room_is_refused_and_queued_automatic_jobs_do_nothing_while_paused():
    e, c = used_recently()
    e.clock.step(days=40)
    e.svc.tick()
    with pytest.raises(Refused) as x:
        e.svc.handle("make-room", {"bytes": 10 ** 9, "absolute": False, "wait": 60})
    assert x.value.code == "clock_hold"
    for kind, args in (("cleaner", {"need": 10 ** 9}), ("quota", {})):
        j = e.svc._submit(kind, None, "auto", args)
        e.svc.run_jobs()
        assert j.result["skipped"] == "clock_hold" and j.result["actions"] == [], j.result
    j = e.svc._submit("offload", c["id"], "auto", {"files": ["a.bin"], "reason": "crash recovery"})
    e.svc.run_jobs()
    assert j.state == "failed" and j.error["code"] == "clock_hold", j.to_dict()
    assert local(e, c)


def test_an_automatic_job_that_runs_before_any_tick_saw_the_jump_does_nothing():
    e, c = used_recently()
    j = e.svc._submit("cleaner", None, "auto", {"need": 10 ** 9})
    e.clock.step(days=40)
    e.svc.run_jobs()
    assert j.result["skipped"] == "clock_hold" and local(e, c)


def test_a_restore_that_would_need_an_automatic_offload_is_refused_while_paused():
    e = new_env()
    a = e.make("Games", "a", {"x": 8_000_000})
    b = e.make("Games", "b", {"y": 8_000_000}, idle=40)         # truly idle: only the pause can keep it
    e.offload(a["id"])
    e.svc.tick()
    e.space.extra = e.capacity - 10_000_000                       # no room for a without offloading b
    e.clock.step(days=40)
    e.svc.tick()
    r = e.restore(a["id"])
    assert r["error"]["code"] == "clock_hold", r
    assert e.container(b["id"])["state"] == "LOCAL" and e.container(a["id"])["state"] == "OFFLOADED"


def test_manual_offload_keeps_working_while_paused():
    e, c = used_recently()
    e.clock.step(days=40)
    e.svc.tick()
    e.offload(c["id"])
    assert e.container(c["id"])["state"] == "OFFLOADED"


def test_the_pause_ends_at_the_next_sane_tick_and_the_notice_stays_until_read():
    e, c = used_recently()
    e.clock.step(days=40)
    e.svc.tick()
    assert e.svc.clock_hold
    rep = tick(e)
    assert not e.svc.clock_hold and rep["cleaner"].get("skipped") != "clock_hold"
    assert notices(e, "clock_forward")
    e.svc.handle("notices", {"ack": True})
    assert not notices(e, "clock_forward")


@pytest.mark.parametrize("hours", [10, 25, 24 * 3, 24 * 40])
def test_a_suspended_laptop_is_real_time_however_long(hours):
    """CLOCK_BOOTTIME runs on during suspend, so both clocks moved together."""
    e, c = used_recently()
    e.clock.advance(seconds=hours * HOUR)
    e.svc.tick()
    assert not e.svc.clock_hold and not notices(e, "clock_forward")


def test_a_suspend_and_a_clock_fault_together_are_still_a_fault():
    e, _ = used_recently()
    e.clock.advance(seconds=60 * HOUR)
    e.clock.step(days=40)
    e.svc.tick()
    assert e.svc.clock_hold


def test_the_threshold():
    e, _ = used_recently()
    e.clock.step(seconds=23 * HOUR)
    e.svc.tick()
    assert not e.svc.clock_hold
    e.clock.step(seconds=25 * HOUR)
    e.svc.tick()
    assert e.svc.clock_hold


def test_the_threshold_is_configurable_with_a_floor_of_one_hour():
    assert build({}).activity.clock_jump_hours == 24
    assert build({"activity": {"clock_jump_hours": 1}}).activity.clock_jump_hours == 1
    for bad in (0, 0.5, -1):
        with pytest.raises(ConfigError):
            build({"activity": {"clock_jump_hours": bad}})
    e, _ = used_recently(cfg={"activity": {"clock_jump_hours": 1, "settle_minutes": 10, "recent_change_minutes": 10}})
    e.clock.step(seconds=2 * HOUR)
    e.svc.tick()
    assert e.svc.clock_hold


def test_a_jump_made_while_the_daemon_was_stopped_is_seen_on_the_same_boot():
    e, c = used_recently()
    e.restart()
    e.clock.step(days=40)
    e.start()
    low_space(e)
    e.svc.tick()
    e.svc.run_jobs()
    assert e.svc.clock_hold and local(e, c) and notices(e, "clock_forward")


def test_across_a_reboot_boottime_says_nothing_so_the_pause_stays_with_an_urgent_notice():
    e, _ = used_recently()
    e.clock.reboot(off_seconds=72 * HOUR)
    e.svc.tick()
    n = notices(e, "clock_forward")
    assert e.svc.clock_hold and n and n[0]["severity"] == "urgent" and "reboot" in n[0]["message"], n
    tick(e)
    assert e.svc.clock_hold                                   # D60: until `clock-ok` or 24 hours of sane ticks


def test_a_short_power_off_is_not_noticed():
    e, _ = used_recently()
    e.clock.reboot(off_seconds=10 * HOUR)
    e.svc.tick()
    assert not e.svc.clock_hold and not notices(e, "clock_forward")


class NoBootTime(FakeClock):
    def boottime(self):
        return None


def test_without_clock_boottime_every_forward_jump_is_unconfirmed():
    e = new_env()
    e.clock.__class__ = NoBootTime
    c = e.make("Games", "g1", FILES, idle=2)
    e.svc.tick()
    e.clock.advance(seconds=60 * HOUR)
    e.svc.tick()
    assert e.svc.clock_hold and notices(e, "clock_forward")[0]["severity"] == "urgent" and local(e, c)


def test_the_real_clock_has_boottime_and_a_boot_id():
    a, b = Clock().boottime(), Clock().boottime()
    assert a is not None and b >= a
    assert len(Clock().boot_id()) > 10
