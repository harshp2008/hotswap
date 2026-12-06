"""Phase 2: the eviction policy as a pure function. Tables in, plan out."""
import itertools
import random

import pytest

from hotswap.policy import (CView, Params, cleaner_need, pinned_warning, plan_eviction, plan_quota)

G = 1 << 30
P = Params(idle_days=30, max_txn_bytes=25 * G)


def files(total_gb: float, n: int = 4, prefix="f"):
    """n files that add up to total_gb, sizes distinct and decreasing: largest first = f0."""
    total = int(total_gb * G)
    weights = list(range(n, 0, -1))
    ws = sum(weights)
    sizes = [total * w // ws for w in weights]
    sizes[0] += total - sum(sizes)
    return tuple((f"{prefix}{i}", s) for i, s in enumerate(sizes))


def cv(name, gb, idle, state="LOCAL", **kw):
    ev = kw.pop("evictable", None)
    ev = files(gb, kw.pop("n", 4)) if ev is None else ev
    return CView(id=name, name=name, collection=kw.pop("collection", "Games"), state=state, idle_days=idle,
                 evictable=ev, local_bytes=kw.pop("local_bytes", sum(s for _r, s in ev)), **kw)


def example():
    return [cv("Metro Last Light Redux", 20, 40), cv("Uscreen Pro", 3, 60),
            cv("Watch Dogs 2", 50, 20), cv("spawn-at", 1, 60)]


# ---- worked example, row by row -----------------------------------------------------------------------------

def test_example_row_watch_dogs_is_never_touched_idle_20_days():
    plan = plan_eviction(example(), 2 * G, P)
    assert "Watch Dogs 2" not in plan.container_ids()
    assert ("Watch Dogs 2", "idle_lt_threshold") in plan.skipped


def test_example_row_metro_is_chosen_biggest_idle_container():
    plan = plan_eviction(example(), 2 * G, P)
    assert plan.container_ids() == ["Metro Last Light Redux"]
    a = plan.evict_actions[0]
    assert a.rule == "rule3"


def test_example_row_metro_largest_files_removed_until_enough_other_containers_untouched():
    plan = plan_eviction(example(), 2 * G, P)
    a = plan.evict_actions[0]
    sizes = [s for _r, s in a.files]
    assert sizes == sorted(sizes, reverse=True)            # largest first
    assert a.bytes >= 2 * G                                 # enough...
    assert a.bytes - sizes[-1] < 2 * G                      # ...and no more files than needed
    assert a.files[0][0] == "f0"
    assert not a.complete                                    # Metro is left PARTIAL, not emptied
    assert "Uscreen Pro" not in plan.container_ids() and "spawn-at" not in plan.container_ids()


def test_example_row_next_shortage_continues_with_partial_metro_rule2():
    cs = example()
    first = plan_eviction(cs, 2 * G, P).evict_actions[0]
    taken = {r for r, _s in first.files}
    metro = cs[0]
    left = tuple(f for f in metro.evictable if f[0] not in taken)
    cs2 = [cv("Metro Last Light Redux", 0, 40, state="PARTIAL", evictable=left, local_bytes=sum(s for _r, s in left))] + cs[1:]
    plan = plan_eviction(cs2, 2 * G, P)
    assert plan.container_ids()[0] == "Metro Last Light Redux"
    assert plan.evict_actions[0].rule == "rule2"


def test_example_row_until_metro_is_empty_then_next_container():
    cs = [cv("Metro", 3, 40, state="PARTIAL"), cv("Uscreen Pro", 3, 60), cv("spawn-at", 1, 60)]
    plan = plan_eviction(cs, 5 * G, P)
    assert plan.container_ids() == ["Metro", "Uscreen Pro"]       # Metro emptied first, then the next biggest
    assert plan.evict_actions[0].complete is True
    assert plan.shortfall_bytes == 0


def test_example_uscreen_pro_and_spawn_at_untouched_when_metro_suffices():
    plan = plan_eviction(example(), 19 * G, P)
    assert plan.container_ids() == ["Metro Last Light Redux"]


# ---- rule 1 -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("kw,reason", [
    ({"idle": 29.9}, "idle_lt_threshold"),
    ({"active": True}, "active"),
    ({"pinned": True}, "pinned"),
    ({"unverified": True}, "unverified"),
    ({"busy": True}, "busy"),
    ({"state": "ATTENTION"}, "state_attention"),
    ({"state": "OFFLOADED"}, "state_offloaded"),
    ({"state": "RESTORING"}, "state_restoring"),
])
def test_rule1_never_touch(kw, reason):
    idle = kw.pop("idle", 90)
    state = kw.pop("state", "LOCAL")
    c = cv("x", 5, idle, state=state, **kw)
    plan = plan_eviction([c], 1 * G, P)
    assert plan.evict_actions == []
    assert ("x", reason) in plan.skipped


