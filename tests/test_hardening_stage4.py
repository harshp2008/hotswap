"""hardening-bundle, Stage 4: three behaviours that were analysed and left as they are (docs/reports/REPORT-hardening-bundle.md).

(a) after the clock is set back, a container changed "in the future" stays "recently changed" until the date catches up
    (D63, on the side of keeping): the cleaner finds no candidate and even a manual offload is refused;
(b) recovery marks a file DIRTY after an interrupted Drive replace only in an OPEN container, never inside a lock;
(c) when `history-restore` asks for `--version` after a database rebuilt from nothing (D69).

These tests say what happens today. Whoever changes one of the three on purpose changes its test.
"""
import hashlib
import os

import pytest

from hotswap.errors import Refused
from hotswap.lock import is_locked, lock_dir
from tests.test_integrity_faults import new_env

DAY = 86400


def md5(b: bytes) -> str:
    return hashlib.md5(b, usedforsecurity=False).hexdigest()


# ---- (a) the clock set back --------------------------------------------------------------------------------------------
def quiet_tick(e, seconds=61):
    e.clock.advance(seconds=seconds)
    e.svc.tick(force_scan=True)
    e.svc.run_jobs()


def full_area(e):
    e.space.extra = e.capacity


@pytest.mark.parametrize("ahead", [10, 40])
def test_a_after_the_date_is_corrected_a_container_changed_meanwhile_cannot_be_offloaded_until_the_date_catches_up(ahead):
    e = new_env("s4a")
    c = e.make("Games", "g1", {"a.bin": 3000})
    quiet_tick(e)
    e.clock.step(days=ahead)                               # the date goes wrong (ahead) ...
    quiet_tick(e)
    with open(os.path.join(c["path"], "a.bin"), "wb") as fh:
        fh.write(b"edited while the date was wrong")
    quiet_tick(e)
    e.clock.step(days=-ahead)                              # ... and is corrected
    for _ in range(3):
        quiet_tick(e)
    e.svc.handle("sync", {"container": c["id"], "force": True})
    e.clock.advance(minutes=60)                            # the quiet window (10 minutes here) is long over, truly
    e.svc.tick()
    e.svc.run_jobs()
    with pytest.raises(Refused) as x:                      # a manual offload is refused too, --force or not
        e.svc.handle("offload", {"container": c["id"], "force": True, "wait": 60})
    assert x.value.code == "active" and x.value.data["minutes_since_change"] < 0, x.value
    full_area(e)
    r = e.svc.handle("make-room", {"bytes": 10 ** 9, "absolute": False, "wait": 60})
    e.svc.run_jobs()
    plan = r["result"]
    assert not plan.get("actions"), plan
    assert "no_candidate" in plan["notices"], plan
    e.space.extra = 0                                      # (or the cleaner takes it by itself at the first tick after)
    # the date catches up with the edit: from then on it is an ordinary quiet window
    e.clock.advance(days=ahead)
    e.clock.advance(minutes=30)
    e.svc.tick()
    e.svc.run_jobs()
    assert e.offload(c["id"])["state"] == "done"


def test_a_a_new_change_after_the_correction_ends_it_at_once():
    """What the owner can do today: change any file of the container; the stamp is then the corrected time."""
    e = new_env("s4b")
    c = e.make("Games", "g1", {"a.bin": 3000})
    quiet_tick(e)
    e.clock.step(days=40)
    quiet_tick(e)
    with open(os.path.join(c["path"], "a.bin"), "wb") as fh:
        fh.write(b"edited while the date was wrong")
    quiet_tick(e)
    e.clock.step(days=-40)
    for _ in range(3):
        quiet_tick(e)
    with open(os.path.join(c["path"], "note.txt"), "wb") as fh:
        fh.write(b"any change")
    quiet_tick(e)
    e.sync(c["id"])
    assert e.offload(c["id"])["state"] == "done"


# ---- (b) DIRTY after an interrupted Drive replace: never inside a lock -------------------------------------------------
def open_replace_with_nothing_to_vouch(e, c):
    """a.bin: an open REPLACE, nothing live, and the history copy gone too."""
    st = e.svc.ctx.store
    _op, hrel = st.preserve(f"{e.svc.ctx.row(c['id'])['drive_path']}/a.bin", kind="REPLACE", container_id=c["id"])
    e.fd.delete_raw(f"{e.area_id}/{hrel}")


