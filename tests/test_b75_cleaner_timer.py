"""B75: the cleaner's timer after the wall clock is set back.

Before: the tick ran the cleaner when `now - last_cleaner >= 60` on the WALL clock. After the date was set back (by
hand, NTP, a dead RTC), `now - last` was negative until the date caught up: a running daemon stopped checking free
space for that long (days), and the area could fill up. Now the cleaner is scheduled on a clock that setting the date
does not move (D68): CLOCK_BOOTTIME, else CLOCK_MONOTONIC; in tests the fake clock's running time.
"""
import pytest

from tests.harness.env import MB, Env


def mk(e, name, mb, idle):
    return e.make("Games", name, {"data.bin": mb * MB}, idle=idle)


@pytest.fixture
def e():
    env = Env(name="b75", capacity_mb=64)          # low 8 MB, target 16 MB
    env.start()
    env.add_collection("Games")
    return env


def tick(e, seconds=61):
    e.clock.advance(seconds)
    rep = e.svc.tick()
    e.svc.run_jobs()
    e.svc.run_jobs()
    return rep


def test_the_cleaner_runs_on_schedule_after_the_clock_is_set_back_three_days(e):
    tick(e)
    e.clock.step(days=-3)                           # the date goes back; running time does not
    ran = [("cleaner" in tick(e)) for _ in range(5)]
    assert ran == [True] * 5, ran


def test_the_cleaner_does_not_run_more_often_than_its_interval(e):
    tick(e)
    assert "cleaner" not in tick(e, 20)
    e.clock.step(days=-3)
    assert "cleaner" not in tick(e, 20)            # 40 s of running time since the last check
    assert "cleaner" in tick(e, 21)


def test_a_forward_step_does_not_make_it_run_early_either(e):
    tick(e)
    e.clock.step(days=2)
    assert "cleaner" not in tick(e, 10)


def test_low_space_still_makes_room_after_the_clock_is_set_back(e):
    for n, idle in (("g1", 70), ("g2", 60), ("g3", 50), ("g4", 40)):
        mk(e, n, 11, idle)
    # registering and syncing count as a change seen now. A container changed less than the set-back distance before
    # the step stays protected until the date catches up (D63: a corrected age is never more than the wall clock's);
    # here the last change is four running days before the step
    e.clock.advance(days=4)
    tick(e)
    e.clock.step(days=-3)
    for _ in range(3):                              # a backward step may hold automatic offloads for one tick (D52)
        tick(e)
    e.space.extra = 14 * MB                          # an installer eats the disk
    assert e.svc.ctx.free_bytes() < 8 * MB
    reps = [tick(e) for _ in range(3)]
    assert any("job" in r.get("cleaner", {}) for r in reps), [r.get("cleaner") for r in reps]
    assert e.svc.ctx.free_bytes() >= 16 * MB, e.svc.ctx.free_bytes() / MB
    assert e.files("g1")["data.bin"] == "EVICTED"
    assert e.fd.violations == []


def test_a_restart_after_the_clock_was_set_back_checks_at_once(e):
    tick(e)
    e.clock.step(days=-3)
    e.restart()
    e.start()
    assert "cleaner" in tick(e, 1)
    assert "cleaner" in tick(e)