def test_idle_exactly_at_threshold_is_eligible():
    plan = plan_eviction([cv("x", 5, 30.0)], 1 * G, P)
    assert plan.container_ids() == ["x"]


def test_per_container_idle_override_can_only_make_it_safer():
    c = cv("x", 5, 45, min_idle_days=60)
    assert plan_eviction([c], 1 * G, P).evict_actions == []
    c2 = cv("y", 5, 45, min_idle_days=10)               # a lower value is ignored: global 30 is the floor
    assert plan_eviction([c2], 1 * G, P).container_ids() == ["y"]
    c3 = cv("z", 5, 20, min_idle_days=10)
    assert plan_eviction([c3], 1 * G, P).evict_actions == []


def test_edge_unverified_container_skipped_whole_next_candidate_considered():
    big_unverified = cv("big", 30, 90, unverified=True)
    small_ok = cv("small", 5, 40)
    plan = plan_eviction([big_unverified, small_ok], 2 * G, P)
    assert plan.container_ids() == ["small"]
    assert ("big", "unverified") in plan.skipped


# ---- rule 2 -------------------------------------------------------------------------------------------------

def test_rule2_partial_goes_before_a_bigger_fresh_container():
    cs = [cv("fresh", 40, 90), cv("part", 2, 35, state="PARTIAL")]
    plan = plan_eviction(cs, 1 * G, P)
    assert plan.container_ids() == ["part"]


def test_rule2_several_partial_longest_idle_first():
    cs = [cv("a", 5, 40, state="PARTIAL"), cv("b", 5, 80, state="PARTIAL"), cv("c", 5, 60, state="PARTIAL")]
    plan = plan_eviction(cs, 8 * G, P)
    assert plan.container_ids() == ["b", "c"]


def test_rule2_eats_largest_files_first():
    ev = (("small", 1 * G), ("huge", 9 * G), ("mid", 4 * G))
    plan = plan_eviction([cv("p", 0, 50, state="PARTIAL", evictable=ev)], 8 * G, P)
    assert [r for r, _s in plan.evict_actions[0].files] == ["huge"]


# ---- rule 3 + ties ------------------------------------------------------------------------------------------

def test_rule3_most_evictable_bytes_wins():
    cs = [cv("a", 3, 90), cv("b", 9, 40), cv("c", 6, 70)]
    assert plan_eviction(cs, 1 * G, P).container_ids() == ["b"]


def test_rule3_tie_on_bytes_broken_by_oldest_last_activity():
    cs = [cv("young", 6, 35), cv("old", 6, 80), cv("mid", 6, 50)]
    assert plan_eviction(cs, 1 * G, P).container_ids() == ["old"]


def test_rule3_full_tie_is_deterministic_by_name():
    cs = [cv("b", 6, 50), cv("a", 6, 50)]
    assert plan_eviction(cs, 1 * G, P).container_ids() == ["a"]
    assert plan_eviction(cs[::-1], 1 * G, P).container_ids() == ["a"]


def test_rule3_next_biggest_only_when_first_runs_out():
    cs = [cv("a", 4, 90), cv("b", 3, 90), cv("c", 1, 90)]
    plan = plan_eviction(cs, 6 * G, P)
    assert plan.container_ids() == ["a", "b"]
    assert plan.evict_actions[0].complete is True