@pytest.mark.parametrize("lock", ["PARTIAL", "0000 by hand", "locked flag only"])
@pytest.mark.parametrize("live", ["nothing", "other bytes"])
def test_b_recovery_never_marks_dirty_inside_a_lock(lock, live):
    e = new_env("s4c")
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 3000})
    if lock == "PARTIAL":
        e.svc.offload_engine.offload(c["id"], ["b.bin"], who="user", reason="t", rules="t")
        assert is_locked(c["path"])
    open_replace_with_nothing_to_vouch(e, c)
    if live == "other bytes":
        e.fd.put_raw(f"{e.area_id}/{e.svc.ctx.row(c['id'])['drive_path']}/a.bin", b"x" * 3000)
    if lock == "0000 by hand":
        lock_dir(c["path"], 0o755)
    elif lock == "locked flag only":
        e.svc.db.update("containers", "id", c["id"], locked=1)
    e.svc.recovery.recover_remote()
    assert e.files(c["id"])["a.bin"] == "SYNCED"
    assert e.svc.db.scalar("SELECT COUNT(*) FROM remote_ops WHERE status='MOVED'", (), 0) == 1, "it waits"


@pytest.mark.parametrize("live", ["nothing", "other bytes"])
def test_b_in_an_open_container_it_is_dirty_and_the_sync_hashes_it_first(live):
    e = new_env("s4d")
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 3000})
    want = open(os.path.join(c["path"], "a.bin"), "rb").read()
    open_replace_with_nothing_to_vouch(e, c)
    k = f"{e.area_id}/{e.svc.ctx.row(c['id'])['drive_path']}/a.bin"
    if live == "other bytes":
        e.fd.put_raw(k, b"x" * 3000)
    e.svc.recovery.recover_remote()
    assert e.files(c["id"])["a.bin"] == "DIRTY"
    e.sync(c["id"])
    assert e.files(c["id"])["a.bin"] == "SYNCED" and e.fd.all_objects()[k] == md5(want)


# ---- (c) history-restore after a database rebuilt from nothing -----------------------------------------------------------
def put(e, c, data, name="a"):
    with open(os.path.join(c["path"], name), "wb") as fh:
        fh.write(data)
    e.svc.handle("scan", {})
    e.sync(c["id"])


def ask(e, c):
    """'picked' or the refusal's code."""
    try:
        e.svc.handle("history-restore", {"container": c["id"], "path": "a", "replace_local": True})
        return "picked"
    except Refused as x:
        return x.code


@pytest.mark.parametrize("before, after, outcome", [
    (1, 0, "picked"),              # only versions from before the rebuild
    (0, 1, "picked"),              # only versions from after it
    (1, 1, "version_order"),       # one of each, the old one with the higher counter
    (2, 1, "version_order"),
])
def test_c_it_asks_only_when_a_path_has_versions_from_both_sides_and_the_old_counter_is_higher(before, after, outcome):
    e = new_env("s4e")
    c = e.make("Games", "g1", {"a": b"V0" * 100, "z": b"z0"})
    for i in range(4):
        put(e, c, b"z%d" % (i + 1), "z")                   # the counter is shared by every path: it is at 4 or more
    for i in range(before):
        put(e, c, b"old%d" % i * 50)
    e.svc.db.set_meta("history_seq", 0)                    # what a database made from nothing starts with
    for i in range(after):
        put(e, c, b"new%d" % i * 50)
    assert ask(e, c) == outcome


def test_c_once_the_new_counter_has_passed_the_old_versions_it_no_longer_asks():
    e = new_env("s4f")
    c = e.make("Games", "g1", {"a": b"V0" * 100, "z": b"z0"})
    put(e, c, b"old" * 50)
    old = int(e.svc.db.get_meta("history_seq"))
    e.svc.db.set_meta("history_seq", 0)
    for i in range(old + 1):
        put(e, c, b"z%d" % (i + 1), "z")                   # other paths move the shared counter past the old version's
    put(e, c, b"new" * 50)
    assert ask(e, c) == "picked"
