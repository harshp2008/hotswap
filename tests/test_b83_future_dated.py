"""B83 (D77): a change dated in the future (the clock was ahead when it was made, and was then put right) is uploaded at the
next automatic sync, not when the date catches up with it.

For uploads only. The cleaner, a manual offload and the idle time still read the same stamp as "just changed" (D63, D75).
Three stamps written while the date was ahead could each hold the upload back: the time of the last change, the stored
back-off of a failed sync, and the wake-up time of a sync that waits for the network.
"""
import os

import pytest

from hotswap.errors import Refused
from hotswap.util import md5_bytes
from tests.test_integrity_faults import new_env

DAY, HOUR = 86400, 3600
V0, A, B = b"save 0 " * 50, b"save A, made while the date was wrong " * 40, b"save B, made later " * 60


class World:
    """One container with one save file on Drive, ticking like the daemon does."""

    def __init__(self, kind="dir", **kw):
        self.e = e = new_env("b83", **kw)
        if kind == "dir":
            c = e.make("Games", "g1", {"save.dat": V0, "other.bin": 3000})
            self.cid, self.path, self.rel = c["id"], os.path.join(c["path"], "save.dat"), "save.dat"
        else:
            self.path = os.path.join(e.add_collection("Files", mode="file"), "report.pdf")
            self.write(V0)
            e.svc.handle("scan", {})
            self.cid = e.svc.db.one("SELECT id FROM containers WHERE kind='file'")["id"]
            e.sync(self.cid)
            self.rel = e.svc.db.one("SELECT rel FROM files WHERE container_id=?", (self.cid,))["rel"]
        self.tick()
        assert self.state() == "SYNCED"

    def write(self, data):
        with open(self.path, "wb") as fh:
            fh.write(data)
        now = int(self.e.clock.now() * 1e9)                    # as on a real system: the file carries the (wrong) date
        os.utime(self.path, ns=(now, now))

    def tick(self, seconds=61):
        self.e.clock.advance(seconds=seconds)
        rep = self.e.svc.tick(force_scan=True)
        self.e.svc.run_jobs()
        return rep

    def row(self):
        return self.e.svc.ctx.row(self.cid)

    def state(self):
        return self.e.files(self.cid)[self.rel]

    def live(self):
        return self.e.fd.peek(f"{self.e.svc.ctx.area_id}/{self.row()['drive_path']}/{self.rel}")

    def last_sync(self):
        return [j for j in self.e.svc.jobs if j.kind == "sync" and j.container_id == self.cid][-1]

    def save_while_ahead(self, ahead, data=A):
        """The date jumps ahead, a game is saved, the daemon sees the change, the date is put right."""
        self.e.clock.step(seconds=ahead)
        self.tick()
        self.write(data)
        self.tick()
        assert self.state() == "DIRTY" and self.last_sync().result["deferred"] == "settling"
        self.e.clock.step(seconds=-ahead)

    def in_history(self, data):
        return any("/.history/" in k and k.endswith("/" + self.rel) and m == md5_bytes(data)
                   for k, m in self.e.fd.all_objects().items())

    def clean(self):
        """Everything is on Drive, nothing was overwritten without its history move, verify finds nothing."""
        e = self.e
        assert set(e.files(self.cid).values()) == {"SYNCED"}, e.files(self.cid)
        assert self.live() == open(self.path, "rb").read()
        assert e.fd.violations == [] and not e.fd.duplicates
        assert not e.svc.db.q("SELECT * FROM uploads")
        assert not e.svc.db.q("SELECT * FROM remote_ops WHERE status IN ('PLANNED','MOVED')")
        rep = e.svc.handle("verify", {"container": self.cid, "wait": 60})["result"]
        assert rep["ok"] and rep["problems"] == 0, rep
        assert self.row()["attention"] is None and self.row()["retry_count"] == 0


# ---- the fix -----------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("kind", ["dir", "file"])
@pytest.mark.parametrize("ahead", [HOUR, 10 * DAY, 40 * DAY])
def test_it_is_uploaded_at_the_next_sync_after_the_date_is_right(ahead, kind):
    w = World(kind)
    w.save_while_ahead(ahead)
    assert w.row()["last_change_seen"] > w.e.clock.now() + 120, "the stamp must be in the future for this to be a test"
    w.tick()
    assert w.last_sync().result["deferred"] is None, w.last_sync().result
    assert w.state() == "SYNCED" and w.live() == A and w.in_history(V0)
    w.clean()