def test_fewest_containers_touched():
    cs = [cv("a", 10, 90), cv("b", 10, 91), cv("c", 10, 92)]
    assert len(plan_eviction(cs, 9 * G, P).container_ids()) == 1


def test_may_free_more_than_needed():
    ev = (("one", 10 * G),)
    plan = plan_eviction([cv("x", 0, 60, evictable=ev)], 1 * G, P)
    assert plan.freed_bytes == 10 * G


def test_policy_is_order_independent_property():
    rnd = random.Random(7)
    for _ in range(40):
        cs = [cv(f"c{i}", rnd.choice([1, 2, 3, 5]), rnd.choice([10, 31, 45, 60]),
                 state=rnd.choice(["LOCAL", "LOCAL", "PARTIAL"]), pinned=rnd.random() < .15,
                 active=rnd.random() < .1, unverified=rnd.random() < .1) for i in range(6)]
        need = rnd.choice([1, 3, 7]) * G
        base = plan_eviction(cs, need, P)
        for perm in itertools.islice(itertools.permutations(cs), 5):
            other = plan_eviction(list(perm), need, P)
            assert other.container_ids() == base.container_ids()
            assert [(a.container_id, a.files) for a in other.actions] == [(a.container_id, a.files) for a in base.actions]


def test_pure_inputs_not_modified_and_repeatable():
    cs = example()
    snap = list(cs)
    a = plan_eviction(cs, 2 * G, P)
    b = plan_eviction(cs, 2 * G, P)
    assert cs == snap
    assert [x.files for x in a.actions] == [x.files for x in b.actions]


# ---- rule 4 and notices ----------------------------------------------------------------------------------------

def test_rule4_nothing_idle_30_days_deletes_nothing_and_notifies_oldest():
    cs = [cv("a", 10, 5), cv("b", 20, 12), cv("c", 7, 29), cv("d", 3, 2), cv("e", 1, 20), cv("f", 1, 1)]
    plan = plan_eviction(cs, 4 * G, P)
    assert plan.actions == []
    n = plan.notices[0]
    assert n.kind == "nothing_idle"
    assert [r["name"] for r in n.data["oldest"]] == ["c", "e", "b", "a", "d"]       # oldest first, at most 5
    assert plan.shortfall_bytes == 4 * G


def test_edge_no_candidate_empty_list():
    plan = plan_eviction([], 1 * G, P)
    assert plan.actions == [] and plan.notices[0].kind == "no_candidate"


def test_edge_only_offloaded_containers_no_candidate():
    plan = plan_eviction([cv("a", 5, 99, state="OFFLOADED", local_bytes=0)], 1 * G, P)
    assert plan.notices[0].kind == "no_candidate"


def test_edge_area_full_of_pinned_containers_notifies():
    cs = [cv("a", 30, 99, pinned=True), cv("b", 40, 99, pinned=True)]
    plan = plan_eviction(cs, 5 * G, P)
    assert plan.actions == []
    assert plan.notices[0].kind == "area_full_pinned"
    assert {x["name"] for x in plan.notices[0].data["pinned"]} == {"a", "b"}


def test_pinned_never_evicted_even_when_other_fresh_ones_exist():
    cs = [cv("pin", 50, 99, pinned=True), cv("young", 5, 3)]
    plan = plan_eviction(cs, 1 * G, P)
    assert plan.actions == [] and plan.notices[0].kind == "nothing_idle"


def test_shortfall_when_all_eligible_together_are_not_enough():
    plan = plan_eviction([cv("a", 2, 60), cv("b", 1, 60)], 10 * G, P)
    assert plan.container_ids() == ["a", "b"]
    assert plan.shortfall_bytes == 7 * G
    assert plan.notices[-1].kind == "shortfall"


def test_need_zero_or_negative_is_empty_plan():
    for n in (0, -5):
        plan = plan_eviction(example(), n, P)
        assert plan.actions == [] and plan.notices == []


