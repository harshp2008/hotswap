"""The clock offset ledger (D58 to D62): a forward jump that was not time passing is taken off every idle time, a clock
set back again reverses it, and a jump that cannot be classified holds automatic offloads until the clock is confirmed.
Injected clocks only: `advance` is time that passes (running or suspended), `step` changes only the wall clock."""
import os

import pytest

from hotswap import cli
from hotswap.errors import Refused
from tests.harness.env import Env

DAY = 86400
HOUR = 3600


def new_env(name="co", **kw):
    e = Env(name=name, **kw)
    e.start()
    e.add_collection("Games")
    return e


def files(n):
    return {f"{n}.bin": 20_000, f"data/{n}.pak": 10_000}


def world(name="co", **kw):
    """One container used yesterday, one idle for 40 days, and a ticked clock."""
    e = new_env(name, **kw)
    recent = e.make("Games", "recent", files("a"), idle=1)
    old = e.make("Games", "old", files("b"), idle=40)
    tick(e)
    return e, recent, old


def tick(e, seconds=61):
    e.clock.advance(seconds=seconds)
    rep = e.svc.tick()
    e.svc.run_jobs()
    return rep


def jump(e, days):
    """The wall clock alone moves, and the daemon looks."""
    e.clock.step(days=days)
    rep = e.svc.tick()
    e.svc.run_jobs()
    return rep


def idle(e, c):
    return e.svc.ctx.idle_days(e.svc.ctx.row(c["id"]))


def state(e, c):
    return e.container(c["id"])["state"]


def ledger(e):
    return [dict(r) for r in e.svc.db.q("SELECT * FROM clock_ledger ORDER BY id")]


def open_days(e):
    return sum(r["counted"] for r in ledger(e)) / DAY             # net: what idle times lose


def low_space(e):
    e.space.extra = e.capacity


def touch(e, c):
    e.svc.handle("touch", {"container": c["id"]})


def notices(e, kind="clock_forward"):
    return [n for n in e.svc.handle("notices", {})["notices"] if n["kind"] == kind]


def confirm(e):
    return e.svc.handle("resolve", {"action": "clock-ok"})


def make_room(e):
    return e.svc.handle("make-room", {"bytes": 10 ** 9, "absolute": False, "wait": 60})


# ---- a classified forward jump -----------------------------------------------------------------------------------------
def test_a_forty_day_fault_does_not_make_containers_look_forty_days_idler():
    e, recent, old = world()
    before = e.clock.now()
    jump(e, 40)
    assert 0.9 < idle(e, recent) < 1.1 and 39.9 < idle(e, old) < 40.2
    (row,) = ledger(e)
    assert row["old_time"] == before and row["new_time"] == e.clock.now() and row["detected_at"] == e.clock.now()
    assert abs(row["amount"] - 40 * DAY) < 5 and row["counted"] == row["amount"] and "forward" in row["reason"]
    assert 39.9 < e.svc.handle("detail", {"container": old["id"]})["container"]["idle_days"] < 40.2


def test_after_the_fault_the_cleaner_never_picks_what_was_used_yesterday():
    e, recent, old = world()
    jump(e, 40)
    low_space(e)
    for _ in range(3):
        tick(e)
    assert state(e, recent) == "LOCAL" and state(e, old) == "OFFLOADED"
    make_room(e)
    assert state(e, recent) == "LOCAL"


def test_a_ten_hour_suspend_changes_nothing():
    e, recent, _ = world()
    a = idle(e, recent)
    tick(e, 10 * HOUR)
    assert abs(idle(e, recent) - a - 10 / 24) < 0.01 and ledger(e) == [] and not e.svc.clock_hold


def test_a_three_day_suspend_is_real_time():
    e, recent, _ = world()
    a = idle(e, recent)
    tick(e, 3 * DAY)
    assert abs(idle(e, recent) - a - 3) < 0.01 and ledger(e) == [] and not e.svc.clock_hold


