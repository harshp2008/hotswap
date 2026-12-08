"""The Drive history purge and the delete grace measure time with the corrected clock and pause on a clock fault
(D63 to D65). Injected clocks only: `advance` is time that passes, `step` changes only the wall clock."""
import os

import pytest

from hotswap import golive
from hotswap.errors import RemoteError
from tests.harness.env import Env

DAY = 86400
HOUR = 3600
KEEP_DAYS = 10.0
GRACE_H = 72.0
CFG = {"history": {"keep_days": KEEP_DAYS}, "sync": {"delete_grace_hours": GRACE_H}}


def write(e, c, rel, data: bytes):
    with open(os.path.join(c["path"], rel), "wb") as fh:
        fh.write(data)
    e.svc.handle("scan", {})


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


def history(e) -> set:
    return {k for k in e.fd.all_objects() if "/.history/" in k}


def on_drive(e, c, rel) -> bool:
    return f"{e.area_id}/{c['drive']}/{rel}" in e.fd.all_objects()


def world(name="pg", cfg=None):
    """A container with two history versions of `a` (the older one may be purged, the newer one is the newest and
    stays) and a file `gone` that the user has just deleted (its Drive copy waits out the grace)."""
    merged = {k: dict(v) for k, v in CFG.items()}
    for k, v in (cfg or {}).items():
        merged.setdefault(k, {}).update(v)
    e = Env(name=name, cfg=merged)
    e.start()
    e.add_collection("Games")
    files = {f"f{i}": b"F" * 300 for i in range(12)}
    files.update({"a": b"v0" * 500, "gone": b"G" * 700})
    c = e.make("Games", "g1", files)
    c["drive"] = e.svc.ctx.resolve(c["id"])["drive_path"]
    tick(e)
    for i in (1, 2):
        write(e, c, "a", f"v{i}".encode() * 500)
        e.sync(c["id"])
    os.unlink(os.path.join(c["path"], "gone"))
    e.svc.handle("scan", {})
    tick(e)
    old = sorted(history(e))[0]                            # v0: superseded, not the newest version of `a`
    assert len([k for k in history(e) if k.endswith("/a")]) == 2 and on_drive(e, c, "gone")
    return e, c, old


def pause_notices(e) -> int:
    return e.svc.db.scalar("SELECT COUNT(*) FROM notices WHERE kind='clock_removals'", (), 0)


def reboot_with_wrong_date(e, days=40):
    e.svc.close()
    e.clock.reboot(off_seconds=60)
    e.clock.step(days=days)
    e.restart()
    e.start()
    e.svc.run_jobs()


def confirm(e):
    return e.svc.handle("resolve", {"action": "clock-ok"})


def untouched(e, c, old):
    assert old in history(e), "a history version was purged"
    assert on_drive(e, c, "gone"), "the delete grace ended"


def both_happened(e, c, old):
    assert old not in history(e), "the old history version was not purged"
    assert not on_drive(e, c, "gone"), "the delete grace did not end"
    assert [k for k in history(e) if k.endswith("/a")], "the newest version of a path was purged"
    assert e.fd.violations == []


# ---- real time still works ---------------------------------------------------------------------------------------------
def test_real_time_purges_and_expires_on_schedule():
    e, c, old = world()
    tick(e, GRACE_H * HOUR - 2 * HOUR)
    assert on_drive(e, c, "gone") and old in history(e)
    tick(e, 3 * HOUR)
    assert not on_drive(e, c, "gone") and old in history(e)
    tick(e, (KEEP_DAYS + 1) * DAY)
    both_happened(e, c, old)


# ---- a classified forward fault ------------------------------------------------------------------------------------------
def test_a_forty_day_fault_purges_nothing_early_and_ends_no_grace():
    e, c, old = world()
    jump(e, 40)
    untouched(e, c, old)
    for _ in range(3):
        tick(e)
    tick(e, DAY + HOUR)                                       # the next daily purge, with the date still wrong
    untouched(e, c, old)


def test_a_fault_does_not_shorten_or_stretch_the_real_time():
    e, c, old = world()
    jump(e, 40)
    tick(e, (KEEP_DAYS + 1) * DAY)
    tick(e)
    both_happened(e, c, old)


def test_a_whole_container_delete_waits_for_true_time():
    e, _c, _old = world()
    c = e.make("Games", "g2", {"a": b"A" * 900})
    c["drive"] = e.svc.ctx.resolve(c["id"])["drive_path"]
    e.svc.handle("unregister", {"container": c["id"], "delete_from_drive": True})
    tick(e)
    jump(e, 40)
    tick(e)
    tick(e)
    assert on_drive(e, c, "a"), "Delete from Drive ran 40 days early by the wall clock"
    tick(e, GRACE_H * HOUR)
    assert not on_drive(e, c, "a")