def test_max_txn_cap_needs_confirmation():
    cs = [cv("a", 30, 90), cv("b", 30, 91)]
    plan = plan_eviction(cs, 40 * G, Params(idle_days=30, max_txn_bytes=25 * G))
    assert plan.freed_bytes <= 25 * G            # strict: never plans more than the cap
    assert plan.needs_confirmation is True
    assert any(n.kind == "confirm_large" for n in plan.notices)


# ---- step 0 --------------------------------------------------------------------------------------------------

def test_step0_disposables_go_first_even_for_young_containers_and_nothing_else_is_touched():
    cs = [cv("young", 10, 2, disposable_bytes=6 * G), cv("old", 20, 90)]
    plan = plan_eviction(cs, 5 * G, P)
    assert [(a.kind, a.container_id) for a in plan.actions] == [("disposable", "young")]
    assert plan.actions[0].rule == "step0"


def test_step0_not_enough_then_continues_with_rules():
    cs = [cv("young", 10, 2, disposable_bytes=1 * G), cv("old", 20, 90)]
    plan = plan_eviction(cs, 5 * G, P)
    assert [(a.kind, a.container_id) for a in plan.actions] == [("disposable", "young"), ("evict", "old")]


def test_step0_skips_pinned_and_in_use():
    cs = [cv("pin", 5, 90, pinned=True, disposable_bytes=9 * G), cv("busy", 5, 90, in_use=True, disposable_bytes=9 * G)]
    plan = plan_eviction(cs, 5 * G, P)
    assert all(a.kind != "disposable" for a in plan.actions)
    assert ("pin", "disposables_skipped_pinned_or_in_use") in plan.skipped


# ---- quotas (soft) ----------------------------------------------------------------------------------------------

def test_quota_pass_evicts_idle_container_of_the_over_quota_collection_only():
    cs = [cv("g1", 30, 60, collection="Games"), cv("g2", 30, 50, collection="Games"),
          cv("p1", 30, 90, collection="Projects")]
    plan = plan_quota(cs, Params(idle_days=30, quotas={"Games": 50 * G}))
    assert plan.container_ids() == ["g1"]          # 60 GB local, 50 allowed: free at least 10 GB from Games
    assert plan.freed_bytes >= 10 * G


def test_quota_not_exceeded_means_nothing_to_do():
    cs = [cv("g1", 30, 60, collection="Games")]
    assert plan_quota(cs, Params(quotas={"Games": 50 * G})).actions == []


def test_quota_never_evicts_pinned_or_young_notifies_instead():
    cs = [cv("g1", 40, 60, collection="Games", pinned=True), cv("g2", 20, 3, collection="Games")]
    plan = plan_quota(cs, Params(idle_days=30, quotas={"Games": 50 * G}))
    assert plan.actions == []
    assert plan.notices[0].kind.startswith("quota_")


def test_over_quota_collection_preferred_in_space_eviction():
    cs = [cv("g", 20, 40, collection="Games"), cv("p", 25, 40, collection="Projects")]
    q = Params(idle_days=30, quotas={"Games": 10 * G})
    assert plan_eviction(cs, 1 * G, q).container_ids() == ["g"]       # p is bigger, but Games is over quota
    assert plan_eviction(cs, 1 * G, P).container_ids() == ["p"]       # without quotas the bigger one goes


# ---- pinned warning and cleaner hysteresis -----------------------------------------------------------------------

def test_pinned_warn_pct():
    cs = [cv("a", 50, 1, pinned=True), cv("b", 10, 1)]
    assert pinned_warning(cs, 100 * G, 60) is None
    assert pinned_warning(cs, 80 * G, 60).kind == "pinned_warn"


def test_cleaner_need_low_starts_target_stops():
    low, target = 6 * G, 12 * G
    assert cleaner_need(7 * G, low, target) == 0              # above low: nothing
    assert cleaner_need(6 * G, low, target) == 0              # exactly at low: not below
    assert cleaner_need(5 * G, low, target) == 7 * G          # below low: free up to target
    assert cleaner_need(0, low, target) == 12 * G