def test_a_suspend_and_a_fault_together_subtract_only_the_fault():
    e, recent, _ = world()
    a = idle(e, recent)
    e.clock.advance(seconds=3 * DAY)
    jump(e, 40)
    assert abs(open_days(e) - 40) < 0.01 and abs(idle(e, recent) - a - 3) < 0.01


def test_two_faults_add_up_and_use_between_them_only_loses_the_second():
    e, recent, old = world()
    jump(e, 40)
    tick(e)
    touch(e, recent)                                          # used, under the wrong date
    tick(e, 2 * DAY)
    jump(e, 10)
    assert abs(open_days(e) - 50) < 0.01
    assert 1.9 < idle(e, recent) < 2.1 and 41.9 < idle(e, old) < 42.2


def test_use_during_a_fault_counts_from_then():
    e, recent, _ = world()
    jump(e, 40)
    tick(e)
    touch(e, recent)
    tick(e, 35 * DAY)
    assert 34.9 < idle(e, recent) < 35.1


def test_a_command_sees_the_jump_before_any_tick_does():
    e, recent, _ = world()
    e.restart()
    e.clock.step(days=40)                                     # while the daemon was stopped, same boot
    e.start()
    assert e.svc.handle("detail", {"container": recent["id"]})["container"]["idle_days"] < 1.2
    assert abs(open_days(e) - 40) < 0.01


def test_a_restart_in_the_middle_of_a_fault_keeps_the_ledger():
    e, recent, old = world()
    jump(e, 40)
    for _ in range(2):
        e.restart()
        e.start()
        tick(e)
    assert len(ledger(e)) == 1 and 0.9 < idle(e, recent) < 1.1 and 39.9 < idle(e, old) < 40.2


def test_the_quiet_window_still_holds_across_a_fault():
    e, _, old = world(cfg={"activity": {"settle_minutes": 10, "recent_change_minutes": 360}})
    with open(os.path.join(old["path"], "b.bin"), "ab") as fh:
        fh.write(b"x")
    e.svc.handle("scan", {})
    e.sync(old["id"])
    tick(e)
    jump(e, 40)
    with pytest.raises(Refused) as x:
        e.offload(old["id"])
    assert x.value.code == "active" and state(e, old) == "LOCAL"
    low_space(e)
    tick(e)
    assert state(e, old) == "LOCAL"
    tick(e, 6 * HOUR)
    assert not e.svc.ctx.changed_recently(e.svc.ctx.row(old["id"]))


def test_the_idle_floor_still_holds_across_a_fault():
    e = new_env(cfg={"eviction": {"idle_days": 3}})
    c = e.make("Games", "g1", files("a"), idle=2)
    tick(e)
    jump(e, 40)
    low_space(e)
    tick(e)
    assert state(e, c) == "LOCAL"
    tick(e, DAY + HOUR)
    assert state(e, c) == "OFFLOADED"


def test_a_program_inside_still_blocks_during_a_fault():
    e, _, old = world()
    jump(e, 40)
    e.handles.open(old["path"], kind="cwd")
    low_space(e)
    tick(e)
    assert state(e, old) == "LOCAL"


# ---- the clock is corrected --------------------------------------------------------------------------------------------
def test_a_fault_that_stays_for_days_and_is_then_corrected():
    e, recent, old = world()
    third = e.make("Games", "third", files("c"), idle=40)
    tick(e)
    jump(e, 40)
    for _ in range(3):
        tick(e, DAY)
    assert 3.9 < idle(e, recent) < 4.1
    touch(e, third)                                           # used while the date was wrong
    jump(e, -40)
    tick(e)
    assert open_days(e) < 0.01, ledger(e)
    assert 3.9 < idle(e, recent) < 4.1, "not younger by the forty days a second time"
    assert 42.9 < idle(e, old) < 43.2
    assert idle(e, third) < 0.1                               # stamped in the future: looks just used, never older
    tick(e, 40 * DAY)
    assert 43.9 < idle(e, recent) < 44.1


