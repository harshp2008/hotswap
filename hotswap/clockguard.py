"""What the daemon believes about the wall clock (Q4, D51, D58 to D62).

Idle time and the quiet window are measured with the wall clock, so a clock set ahead makes everything look unused.
At every tick, command and job the clock is compared with the last tick: CLOCK_BOOTTIME runs through suspend and cannot
be set, so on the same boot it says how much time really passed.

  - The wall clock ran further than that: the difference goes into `clock_ledger` and is taken off the age of every
    stamp made before the jump.
  - It was set back: that goes into the ledger too, with a minus sign. A correction thereby cancels the fault, and an
    RTC that lost its date and got it back cancels itself.
  - It cannot be told (after a reboot, or without CLOCK_BOOTTIME): nothing is subtracted and nothing is guessed.
    Automatic offloads stay paused until `hotswap resolve --action clock-ok`, or until the ticks have agreed with
    CLOCK_BOOTTIME for CONFIRM_S.

The ledger cuts the wall clock into stretches, one between each two steps. A stamp loses what was added after the
stretch it was written in. After a step back the same wall time can belong to two stretches; then the reading that makes
the stamp younger is taken.
Jumps of up to `activity.clock_jump_hours` are not looked at.

The Drive history purge and the delete grace measure ages here too, and wait in every pause (D63, D64).
"""
from __future__ import annotations

import time
from typing import NamedTuple

from .util import DAY

CONFIRM_S = DAY                    # consistent running time that ends an unconfirmed jump
CREDIT_S = 900.0                   # the most one gap between two ticks can count towards it (asleep is not observed)
BACK_S = 120.0                     # the wall clock reading itself going back by more than this pauses (as before)
LOOSE_S = 3600.0                   # how far the end of a stretch can be off when CLOCK_BOOTTIME cannot say
PENDING = "clock_unconfirmed"      # meta: {"old", "new", "ok_s"}
NOTED = "clock_removals_noted"     # meta: set once the current pause has said that Drive removals wait

PAUSED = ("the system clock jumped: the cleaner and automatic offloads are paused until the daemon has seen a sane clock "
          "(a few seconds). Offloading a container by hand still works.")
UNCONFIRMED = ("the daemon cannot tell whether the date is right: automatic offloads stay paused until you check the date "
               "and run `hotswap resolve --action clock-ok`, or until the clock has behaved for 24 hours of running. "
               "Offloading a container by hand still works.")
REMOVALS = ("the system clock jumped: the Drive history purge and the delete grace wait until the pause ends, so nothing "
            "is removed from Drive by age. `hotswap status` says what ends the pause.")


class Jump(NamedTuple):
    """A step of the wall clock seen between two ticks."""
    kind: str            # backwards | forward | unknown
    then: float          # wall clock at the last tick
    now: float
    amount: float        # seconds the wall clock moved beyond (or short of) the time that passed


def stamp(t: float) -> str:
    """A wall-clock time as local date and time, for messages."""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))