def test_a_fault_the_daemon_has_not_ticked_over_yet_removes_nothing():
    e, c, old = world()
    tick(e, 2 * DAY)                                          # real: nothing is due yet
    real_ls = e.fd.lsjson

    def lsjson(path="", recursive=False):                     # the date goes wrong while the purge lists history
        out = real_ls(path, recursive)
        if path.endswith(".history") and not moved:
            moved.append(1)
            e.clock.step(days=40)
        return out

    moved: list = []
    e.fd.lsjson = lsjson
    e.svc.daily()
    e.fd.lsjson = real_ls
    assert moved
    untouched(e, c, old)
    e.svc.sync.propagate_user_deletes()
    e.svc.sync.process_remote_deletes()
    untouched(e, c, old)


def test_a_retried_purge_that_fails_is_not_tried_again_at_every_tick():
    e, _c, _old = world()
    jump(e, 40)                                               # the daily purge meets the pause and waits
    calls: list = []
    real_ls = e.fd.lsjson

    def lsjson(path="", recursive=False):
        if path.endswith(".history"):
            calls.append(1)
            raise RemoteError("listing failed")
        return real_ls(path, recursive)

    e.fd.lsjson = lsjson
    with pytest.raises(RemoteError):
        tick(e)
    tick(e)
    tick(e)
    assert len(calls) == 1


# ---- the unclassifiable jump -----------------------------------------------------------------------------------------------
def test_an_unclassifiable_jump_pauses_both_until_clock_ok():
    e, c, old = world()
    reboot_with_wrong_date(e)
    for _ in range(3):
        tick(e)
    tick(e, DAY + HOUR)
    assert e.svc.ctx.clock_guard.pending()
    untouched(e, c, old)
    confirm(e)                                                # the user says the new date is right
    tick(e)
    both_happened(e, c, old)                                  # at the next tick, not at the next day


def test_a_corrected_date_then_clock_ok_removes_nothing_early():
    e, c, old = world()
    reboot_with_wrong_date(e)
    tick(e)
    e.clock.step(days=-40)
    tick(e)
    confirm(e)
    tick(e)
    tick(e)
    untouched(e, c, old)


def test_a_day_of_running_ends_the_pause():
    e, c, old = world()
    reboot_with_wrong_date(e)
    for _ in range(150):
        tick(e, 600)
        if not e.svc.ctx.clock_guard.pending():
            break
    assert not e.svc.ctx.clock_guard.pending()
    tick(e)
    both_happened(e, c, old)


def test_one_notice_per_pause():
    e, c, old = world()
    reboot_with_wrong_date(e)
    for _ in range(5):
        tick(e)
    assert pause_notices(e) == 1
    e.svc.db.exec("UPDATE notices SET delivered=1")
    for _ in range(5):
        tick(e)
    e.restart()
    e.start()
    tick(e)
    assert pause_notices(e) == 1, "one per pause, not one per tick or per restart"
    confirm(e)
    tick(e)
    reboot_with_wrong_date(e)
    tick(e)
    assert pause_notices(e) == 2


def test_a_restart_in_the_pause_keeps_pausing():
    e, c, old = world()
    reboot_with_wrong_date(e)
    tick(e)
    e.restart()
    e.start()
    tick(e)
    tick(e, DAY + HOUR)
    untouched(e, c, old)


def test_a_restart_in_the_middle_of_a_fault_keeps_the_correction():
    e, c, old = world()
    jump(e, 40)
    e.restart()
    e.start()
    for _ in range(3):
        tick(e)
    untouched(e, c, old)


def test_a_fault_while_the_daemon_is_stopped_is_corrected():
    e, c, old = world()
    e.svc.close()
    e.clock.step(days=40)
    e.restart()
    e.start()
    for _ in range(3):
        tick(e)
    untouched(e, c, old)


# ---- the clock set back ----------------------------------------------------------------------------------------------------
def test_a_fault_and_its_correction_leave_the_schedule_alone():
    e, c, old = world()
    jump(e, 40)
    tick(e)
    jump(e, -40)
    tick(e)
    untouched(e, c, old)
    tick(e, (KEEP_DAYS + 1) * DAY)
    both_happened(e, c, old)


def test_the_daily_purge_runs_again_after_the_clock_is_set_back():
    e, c, old = world()
    jump(e, -40)
    tick(e)
    assert "daily" in tick(e, DAY + HOUR), "the daily chores waited for the date to catch up"


def test_a_deletion_after_the_clock_was_set_back_still_expires():
    e, c, _old = world()
    jump(e, -40)
    tick(e)
    os.unlink(os.path.join(c["path"], "f0"))
    tick(e, HOUR)                                             # the scan notices it
    tick(e, GRACE_H * HOUR + HOUR)
    assert not on_drive(e, c, "f0")