def test_a_partial_correction_keeps_the_rest():
    e, recent, _ = world()
    jump(e, 40)
    tick(e)
    jump(e, -30)
    tick(e)
    assert abs(open_days(e) - 10) < 0.01 and 0.9 < idle(e, recent) < 1.1


def test_a_clock_set_back_far_further_than_the_fault_and_back_again_keeps_the_fault():
    e, recent, _ = world()
    jump(e, 40)
    tick(e)
    jump(e, -400)
    tick(e)
    jump(e, 400)
    assert abs(open_days(e) - 40) < 0.01 and 0.9 < idle(e, recent) < 1.1


def test_a_correction_made_while_the_daemon_was_stopped():
    e, recent, _ = world()
    jump(e, 40)
    tick(e)
    e.restart()
    e.clock.advance(seconds=50 * DAY)                         # the wall clock is still ahead of the last tick
    e.clock.step(days=-40)
    e.start()
    tick(e)
    assert open_days(e) < 0.01 and 50.9 < idle(e, recent) < 51.1


def test_a_fault_a_correction_and_a_second_fault():
    e, recent, _ = world()
    for _ in range(2):
        jump(e, 40)
        tick(e)
        jump(e, -40)
        tick(e)
    jump(e, 40)
    assert abs(open_days(e) - 40) < 0.01 and 0.9 < idle(e, recent) < 1.1


# ---- a jump that cannot be classified ----------------------------------------------------------------------------------
def unclassified(e, hours=72, wrong_days=0):
    e.clock.reboot(off_seconds=hours * HOUR)
    if wrong_days:
        e.clock.step(days=wrong_days)
    e.restart()
    e.start()
    e.svc.tick()
    e.svc.run_jobs()


def test_after_a_reboot_nothing_is_subtracted_and_automatic_offloads_stay_paused():
    e, recent, old = world()
    unclassified(e)
    low_space(e)
    for _ in range(10):
        rep = tick(e)
    assert rep["cleaner"] == {"skipped": "clock_hold"} and e.svc.clock_hold and open_days(e) == 0
    assert state(e, recent) == state(e, old) == "LOCAL"
    (n,) = notices(e)
    assert n["severity"] == "urgent" and "cannot tell" in n["message"] and "resolve --action clock-ok" in n["message"]
    st = e.svc.handle("status", {})
    assert st["clock_hold"] and any("clock-ok" in w["message"] for w in st["warnings"] if w["kind"] == "clock_hold")
    with pytest.raises(Refused) as x:
        make_room(e)
    assert x.value.code == "clock_hold" and "clock-ok" in x.value.message
    e.offload(old["id"])                                      # by hand it still works
    assert state(e, old) == "OFFLOADED"


def test_clock_ok_ends_the_pause():
    e, _, old = world()
    unclassified(e)
    r = confirm(e)
    assert r["confirmed"] and not e.svc.clock_hold and not notices(e)
    assert any("clock" in x["summary"] and x["kind"] == "resolve" for x in e.svc.handle("log", {})["entries"])
    low_space(e)
    tick(e)
    assert state(e, old) == "OFFLOADED"


def test_clock_ok_with_nothing_to_confirm_is_refused():
    e, _, _ = world()
    with pytest.raises(Refused) as x:
        confirm(e)
    assert x.value.code == "bad_state"


def test_a_day_of_consistent_ticks_ends_the_pause():
    e, _, _ = world()
    unclassified(e)
    for _ in range(143):
        tick(e, 600)
    assert e.svc.clock_hold
    tick(e, 600)
    assert not e.svc.clock_hold and not notices(e) and open_days(e) == 0


def test_time_the_daemon_did_not_see_counts_for_little():
    e, _, _ = world()
    unclassified(e)
    tick(e, 30 * HOUR)                                        # asleep for 30 hours: no ticks, no confirmation
    assert e.svc.clock_hold


def test_the_pause_and_its_progress_survive_a_restart():
    e, _, _ = world()
    unclassified(e)
    for _ in range(100):
        tick(e, 600)
    e.restart()
    e.start()
    assert e.svc.clock_hold
    for _ in range(45):
        tick(e, 600)
    assert not e.svc.clock_hold