def test_a_new_file_too():
    w = World()
    w.e.clock.step(days=10)
    w.tick()
    new = os.path.join(os.path.dirname(w.path), "new.sav")
    with open(new, "wb") as fh:
        fh.write(B)
    w.tick()
    w.e.clock.step(days=-10)
    w.tick()
    assert w.e.files(w.cid)["new.sav"] == "SYNCED"
    w.clean()


def test_after_a_restart_too():
    """The stamp is in the database: a daemon started after the correction reads the same one."""
    w = World()
    w.save_while_ahead(10 * DAY)
    w.e.restart()
    w.e.start()
    w.tick()
    assert w.state() == "SYNCED" and w.live() == A
    w.clean()


# ---- the cleaner and offloads are not told that it is old ------------------------------------------------------------------
def test_the_cleaner_still_takes_the_container_for_recently_changed():
    w = World()
    e, ctx = w.e, w.e.svc.ctx
    w.save_while_ahead(40 * DAY)
    stamp = w.row()["last_change_seen"]
    w.tick()
    assert w.state() == "SYNCED", "uploaded, so only the stamp can keep it now"
    assert w.row()["last_change_seen"] == stamp, "the upload must not touch the stamp"
    w.tick()
    assert not e.svc.clock_hold, "the pause is over, so the cleaner is really asked"
    e.space.extra = e.capacity
    for _ in range(3):
        w.tick()
        r = w.row()
        assert r["state"] == "LOCAL" and w.state() == "SYNCED", "the cleaner took it"
        assert ctx.changed_recently(r) and ctx.set_back_until(r) is not None and ctx.is_active(r, handles=[])
        assert ctx.idle_days(r) < 0.1
    n = e.svc.db.one("SELECT data_json FROM notices WHERE kind='no_candidate' ORDER BY id DESC")
    assert n is not None and '"clock_set_back"' in n["data_json"], n
    with pytest.raises(Refused) as x:
        e.offload(w.cid)
    assert x.value.code == "active"


# ---- edited again -------------------------------------------------------------------------------------------------------
def test_edited_again_after_the_upload():
    w = World()
    w.save_while_ahead(10 * DAY)
    w.tick()
    w.write(B)
    w.tick()
    assert w.last_sync().result["deferred"] == "settling" and w.state() == "DIRTY", "an ordinary change again"
    w.tick(660)
    assert w.live() == B and w.in_history(A) and w.in_history(V0)
    w.clean()


def test_edited_again_before_the_first_sync_after_the_correction():
    w = World()
    w.save_while_ahead(10 * DAY)
    w.write(B)
    w.tick()                                                  # the scan comes first: the change is dated now
    assert w.last_sync().result["deferred"] == "settling" and w.live() == V0
    w.tick(660)
    assert w.live() == B and w.in_history(V0)
    w.clean()


def test_still_being_written_is_not_recorded_as_safe():
    """The only case in which the quiet minutes are skipped: the file must hold still during its own upload."""
    w = World()
    w.save_while_ahead(10 * DAY)

    def still_writing(_local, path):
        if path.endswith("/save.dat"):
            w.write(B)
        else:                                                 # the daily copy of the database comes first
            w.e.fd.on_upload = still_writing
    w.e.fd.on_upload = still_writing
    w.tick()
    assert w.state() == "DIRTY", "a file that changed during its upload is not proven"
    for _ in range(3):
        w.tick(660)
    assert w.live() == B and w.in_history(V0)
    w.clean()


def test_a_program_inside_still_holds_it_back():
    w = World()
    w.save_while_ahead(10 * DAY)
    w.e.handles.open(w.path)
    w.tick()
    assert w.last_sync().result["deferred"] == "active" and w.live() == V0
    w.e.handles.clear()
    w.tick()
    assert w.live() == A
    w.clean()


# ---- the clock goes back and forth ----------------------------------------------------------------------------------------
def test_the_corrected_clock_jumps_back_and_forth():
    w = World()
    for n, ahead in enumerate((10 * DAY, 40 * DAY, 3 * HOUR, 10 * DAY)):
        data = A + str(n).encode()
        w.save_while_ahead(ahead, data)
        w.tick()
        assert w.live() == data, f"round {n}"
        w.clean()


