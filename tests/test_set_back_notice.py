"""The clock was set back and the cleaner finds nothing to offload: the urgent notice names the reason, the container(s) and
the date they stop counting as "recently changed" (D75; D63's choice to keep them is not changed).

The notice keeps its kind (`no_candidate`); what is new is its text and `data`:
    {"reason": "clock_set_back", "containers": [{"id", "name", "until"}], "needed": ..., "skipped": ...}
"""
import json
import os

import pytest

from hotswap.clockguard import stamp
from hotswap.errors import Refused
from hotswap.policy import CView, Params, plan_eviction, plan_quota
from tests.test_integrity_faults import new_env

DAY = 86400
G = 1 << 30


# ---- the policy alone ---------------------------------------------------------------------------------------------------
def view(cid, until=None, **kw):
    kw = {"state": "LOCAL", "idle_days": 0.0, "evictable": (("a", G),), "local_bytes": G,
          "active": until is not None, **kw}
    return CView(id=cid, name=f"name-{cid}", collection="Games", set_back_until=until, **kw)


def the_notice(*views):
    plan = plan_eviction(list(views), 10 * G, Params())
    assert plan.actions == [] and len(plan.notices) == 1, plan
    return plan.notices[0]


def test_one_container():
    n = the_notice(view("a", until=2_000_000_000.0))
    assert n.kind == "no_candidate" and n.data["reason"] == "clock_set_back"
    assert n.data["containers"] == [{"id": "a", "name": "name-a", "until": 2_000_000_000.0}]
    assert n.data["needed"] == 10 * G and n.data["skipped"] == [("a", "active")]
    assert "clock was set back" in n.message and f"name-a (until {stamp(2_000_000_000.0)})" in n.message
    assert "30 idle days" in n.message and "change any file in it once" in n.message


def test_several_containers_the_soonest_first():
    n = the_notice(view("a", until=2_000_090_000.0), view("b", until=2_000_000_000.0))
    assert [c["id"] for c in n.data["containers"]] == ["b", "a"]
    assert f"name-b (until {stamp(2_000_000_000.0)}), name-a (until {stamp(2_000_090_000.0)})" in n.message


def test_many_containers_the_text_names_five_and_the_data_all():
    n = the_notice(*(view(f"c{i}", until=2_000_000_000.0 + i) for i in range(8)))
    assert len(n.data["containers"]) == 8
    assert "name-c4 (" in n.message and "name-c5 (" not in n.message and "and 3 more" in n.message


@pytest.mark.parametrize("other", [{"pinned": True}, {"active": True}, {"unverified": True}, {"state": "OFFLOADED", "local_bytes": 0}])
def test_it_is_said_next_to_containers_that_are_out_of_the_question_anyway(other):
    n = the_notice(view("a", until=2_000_000_000.0), view("b", **other))
    assert n.data["reason"] == "clock_set_back" and [c["id"] for c in n.data["containers"]] == ["a"]


@pytest.mark.parametrize("why", [{"pinned": True}, {"in_use": True}, {"busy": True}, {"state": "ATTENTION"},
                                 {"state": "RESTORING"}])
def test_a_container_that_is_held_by_something_else_as_well_is_not_named(why):
    n = the_notice(view("a", until=2_000_000_000.0, **why))
    assert "reason" not in n.data and "clock" not in n.message, n


def test_without_a_set_back_the_notice_is_what_it_was():
    n = the_notice(view("a", active=True))
    assert n.kind == "no_candidate" and n.data == {"needed": 10 * G, "skipped": [("a", "active")]}
    assert n.message == "no container can be offloaded (all are pinned, active, unverified or already offloaded)"


def test_not_the_only_reason_another_container_is_simply_not_idle_long_enough():
    n = the_notice(view("a", until=2_000_000_000.0), view("b", idle_days=3.0))
    assert n.kind == "nothing_idle" and "reason" not in n.data


def test_the_quota_pass_says_it_too():
    plan = plan_quota([view("a", until=2_000_000_000.0)], Params(quotas={"Games": 1}))
    assert [n.kind for n in plan.notices] == ["quota_no_candidate"]
    assert plan.notices[0].data["reason"] == "clock_set_back"


def test_it_is_never_taken_all_the_same():
    """D63's choice: naming the reason does not make the container a candidate."""
    assert plan_eviction([view("a", until=2_000_000_000.0, idle_days=99.0)], G, Params()).actions == []