def test_the_newest_version_stays_when_a_fault_stamped_an_older_one_later():
    """B73: version folder names sort by the wall clock, so after a corrected fault the version written during it
    sorted as the newest and the really newest one could be purged."""
    e, c, _old = world(cfg={"history": {"max_gb": 0.0000001}})
    jump(e, 40)
    tick(e)
    write(e, c, "a", b"during-the-fault" * 100)
    e.sync(c["id"])                                           # moves v2 out, stamped 40 days ahead
    jump(e, -40)
    tick(e)
    write(e, c, "a", b"after-the-fault" * 100)
    e.sync(c["id"])                                           # moves "during-the-fault" out: the newest version
    last = b"during-the-fault" * 100
    e.svc.daily()
    left = [e.fd.peek(k) for k in history(e) if k.endswith("/a")]
    assert last in left, "the newest version of the path was purged"


def test_a_version_stamped_in_the_second_of_a_jump_is_not_read_as_older():
    """B77, first case: a version's name keeps whole seconds only, so a move in the very second a jump was recorded read
    as made before it, and was placed in an earlier stretch of the clock that had shown the same dates."""
    e, c, _old = world(cfg={"history": {"keep_days": 5.0}})
    jump(e, 8)
    tick(e, 10 * DAY)                                         # the wrong date runs for a while
    jump(e, -8)
    write(e, c, "a", b"x" * 900)
    tick(e, 100.5 - e.clock.now() % 1)                        # half way into a second
    e.clock.step(days=2)
    e.svc.ctx.clock_guard.observe(tick=True)
    before = history(e)
    e.svc.db.exec("UPDATE containers SET last_change_seen = NULL")
    e.svc.handle("sync", {"container": c["id"], "force": True})
    e.svc.run_jobs()
    (version,) = [k for k in history(e) - before if k.endswith("/a")]
    write(e, c, "a", b"y" * 900)
    e.sync(c["id"])                                           # a newer one: the first may be purged once old enough
    jump(e, 8)
    tick(e)
    assert version in history(e), "a version made minutes ago was purged as older than 5 days"


def _dates_shown_twice(e):
    """A wrong date ran for ten days and was corrected: the dates around now have been on the clock before."""
    jump(e, 8)
    tick(e, 10 * DAY)
    jump(e, -8)
    tick(e)


def test_a_small_step_back_does_not_move_an_older_version_into_an_earlier_stretch():
    """B77, second case: a step back under clock_jump_hours is not entered, so after a later jump the ledger believed
    the clock had never shown the stamp, and matched it to the earlier time the same dates were on the clock."""
    e, c, _old = world(cfg={"history": {"keep_days": 5.0}})
    _dates_shown_twice(e)
    before = history(e)
    write(e, c, "a", b"x" * 900)
    e.sync(c["id"])
    (version,) = [k for k in history(e) - before if k.endswith("/a")]
    write(e, c, "a", b"y" * 900)
    e.sync(c["id"])
    jump(e, -2 / 24)
    tick(e)
    jump(e, 8)
    tick(e)
    assert version in history(e), "a version made minutes ago was purged as older than 5 days"


def test_a_step_back_too_small_to_be_noticed_is_covered_too():
    """B77, third case: twenty minutes back after twenty-two quiet ones. The wall clock still reads later than at the
    last look, so nothing is detected at all."""
    e, c, _old = world(cfg={"history": {"keep_days": 5.0}})
    _dates_shown_twice(e)
    before = history(e)
    write(e, c, "a", b"x" * 900)
    e.sync(c["id"])
    (version,) = [k for k in history(e) - before if k.endswith("/a")]
    write(e, c, "a", b"y" * 900)
    e.sync(c["id"])                                           # two syncs, 22 minutes, and no tick
    e.clock.step(seconds=-1200)
    assert e.svc.ctx.clock_guard.jump() is None
    tick(e)
    jump(e, 8)
    tick(e)
    assert version in history(e)


def test_a_small_step_back_does_not_make_a_used_container_look_idle():
    e, c, _old = world()
    _dates_shown_twice(e)
    e.svc.handle("touch", {"container": c["id"]})
    tick(e)
    jump(e, -2 / 24)
    tick(e)
    jump(e, 8)
    tick(e)
    assert e.svc.ctx.idle_days(e.svc.ctx.row(c["id"])) < 1


# ---- dry-run, observe and the go-live record -----------------------------------------------------------------------------
@pytest.mark.expects_dry_run
@pytest.mark.parametrize("how", ["dry-run", "observe", "revoked", "keep_days changed"])
def test_nothing_is_removed_outside_confirmed_live_mode(how):
    e, c, _old = world(cfg={"history": {"max_gb": 0.0000001}})      # both limits would take a version
    e.clock.advance(days=KEEP_DAYS + 30)
    if how in ("dry-run", "observe"):
        e.cfg = e.cfg.with_changes(mode={"mode": how})
        e.restart()
        e.start()
    elif how == "revoked":
        e.svc.db.set_meta(golive.RECORD_KEY, None)
    else:
        e.svc.ctx.set_config(e.svc.cfg.with_changes(history={"keep_days": 1.0}))
    before = history(e)
    for _ in range(3):
        tick(e, DAY + HOUR)
    assert before <= history(e)
    assert on_drive(e, c, "gone")
    assert e.svc.ctx.dry_run