def test_back_and_forth_before_any_sync_got_through():
    w = World()
    w.save_while_ahead(10 * DAY)
    for step in (10 * DAY, -10 * DAY, 40 * DAY, -40 * DAY):
        w.e.clock.step(seconds=step)
    w.tick()
    assert w.live() == A
    w.clean()


def test_far_behind_and_right_again():
    """The other fault: the date falls back a year; what was saved before that is dated in the future meanwhile."""
    w = World()
    w.write(A)
    w.tick()
    w.e.clock.step(days=-365)
    w.tick()
    assert w.live() == A
    w.e.clock.step(days=365)
    w.tick()
    w.clean()


# ---- the two other stamps that held the upload back --------------------------------------------------------------------------
def test_the_back_off_of_a_failed_sync_does_not_last_until_the_date_catches_up():
    w = World()
    w.e.clock.step(days=10)
    w.tick()
    w.write(A)
    w.tick()
    w.e.fd.fail_next("upload", count=1)
    w.tick(660)
    assert w.row()["next_retry_at"] > w.e.clock.now() and w.state() == "DIRTY"
    w.e.clock.step(days=-10)
    w.tick()
    assert w.last_sync().result["deferred"] is None and w.live() == A, w.last_sync().result
    w.clean()


def test_a_sync_that_waits_for_the_network_wakes_up():
    w = World()
    w.e.clock.step(days=10)
    w.tick()
    w.write(A)
    w.tick()
    job = w.e.svc._submit("sync", w.cid, "auto")
    w.e.fd.offline = True
    w.e.svc.run_jobs()
    assert job.state == "waiting_network"
    w.e.clock.step(days=-10)
    w.e.fd.offline = False
    w.tick()
    w.tick()
    assert job.state == "done" and w.live() == A, job.to_dict()
    w.clean()


def test_an_offload_that_waits_for_the_network_is_not_woken_early():
    """Uploads only: an offload deletes, so nothing about when it runs is changed here."""
    w = World()
    w.e.clock.step(days=10)
    w.tick()
    job = w.e.svc._submit("offload", w.cid, "user", {"manual": True, "force": True})
    w.e.fd.offline = True
    w.e.svc.run_jobs()
    assert job.state == "waiting_network"
    w.e.clock.step(days=-10)
    w.e.fd.offline = False
    w.tick()
    assert job.state == "waiting_network" and w.state() == "SYNCED"


# ---- what has not changed ------------------------------------------------------------------------------------------------
def test_an_ordinary_change_still_waits_for_the_quiet_minutes():
    w = World()
    w.write(A)
    for _ in range(9):
        w.tick()
        assert w.last_sync().result["deferred"] == "settling" and w.live() == V0
    w.tick(120)
    assert w.live() == A
    w.clean()


def test_an_ordinary_back_off_is_still_kept():
    w = World()
    w.write(A)
    w.tick()
    w.e.fd.fail_next("upload", count=1)
    w.tick(660)
    assert w.row()["retry_count"] == 1
    w.tick(30)
    assert w.last_sync().result["deferred"] == "backoff" and w.state() == "DIRTY"
    w.tick(60)
    assert w.live() == A
    w.clean()


@pytest.mark.parametrize("back", [1, 60, 119])
def test_a_clock_nudged_back_a_little_is_no_reason_to_hurry(back):
    """NTP puts the clock back by a second while a game is writing: that is not a change from the future."""
    w = World()
    w.write(A)
    w.tick()
    w.e.clock.step(seconds=-back)
    w.e.svc.tick(force_scan=True)
    w.e.svc.run_jobs()
    assert w.last_sync().result["deferred"] == "settling" and w.live() == V0
    w.tick(660 + back)
    assert w.live() == A


def test_only_the_files_own_time_is_in_the_future():
    """Unpacked from an archive with a date of next year: the clock is right, so hotswap saw the change today."""
    w = World()
    w.write(A)
    t = w.e.clock.now() + 365 * DAY
    os.utime(w.path, (t, t))
    w.tick()
    assert w.last_sync().result["deferred"] == "settling"
    w.tick(660)
    assert w.live() == A and w.e.svc.ctx.idle_days(w.row()) < 0.1
    w.clean()