def test_another_jump_starts_the_day_again():
    e, _, _ = world()
    unclassified(e)
    for _ in range(100):
        tick(e, 600)
    jump(e, 40)                                               # this one is classified: recorded as well
    assert abs(open_days(e) - 40) < 0.01
    for _ in range(100):
        tick(e, 600)
    assert e.svc.clock_hold
    for _ in range(45):
        tick(e, 600)
    assert not e.svc.clock_hold


def test_correcting_an_unclassified_jump_does_not_cancel_an_earlier_fault():
    e, _, _ = world()
    jump(e, 40)                                               # recorded, and the clock is still ahead by it
    tick(e)
    unclassified(e, hours=1, wrong_days=30)
    jump(e, -30)
    assert abs(open_days(e) - 40) < 0.01 and e.svc.clock_hold


def test_observe_mode_refuses_clock_ok():
    e, _, _ = world()
    unclassified(e)
    e.restart(e.cfg.with_changes(mode={"mode": "observe"}))
    with pytest.raises(Refused) as x:
        confirm(e)
    assert x.value.code == "observe_mode"


# ---- the command line and the settings ---------------------------------------------------------------------------------
def test_the_command_line_needs_no_container_for_clock_ok_only():
    p = cli._parser()
    a = p.parse_args(["resolve", "--action", "clock-ok"])
    assert cli._args_for(a) == {"container": None, "action": "clock-ok"}
    e, _, _ = world()
    with pytest.raises(Refused) as x:
        e.svc.handle("resolve", {"container": None, "action": "restore"})
    assert x.value.code == "bad_request" and "container" in x.value.message


def test_the_jump_threshold_is_bound_to_go_live():
    from hotswap import golive
    from hotswap.config import build
    assert golive.safety(build({}))["activity.clock_jump_hours"] == 24.0


# ---- stamps made before the clock was set back (B71) -------------------------------------------------------------------
def test_b71_used_then_set_back_a_day_then_forty_days_ahead():
    """Before: a stamp made before the step back lay "after" the jump by its wall value, so nothing was taken off it
    and a container used an hour ago looked 39 days idle. Found by the random campaign (seed 6)."""
    e, _, old = world()                                       # nothing else about it is recent
    touch(e, old)
    tick(e)
    jump(e, -1)
    tick(e)
    jump(e, 40)
    assert idle(e, old) < 0.1


def test_a_lost_rtc_date_put_right_again_does_not_freeze_the_idle_times():
    e, recent, old = world()
    jump(e, -400)
    tick(e)
    jump(e, 400)
    tick(e)
    assert 0.9 < idle(e, recent) < 1.1 and 39.9 < idle(e, old) < 40.2
    low_space(e)
    tick(e)
    assert state(e, old) == "OFFLOADED" and state(e, recent) == "LOCAL"


def test_a_stamp_made_while_the_date_was_lost_is_put_right_with_the_date():
    e, _, old = world()
    jump(e, -400)
    touch(e, old)
    tick(e)
    jump(e, 400)
    assert idle(e, old) < 0.1


def test_undoing_a_wrongly_confirmed_date_does_not_cancel_an_earlier_fault():
    """+40 d recorded, then 30 d wrong across a reboot and confirmed by mistake, then those 30 d are taken back: the
    first fault is still there and still subtracted."""
    e, recent, old = world()
    jump(e, 40)
    tick(e)
    unclassified(e, hours=25, wrong_days=30)
    confirm(e)
    tick(e)
    jump(e, -30)
    tick(e)
    assert 1.9 < idle(e, recent) < 2.2 and 40.9 < idle(e, old) < 41.2


def test_go_live_check_says_how_to_end_an_unconfirmed_pause():
    e, _, _ = world(live=False)
    unclassified(e)
    checks = e.svc.handle("go-live", {"check": True})["checks"]
    assert any("resolve --action clock-ok" in str(c) for c in checks), checks