# ---- the daemon ---------------------------------------------------------------------------------------------------------
def tick(e, seconds=61):
    e.clock.advance(seconds=seconds)
    e.svc.tick(force_scan=True)
    e.svc.run_jobs()


def write(c, name="a.bin", data=b"edited while the date was wrong"):
    with open(os.path.join(c["path"], name), "wb") as fh:
        fh.write(data)


class World:
    def __init__(self, names=("g1",), ahead=40, full=True):
        self.e = e = new_env("sbn")
        self.pings = []
        e.svc.ctx.notifier = lambda kind, severity, message: self.pings.append((kind, severity, message))
        self.cs = [e.make("Games", n, {"a.bin": 3000, **{f"f{i}.bin": 100 for i in range(9)}}) for n in names]
        tick(e)
        e.clock.step(days=ahead)
        tick(e)
        tick(e)
        for i, c in enumerate(self.cs):
            write(c)
            tick(e, 3600)
        self.changed = {c["id"]: e.svc.ctx.row(c["id"])["last_change_seen"] for c in self.cs}
        e.clock.step(days=-ahead)
        tick(e)
        tick(e)
        for c in self.cs:
            e.svc.handle("sync", {"container": c["id"]})
        if full:
            e.space.extra = e.capacity

    def until(self, i=0):
        return self.changed[self.cs[i]["id"]] + self.e.cfg.activity.recent_change_minutes * 60

    def notices(self, kind="no_candidate"):
        return [{**n, "data": json.loads(n["data_json"] or "{}")} for n in self.e.svc.handle("notices", {})["notices"]
                if n["kind"] == kind]

    def told(self):
        return [m for k, _s, m in self.pings if k == "no_candidate"]

    def to(self, when):
        self.e.clock.advance(seconds=when - self.e.clock.now())


def test_the_daemon_names_reason_container_and_date():
    w = World()
    tick(w.e)
    [n] = w.notices()
    assert n["severity"] == "urgent" and n["data"]["reason"] == "clock_set_back"
    [c] = n["data"]["containers"]
    assert (c["id"], c["name"]) == (w.cs[0]["id"], "g1") and abs(c["until"] - w.until()) < 1
    assert f"g1 (until {stamp(w.until())})" in n["message"] and w.told() == [n["message"]]


def test_the_date_it_names_is_the_one_on_which_a_manual_offload_is_accepted():
    w = World(full=False)
    e, cid = w.e, w.cs[0]["id"]
    w.to(w.until() - 5)
    e.svc.tick()
    e.svc.run_jobs()
    with pytest.raises(Refused) as x:
        e.svc.handle("offload", {"container": cid, "force": True, "wait": 60})
    assert x.value.code == "active"
    w.to(w.until() + 5)
    e.svc.tick()
    e.svc.run_jobs()
    assert e.offload(cid)["state"] == "done"


def test_the_way_out_it_names_works():
    w = World(full=False)
    e, cid = w.e, w.cs[0]["id"]
    write(w.cs[0], "f1.bin", b"changed once")
    tick(e)
    e.svc.handle("sync", {"container": cid})
    e.clock.advance(seconds=e.cfg.activity.recent_change_minutes * 60 + 5)
    e.svc.tick()
    e.svc.run_jobs()
    assert e.offload(cid)["state"] == "done"


def test_the_daemon_names_several():
    w = World(names=("g1", "g2", "g3"))
    tick(w.e)
    [n] = w.notices()
    assert [c["name"] for c in n["data"]["containers"]] == ["g1", "g2", "g3"]
    assert all(f"{c['name']} (until {stamp(w.until(i))})" in n["message"] for i, c in enumerate(n["data"]["containers"]))


def test_it_does_not_repeat_every_tick():
    w = World()
    for _ in range(10):
        tick(w.e)
    assert len(w.notices()) == 1 and len(w.told()) == 1


def test_it_does_not_come_back_every_tick_after_it_was_read():
    w = World()
    tick(w.e)
    w.e.svc.handle("notices", {"ack": True})
    for _ in range(10):
        tick(w.e)
    assert w.notices() == [] and len(w.told()) == 1
    w.e.restart()                                            # nor after a restart of the daemon
    w.e.start()
    for _ in range(3):
        tick(w.e)
    assert w.notices() == []


