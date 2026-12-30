"""Eviction policy: a PURE function. No I/O, no clock, no database. Input tables in, plan out.

Order (DESIGN.md "Eviction policy"):
  step 0  disposable folders first (no lock, no Drive copy needed)
  rule 1  never touch: idle < idle_days, active, pinned (.hotswap-keep), files not yet uploaded and verified
  rule 2  PARTIAL containers first, largest files first; several partial -> the one idle longest
  rule 3  otherwise start the container with the most evictable bytes; tie -> oldest last activity
          (next biggest only when the first runs out of evictable bytes)
  rule 4  nothing idle for idle_days -> delete nothing, notify with the oldest candidates
Collection soft quotas (DECISIONS D17): over-quota collections are preferred inside rules 2 and 3, and
`plan_quota` evicts idle containers of a collection that is over its quota.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .clockguard import stamp


@dataclass(frozen=True)
class CView:
    """What the policy knows about one container."""
    id: str
    name: str
    collection: str
    state: str                       # LOCAL | PARTIAL | OFFLOADED | RESTORING | ATTENTION (effective state)
    idle_days: float
    evictable: tuple = ()            # ((rel, size), ...) for SYNCED files only
    active: bool = False             # open handles, changed within settle window, git lock, txn running
    in_use: bool = False             # a process has its cwd / an open file / a mapping inside it
    pinned: bool = False
    unverified: bool = False         # holds files that are NEW / DIRTY (not proven on Drive)
    busy: bool = False               # a transaction or job is running on it
    disposable_bytes: int = 0
    local_bytes: int = 0
    min_idle_days: float | None = None   # per-container override; can only raise the global value
    set_back_until: float | None = None  # D75: "recently changed" until then, only because the clock was set back
    used: tuple | None = None            # B92: last touch and last launch, as they were when this was read

    @property
    def evictable_bytes(self) -> int:
        """Bytes that could be freed by evicting it."""
        return sum(s for _r, s in self.evictable)


@dataclass(frozen=True)
class Params:
    """The eviction settings the policy uses."""
    idle_days: float = 30
    max_txn_bytes: int = 25 << 30
    quotas: dict = field(default_factory=dict)   # collection -> quota bytes


@dataclass
class Action:
    """One thing a plan does to one container."""
    kind: str                        # "disposable" | "evict"
    container_id: str
    bytes: int
    rule: str                        # "step0" | "rule2" | "rule3"
    files: tuple = ()                # ((rel, size), ...) for kind == "evict"
    collection: str = ""
    complete: bool = False           # evict action takes every evictable file of the container
    used: tuple | None = None        # B92: CView.used; the one who carries it out looks whether it still is so


@dataclass
class Notice:
    """Something the user should be told about a plan."""
    kind: str    # nothing_idle | area_full_pinned | no_candidate | shortfall | confirm_large | quota_unsatisfied
    message: str
    data: dict = field(default_factory=dict)


@dataclass
class Plan:
    """What to delete or evict to free space, with notices."""
    need_bytes: int = 0
    actions: list = field(default_factory=list)
    notices: list = field(default_factory=list)
    skipped: list = field(default_factory=list)      # (container_id, reason)
    freed_bytes: int = 0
    shortfall_bytes: int = 0
    needs_confirmation: bool = False

    @property
    def evict_actions(self):
        """The actions that evict (not just delete disposables)."""
        return [a for a in self.actions if a.kind == "evict"]

    def container_ids(self) -> list:
        """The containers the plan touches, in order."""
        seen: list = []
        for a in self.actions:
            if a.container_id not in seen:
                seen.append(a.container_id)
        return seen


def threshold(c: CView, p: Params) -> float:
    """Days a container must be idle before it may be evicted."""
    return max(float(p.idle_days), float(c.min_idle_days or 0))


def ineligible_reason(c: CView, p: Params) -> str | None:
    """Rule 1 and state checks. None = eligible for eviction."""
    if c.busy:
        return "busy"
    if c.pinned:
        return "pinned"
    if c.state in ("OFFLOADED", "RESTORING", "ATTENTION"):
        return f"state_{c.state.lower()}"
    if c.active:
        return "active"
    if c.unverified:
        return "unverified"            # skipped whole; the next candidate is considered
    if c.idle_days < threshold(c, p):
        return "idle_lt_threshold"
    if not c.evictable:
        return "nothing_evictable"
    return None


def _oldest(cs, p: Params, n: int = 5) -> list:
    rows = [{"id": c.id, "name": c.name, "collection": c.collection, "bytes": c.evictable_bytes,
             "idle_days": round(c.idle_days, 2), "threshold": threshold(c, p)} for c in cs]
    rows.sort(key=lambda r: (-r["idle_days"], r["collection"], r["name"]))
    return rows[:n]


def plan_eviction(containers, need_bytes: int, p: Params, *, only_collection: str | None = None,
                  context: str = "space", disposables: bool = True) -> Plan:
    """Choose what to remove so that `need_bytes` become free. Deletes nothing itself."""
    cs = [c for c in containers if only_collection is None or c.collection == only_collection]
    plan = Plan(need_bytes=max(0, int(need_bytes)))
    if plan.need_bytes <= 0:
        return plan
    remaining = plan.need_bytes

    # ---- step 0: disposables ------------------------------------------------------------------------------
    if disposables:
        for c in sorted(cs, key=lambda c: (-c.disposable_bytes, c.collection, c.name)):
            if c.disposable_bytes <= 0:
                continue
            if c.pinned or c.in_use or c.busy:
                plan.skipped.append((c.id, "disposables_skipped_pinned_or_in_use"))
                continue
            plan.actions.append(Action("disposable", c.id, c.disposable_bytes, "step0", collection=c.collection, used=c.used))
            plan.freed_bytes += c.disposable_bytes
            remaining -= c.disposable_bytes
            if remaining <= 0:
                return plan

    # ---- rule 1: who may be touched at all -----------------------------------------------------------------
    elig = []
    for c in cs:
        why = ineligible_reason(c, p)
        if why is None:
            elig.append(c)
        else:
            plan.skipped.append((c.id, why))

    over = {col for col, q in p.quotas.items()
            if q is not None and sum(c.local_bytes for c in cs if c.collection == col) > q}

    def grp(c: CView) -> int:
        return 0 if c.collection in over else 1

    partial = sorted((c for c in elig if c.state == "PARTIAL"),
                     key=lambda c: (grp(c), -c.idle_days, c.collection, c.name))                       # rule 2
    fresh = sorted((c for c in elig if c.state == "LOCAL"),
                   key=lambda c: (grp(c), -c.evictable_bytes, -c.idle_days, c.collection, c.name))     # rule 3
    order = [(c, "rule2") for c in partial] + [(c, "rule3") for c in fresh]

    budget = p.max_txn_bytes
    for c, rule in order:
        if remaining <= 0:
            break
        if budget <= 0:
            plan.needs_confirmation = True
            break
        files = sorted(c.evictable, key=lambda f: (-f[1], f[0]))        # largest files first
        take, got, skipped_for_cap = [], 0, False
        for rel, size in files:
            if remaining - got <= 0:
                break
            if got + size > budget:                  # a transaction never plans more than the cap
                skipped_for_cap = True
                continue
            take.append((rel, size))
            got += size
        if not take:
            plan.needs_confirmation |= skipped_for_cap
            continue
        if remaining - got > 0 and skipped_for_cap:
            plan.needs_confirmation = True
        plan.actions.append(Action("evict", c.id, got, rule, files=tuple(take), collection=c.collection,
                                   complete=len(take) == len(files), used=c.used))
        plan.freed_bytes += got
        remaining -= got
        budget -= got

    if remaining > 0:
        plan.shortfall_bytes = remaining
    _notices(plan, cs, elig, p, remaining, context)
    return plan


def _set_back(cs) -> list:
    """D75: the containers only a clock set back keeps from being looked at, the one that is free again first."""
    return sorted((c for c in cs if c.set_back_until is not None and c.state in ("LOCAL", "PARTIAL")
                   and not (c.pinned or c.busy or c.in_use)), key=lambda c: (c.set_back_until, c.name))


def _notices(plan: Plan, cs, elig, p: Params, remaining: int, context: str) -> None:
    if plan.needs_confirmation:
        plan.notices.append(Notice(
            "confirm_large", f"{plan.need_bytes} bytes are needed but one transaction is capped at "
            f"{p.max_txn_bytes} bytes; confirm to free more", {"need": plan.need_bytes, "cap": p.max_txn_bytes}))
    if remaining <= 0:
        return
    idle_blocked = [c for c in cs if ineligible_reason(c, p) == "idle_lt_threshold"]
    local = [c for c in cs if c.state != "OFFLOADED" and c.local_bytes > 0]
    pre = "quota_" if context == "quota" else ""
    if not elig and idle_blocked:
        plan.notices.append(Notice(
            pre + "nothing_idle",
            f"free space needed ({remaining} bytes) but no container has been idle {p.idle_days:g} days; "
            "nothing was deleted", {"oldest": _oldest(idle_blocked, p), "needed": remaining}))
    elif not elig and local and all(c.pinned for c in local):
        plan.notices.append(Notice(
            pre + "area_full_pinned", "the area is full of pinned containers; nothing can be offloaded",
            {"pinned": [{"id": c.id, "name": c.name, "bytes": c.local_bytes} for c in local], "needed": remaining}))
    elif not elig and (late := _set_back(cs)):
        names = ", ".join(f"{c.name} (until {stamp(c.set_back_until)})" for c in late[:5])
        more = f" and {len(late) - 5} more" if len(late) > 5 else ""
        plan.notices.append(Notice(
            pre + "no_candidate", "no container can be offloaded: the clock was set back, so these still count as recently "
            f"changed: {names}{more}. After that the usual rules apply again ({p.idle_days:g} idle days). To "
            "offload one by hand sooner, change any file in it once",
            {"reason": "clock_set_back", "containers": [{"id": c.id, "name": c.name, "until": c.set_back_until} for c in late],
             "needed": remaining, "skipped": list(plan.skipped)}))
    elif not elig:
        plan.notices.append(Notice(
            pre + "no_candidate", "no container can be offloaded (all are pinned, active, unverified or already offloaded)",
            {"needed": remaining, "skipped": list(plan.skipped)}))
    else:
        plan.notices.append(Notice(
            pre + "shortfall", f"all eligible containers together free {plan.freed_bytes} bytes, "
            f"{remaining} more are needed", {"needed": remaining, "oldest_blocked": _oldest(idle_blocked, p)}))


def plan_quota(containers, p: Params) -> Plan:
    """Soft quota pass: for each collection above its quota evict idle containers of that collection only."""
    total = Plan()
    for col in sorted(p.quotas):
        q = p.quotas[col]
        cs = [c for c in containers if c.collection == col]
        local = sum(c.local_bytes for c in cs)
        if q is None or local <= q:
            continue
        sub = plan_eviction(containers, local - q, p, only_collection=col, context="quota", disposables=False)
        total.need_bytes += sub.need_bytes
        total.actions += sub.actions
        total.notices += sub.notices
        total.skipped += sub.skipped
        total.freed_bytes += sub.freed_bytes
        total.shortfall_bytes += sub.shortfall_bytes
        total.needs_confirmation |= sub.needs_confirmation
    return total


def pinned_warning(containers, area_bytes: int, warn_pct: float) -> Notice | None:
    """A notice when pinned containers take too much of the area."""
    pinned = sum(c.local_bytes for c in containers if c.pinned)
    if area_bytes > 0 and pinned * 100.0 / area_bytes > warn_pct:
        return Notice("pinned_warn", f"pinned containers use {pinned * 100.0 / area_bytes:.0f}% of the area "
                      f"(warning above {warn_pct:g}%)", {"pinned_bytes": pinned, "area_bytes": area_bytes})
    return None


def cleaner_need(free_bytes: int, low_bytes: int, target_bytes: int) -> int:
    """Bytes to free: 0 while free >= low; otherwise up to the target (free < low starts, target stops)."""
    return 0 if free_bytes >= low_bytes else max(0, target_bytes - free_bytes)
