"""The cleaner end to end on a small fake area: filling it past low_free_gb triggers eviction down to target_free_gb."""
import os

import pytest

from tests.harness.env import MB, Env


def mk(e, name, mb, idle):
    return e.make("Games", name, {"data.bin": mb * MB}, idle=idle)


def run_cleaner(e):
    e.clock.advance(120)
    e.svc.tick(force_scan=True)
    e.svc.run_jobs()
    e.svc.run_jobs()


@pytest.fixture
def e():
    env = Env(name="evf", capacity_mb=64)          # low 8 MB, target 16 MB, max_txn ~38 MB
    env.start()
    env.add_collection("Games")
    return env


def free(e):
    return e.svc.ctx.free_bytes()


def test_fill_past_low_triggers_eviction_to_target(e):
    for n, idle in (("g1", 70), ("g2", 60), ("g3", 50), ("g4", 40)):
        mk(e, n, 11, idle)
    assert free(e) < 64 * MB - 44 * MB + 1
    e.space.extra = 14 * MB                          # an installer eats the disk
    assert free(e) < 8 * MB, "precondition: below low_free_gb"
    run_cleaner(e)
    assert free(e) >= 16 * MB, f"free {free(e) / MB:.1f} MB < target 16 MB"
    st = {n: e.container(n)["state"] for n in ("g1", "g2", "g3", "g4")}
    assert st["g1"] in ("OFFLOADED", "PARTIAL"), st    # idle longest goes first (PARTIAL: only its tiny marker file is left)
    assert e.files("g1")["data.bin"] == "EVICTED"
    assert st["g4"] == "LOCAL", st                     # the most recently used one is left alone if it is not needed
    t = e.svc.db.one("SELECT * FROM txns WHERE kind='EVICT' ORDER BY id LIMIT 1")
    assert t["who"] == "auto" and t["reason"] and t["rules"]
    assert e.fd.violations == []


def test_nothing_idle_only_notifies(e):
    for n in ("g1", "g2"):
        mk(e, n, 20, 5)                                 # all used 5 days ago: below the 30-day threshold
    e.space.extra = 18 * MB
    run_cleaner(e)
    assert all(e.container(n)["state"] == "LOCAL" for n in ("g1", "g2"))
    assert any(n["kind"] in ("nothing_idle", "no_idle", "area_full") or "idle" in n["message"].lower()
               for n in e.svc.handle("notices", {})["notices"]), e.svc.handle("notices", {})


def test_pinned_and_active_are_never_chosen(e):
    for n, idle in (("g1", 90), ("g2", 80), ("g3", 70)):
        mk(e, n, 12, idle)
    e.svc.handle("keep", {"container": "g1"})
    c2 = e.svc.ctx.resolve("g2")
    e.handles.open(os.path.join(c2["path"], "data.bin"))
    e.space.extra = 22 * MB
    run_cleaner(e)
    assert e.container("g1")["state"] == "LOCAL" and e.container("g2")["state"] == "LOCAL"
    assert e.container("g3")["state"] in ("OFFLOADED", "PARTIAL")
    assert e.files("g3")["data.bin"] == "EVICTED"


def test_partial_first_rule(e):
    mk(e, "g1", 12, 80)
    mk(e, "g2", 12, 50)
    # g2 becomes PARTIAL by offloading only part of it: here, offload g2 fully then restore... instead use rule check via policy
    from hotswap.policy import CView, Params, plan_eviction
    views = [CView(id="a", name="a", collection="G", state="LOCAL", idle_days=90, evictable=(("f", 100),), active=False,
                   in_use=False, pinned=False, unverified=False, busy=False, disposable_bytes=0, local_bytes=100),
             CView(id="b", name="b", collection="G", state="PARTIAL", idle_days=40, evictable=(("f", 100),), active=False,
                   in_use=False, pinned=False, unverified=False, busy=False, disposable_bytes=0, local_bytes=100)]
    plan = plan_eviction(views, need_bytes=50, p=Params(idle_days=30, max_txn_bytes=10**9))
    assert plan.actions[0].container_id == "b"


def test_max_txn_cap_is_strict_and_asks_to_confirm():
    e = Env(name="cap2", capacity_mb=64, cfg={"eviction": {"max_txn_gb": 0.015}})      # ~15 MB per run
    e.start()
    e.add_collection("Games")
    for n, idle in (("g1", 70), ("g2", 60), ("g3", 50)):
        mk(e, n, 11, idle)
    e.space.extra = 28 * MB
    run_cleaner(e)
    moved = sum(1 for n in ("g1", "g2", "g3") if e.container(n)["state"] == "OFFLOADED")
    assert moved == 1, "a single run must stay under max_txn_gb"
    assert any("confirm" in n["message"].lower() or "max_txn" in n["message"].lower() or "limit" in n["message"].lower()
               for n in e.svc.handle("notices", {})["notices"]), e.svc.handle("notices", {})


def test_soft_quota_prefers_over_quota_collection():
    e = Env(name="qt", capacity_mb=64, cfg={"quotas": {"Big": 0.02}})        # Big may use ~20 MB
    e.start()
    e.add_collection("Big")
    e.add_collection("Small")
    e.make("Big", "b1", {"d": 14 * MB}, idle=35)
    e.make("Big", "b2", {"d": 14 * MB}, idle=35)
    e.make("Small", "s1", {"d": 14 * MB}, idle=90)
    e.space.extra = 12 * MB
    run_cleaner(e)
    states = {n: e.container(n)["state"] for n in ("b1", "b2", "s1")}
    assert states["b1"] != "LOCAL" or states["b2"] != "LOCAL", states      # the over-quota collection pays first
    assert states["s1"] == "LOCAL", states


def test_cleaner_does_nothing_when_offline_or_dry_run():
    e = Env(name="off2", capacity_mb=64)
    e.start()
    e.add_collection("Games")
    mk(e, "g1", 30, 90)
    e.space.extra = 30 * MB
    e.fd.offline = True
    run_cleaner(e)
    assert e.container("g1")["state"] == "LOCAL"
    d = Env(name="dry3", capacity_mb=64, live=False)
    d.start()
    d.add_collection("Games")
    mk(d, "g1", 30, 90)
    d.space.extra = 30 * MB
    run_cleaner(d)
    assert d.container("g1")["state"] == "LOCAL"
    assert d.svc.db.scalar("SELECT COUNT(*) FROM txns WHERE status='DRYRUN'", (), 0) >= 1, "dry-run records the plan it would run"