def test_it_comes_back_when_another_container_is_blocked_too():
    w = World(names=("g1", "g2"))
    w.e.svc.handle("keep", {"container": w.cs[1]["id"]})
    tick(w.e)
    assert [c["name"] for c in w.notices()[0]["data"]["containers"]] == ["g1"]
    w.e.svc.handle("notices", {"ack": True})
    tick(w.e)
    assert w.notices() == []
    w.e.svc.handle("unkeep", {"container": w.cs[1]["id"]})
    tick(w.e)                                                # the marker is gone: an ordinary change, with today's date
    w.e.svc.db.update("containers", "id", w.cs[1]["id"], last_change_seen=w.changed[w.cs[1]["id"]])
    w.e.clock.advance(seconds=61)
    w.e.svc.tick()
    w.e.svc.run_jobs()
    assert [c["name"] for c in w.notices()[0]["data"]["containers"]] == ["g1", "g2"]


def test_an_unread_plain_notice_does_not_swallow_it():
    """The plain `no_candidate` was there first: the one that names the reason is a new one, and pops up."""
    w = World(full=False)
    w.e.svc.ctx.notice("no_candidate", "urgent", "the plain one")
    w.e.space.extra = w.e.capacity
    tick(w.e)
    [n] = w.notices()
    assert n["data"]["reason"] == "clock_set_back" and len(w.told()) == 2


@pytest.mark.parametrize("read", [False, True])
def test_it_goes_away_when_the_date_catches_up(read):
    w = World()
    tick(w.e)
    if read:
        w.e.svc.handle("notices", {"ack": True})
    w.to(w.until() - 30)                                     # still inside the last minutes: the reason is still the reason
    w.e.svc.tick(force_scan=True)
    w.e.svc.run_jobs()
    assert [n["data"].get("reason") for n in w.notices()] == ([] if read else ["clock_set_back"])
    w.to(w.until() + 30)
    w.e.svc.tick(force_scan=True)
    w.e.svc.run_jobs()
    assert [n for n in w.notices() if n["data"].get("reason") == "clock_set_back"] == []
    assert w.e.svc.db.get_meta("clock_set_back_noted") is None
    assert len(w.told()) == 1


def test_it_stays_until_the_last_of_several_is_free():
    w = World(names=("g1", "g2"))
    tick(w.e)
    w.to(w.until(0) + 30)
    w.e.svc.tick(force_scan=True)
    w.e.svc.run_jobs()
    assert [[c["name"] for c in n["data"]["containers"]] for n in w.notices() if n["data"].get("reason")] == [["g1", "g2"]]
    w.to(w.until(1) + 30)
    w.e.svc.tick(force_scan=True)
    w.e.svc.run_jobs()
    assert [n for n in w.notices() if n["data"].get("reason")] == []


def test_it_goes_away_offline_too():
    w = World()
    tick(w.e)
    w.e.fd.offline = True
    w.to(w.until() + 30)
    w.e.svc.tick(force_scan=True)
    assert w.notices() == []


def test_it_goes_away_when_a_new_change_ends_it():
    w = World()
    tick(w.e)
    write(w.cs[0], "note.txt", b"any change")
    tick(w.e)
    assert [n for n in w.notices() if n["data"].get("reason") == "clock_set_back"] == []


def test_an_ordinary_change_is_never_blamed_on_the_clock():
    e = new_env("sbn2")
    c = e.make("Games", "g1", {"a.bin": 3000})
    tick(e)
    write(c)
    e.space.extra = e.capacity
    for _ in range(3):
        tick(e)
    ns = [json.loads(n["data_json"] or "{}") for n in e.svc.handle("notices", {})["notices"] if n["kind"] == "no_candidate"]
    assert ns and not any("reason" in d for d in ns), ns


def test_a_set_back_that_is_too_small_to_be_one_is_not_blamed():
    """A correction of a minute (NTP) is not a set-back."""
    e = new_env("sbn3")
    c = e.make("Games", "g1", {"a.bin": 3000})
    tick(e)
    write(c)
    tick(e)
    e.clock.step(seconds=-60)
    e.space.extra = e.capacity
    e.svc.tick()
    e.svc.run_jobs()
    assert not any("set back" in n["message"] for n in e.svc.handle("notices", {})["notices"])