class ClockGuard:
    """Notices when the wall clock jumped, corrects idle times for it and holds automatic offloads when unsure."""
    def __init__(self, ctx):
        self.ctx = ctx
        self.hold = ""               # why the short pause is on: lifted by the next sane tick
        self._unticked = False       # a command or a job saw the jump: the next tick still pauses

    # ---- reading ---------------------------------------------------------------------------------------------------
    def _elapsed(self) -> float | None:
        """Seconds really passed since the reference, or None when that cannot be known."""
        db, clock = self.ctx.db, self.ctx.clock
        boot, before = clock.boottime(), db.get_meta("clock_last_boot", "") or ""
        bid = clock.boot_id()
        if boot is None or not before or not bid or db.get_meta("clock_boot_id", "") != bid or boot < float(before):
            return None
        return boot - float(before)

    def jump(self) -> Jump | None:
        """Compare the clock with the last tick's. Writes nothing."""
        now = self.ctx.clock.now()
        last = float(self.ctx.db.get_meta("clock_last", "0") or 0)
        if not last:
            return None
        limit = self.ctx.cfg.activity.clock_jump_hours * 3600
        passed = self._elapsed()
        if passed is not None:
            moved = (now - last) - passed
            if moved > limit:
                return Jump("forward", last, now, moved)
            if now < last - BACK_S or moved < -limit:
                return Jump("backwards", last, now, -moved)
            return None
        if now < last - BACK_S:
            return Jump("backwards", last, now, last - now)
        if now - last > limit:
            return Jump("unknown", last, now, now - last)
        return None

    def pending(self) -> dict | None:
        """The unclassified jump waiting for `resolve --action clock-ok`, or None."""
        return self.ctx.db.get_json(PENDING) or None

    @property
    def held(self) -> bool:
        """Are automatic offloads held because of the clock?"""
        return bool(self.hold or self.pending())

    def paused(self) -> bool:
        """Asked by every automatic job when it runs: the jump may be newer than the last look."""
        return self.held or self.jump() is not None

    def holds_removals(self) -> bool:
        """Asked by the history purge and the delete grace before anything on Drive is removed by age (D64). Ask after
        the ages were measured: a jump that came in between is then still seen. Says so once per pause."""
        if not self.paused():
            return False
        if not self.ctx.db.get_meta(NOTED):
            self.ctx.db.set_meta(NOTED, 1)
            self.ctx.notice("clock_removals", "info", REMOVALS)
        return True

    def _removals_resume(self) -> None:
        if self.ctx.db.get_meta(NOTED):
            self.ctx.db.set_meta(NOTED, None)
            self.ctx.clear_notice("clock_removals")

    def why(self) -> str:
        """The message for a status warning or a refusal."""
        if self.pending():
            return UNCONFIRMED
        return f"{self.hold}: {PAUSED.split(': ', 1)[1]}" if self.hold else PAUSED

    def offset(self, at: float) -> float:
        """Seconds to take off the age of a stamp: what the clock gained, other than by time passing, after the stretch
        the stamp was written in. Never negative: a clock that is behind only makes things look recently used."""
        rows = self.ctx.db.q("SELECT counted, before_hi, after_lo FROM clock_ledger ORDER BY id")
        if not rows:
            return 0.0
        gained, lo = [0.0], [float("-inf")]
        for r in rows:
            gained.append(gained[-1] + r["counted"])
            lo.append(r["after_lo"])
        hi = [r["before_hi"] for r in rows] + [float("inf")]
        could = [g for g, a, b in zip(gained, lo, hi) if a <= at <= b] or [g for g, a in zip(gained, lo) if a <= at]
        # B77: the ends of a stretch are not exact. A step under the limit is not entered, so the clock can have shown
        # dates that far outside them (and a history name keeps whole seconds only). Those stretches may be it too.
        loose = self.ctx.cfg.activity.clock_jump_hours * 3600
        could += [g for g, a, b in zip(gained, lo, hi) if a - loose <= at <= b + loose]
        return max(0.0, gained[-1] - min(could, default=0.0))

    def age(self, at: float) -> float:
        """How long ago `at` was, in time that passed."""
        return self.ctx.clock.now() - at - self.offset(at)

    # ---- looking ---------------------------------------------------------------------------------------------------
    def observe(self, *, tick: bool) -> None:
        """Record what happened to the clock. Ticks also move the reference, lift the short pause and count the time
        towards confirming an unconfirmed jump; commands and jobs only write when they find a jump."""
        ctx = self.ctx
        if not tick and self.jump() is None:
            return
        notes: list = []
        with ctx.db.tx():                                  # one commit: a jump is never recorded twice, or half
            jump = self.jump()
            if jump is None and not tick:
                return                                         # another thread recorded it meanwhile
            now = ctx.clock.now()
            last = float(ctx.db.get_meta("clock_last", "0") or 0)
            passed = self._elapsed()
            pend = self.pending()
            if jump is None:
                if pend:
                    gap = passed if passed is not None else now - last
                    pend["ok_s"] += min(max(0.0, gap), CREDIT_S)
                    if pend["ok_s"] >= CONFIRM_S:
                        ctx.db.set_meta(PENDING, None)
                        ctx.oplog.record("auto", "touch", "clock accepted: it has behaved for 24 hours since the jump")
                        notes.append(("clear", "clock_forward"))
                    else:
                        ctx.db.set_json(PENDING, pend)
            else:
                self._record(jump, pend, notes)
                self._unticked = not tick
            boot = ctx.clock.boottime()
            ctx.db.set_meta("clock_last", now)
            ctx.db.set_meta("clock_last_boot", "" if boot is None else boot)
            ctx.db.set_meta("clock_boot_id", ctx.clock.boot_id())
        if jump is None:
            if self.hold and self._unticked:
                self._unticked = False
            elif self.hold:
                self.hold = ""
                notes.append(("clear", "clock_backwards"))      # "clock_forward" stays until it has been read
            elif tick and last and now - last > 2 * DAY and not pend:
                ctx.oplog.record("auto", "touch", f"clock moved forward by {(now - last) / DAY:.1f} days (suspend)")
        for note in notes:                                     # outside the transaction: a notifier may be slow
            if note[0] == "clear":
                ctx.clear_notice(note[1])
            else:
                kind, severity, message = note
                ctx.clear_notice(kind)
                ctx.notice(kind, severity, message)
        if tick and not self.held:
            self._removals_resume()

    def _record(self, jump: Jump, pend: dict | None, notes: list) -> None:
        ctx = self.ctx
        old, new = stamp(jump.then), stamp(jump.now)
        passed = self._elapsed()
        # the latest the old clock can have shown, and the earliest the new one can have (generous both ways is safe)
        before_hi = jump.then + (LOOSE_S if passed is None else passed)
        after_lo = jump.now - (max(ctx.clock.boottime() or 0.0, LOOSE_S) if passed is None else passed)

        def enter(amount: float, counted: float, unused: float, reason: str) -> None:
            ctx.db.exec("INSERT INTO clock_ledger(detected_at,old_time,new_time,amount,counted,open,before_hi,after_lo,"
                        "reason) VALUES(?,?,?,?,?,?,?,?,?)", (jump.now, jump.then, jump.now, amount, counted, unused,
                                                              before_hi, after_lo, reason))

        if pend:
            pend["ok_s"] = 0.0                                 # the clock did not behave: the day starts again
        if jump.kind == "forward":
            self.hold = "the system clock jumped forward"
            enter(jump.amount, jump.amount, jump.amount, "forward jump that CLOCK_BOOTTIME did not see")
            what = f"{jump.amount / DAY:.1f} days"
            ctx.oplog.record("auto", "touch", f"{self.hold}: from {old} to {new}; {what} not counted as idle time")
            notes.append(("clock_forward", "urgent", f"the system clock jumped forward from {old} to {new} without that "
                          f"time having passed. The {what} are not counted as idle time. If the new date is the right "
                          "one, nothing needs doing: folders only look more recently used than they are."
                          + (f" An earlier jump is still unconfirmed, and {UNCONFIRMED}" if pend else "")))
        elif jump.kind == "unknown":
            self.hold = "the system clock is far ahead of the last check"
            enter(jump.amount, 0.0, jump.amount, "forward jump that could not be classified: not subtracted")
            pend = {"old": jump.then, "new": jump.now, "ok_s": 0.0}
            ctx.oplog.record("auto", "touch", f"{self.hold}: from {old} to {new} (cannot tell a wrong clock from real "
                             "time; automatic offloads paused)")
            notes.append(("clock_forward", "urgent", f"the system clock went from {old} to {new} across a reboot (or "
                          f"without CLOCK_BOOTTIME). {UNCONFIRMED[0].upper()}{UNCONFIRMED[1:]}"))
        else:
            self.hold = "the system clock moved backwards"
            undone = self._cancel(jump.amount, enter)
            ctx.oplog.record("auto", "touch", f"{self.hold}: from {old} to {new}"
                             + (f"; {undone / DAY:.1f} recorded days cancelled" if undone else ""))
            notes.append(("clock_backwards", "urgent", "the system clock moved backwards: the cleaner is paused until it "
                          "has run once with a sane clock"))
        if pend:
            ctx.db.set_json(PENDING, pend)

    def _cancel(self, back: float, enter) -> float:
        """Enter a step back. It undoes the newest jumps first; what it takes back from a jump that was never
        subtracted (unclassified, confirmed or not) must not cancel an older one that was. A step under the jump limit
        is left out: folders then only look more recently used. Returns the recorded days it cancelled."""
        db = self.ctx.db
        if back < self.ctx.cfg.activity.clock_jump_hours * 3600:
            return 0.0
        left, never_counted, cancelled = back, 0.0, 0.0
        for r in db.q("SELECT id, open, counted FROM clock_ledger WHERE open > 0 ORDER BY id DESC"):
            take = min(left, r["open"])
            rest = r["open"] - take
            db.exec("UPDATE clock_ledger SET open=? WHERE id=?", (rest if rest >= BACK_S else 0.0, r["id"]))
            if r["counted"] > 0:
                cancelled += take
            else:
                never_counted += take
            left -= take
            if left <= 0:
                break
        enter(-back, -(back - never_counted), 0.0, "clock set back")
        return cancelled

    # ---- the user --------------------------------------------------------------------------------------------------
    def confirm(self, who: str) -> dict | None:
        """The user says the date is right. Nothing is subtracted for the jump. None: there was nothing to confirm."""
        ctx = self.ctx
        pend = self.pending()
        if not pend:
            return None
        with ctx.db.tx():
            ctx.db.set_meta(PENDING, None)
            ctx.oplog.record(who, "resolve", f"clock confirmed by the user: {stamp(ctx.clock.now())} is right (it had gone "
                             f"from {stamp(pend['old'])} to {stamp(pend['new'])})")
        self.hold = ""
        ctx.clear_notice("clock_forward")
        self._removals_resume()
        return {"confirmed": True, "from": pend["old"], "to": pend["new"]}
