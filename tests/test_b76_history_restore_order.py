"""B76: `history-restore` without `--version` (or with `--at`) after a date that was wrong.

A history version's folder name starts with the wall-clock time of the move, then the database's counter. A version
moved out while the date was ahead sorts after every one moved out once the date was corrected, so "the newest" by name
was an older version. Now, when the names of a path's versions do not sort in the order they were written (the
counter), `history-restore` does not guess: it refuses and lists them in the order they were written; `--version` picks
one (D69). Nothing is moved or copied before that refusal.
"""
import os

import pytest

from hotswap.errors import Refused
from tests.harness.env import Env


def put(e, c, data):
    with open(os.path.join(c["path"], "a"), "wb") as fh:
        fh.write(data)
    e.svc.handle("scan", {})
    e.sync("g1")


def versions_written_under_a_wrong_date():
    e = Env(name="b76")
    e.start()
    e.add_collection("Games")
    c = e.make("Games", "g1", {"a": b"V1" * 1000})
    put(e, c, b"V2" * 1000)                       # V1 moves to history
    e.clock.step(days=10)                          # the date is wrong (ahead)
    put(e, c, b"V3" * 1000)                       # V2 moves to history, its name 10 days ahead
    e.clock.step(days=-10)                         # corrected
    e.clock.advance(minutes=30)
    put(e, c, b"V4" * 1000)                       # V3 moves to history: the newest version
    return e, c


def drive_bytes(e, c):
    d = e.svc.ctx.resolve(c["id"])["drive_path"]
    return e.fd.peek(f"{e.area_id}/{d}/a")


def test_without_version_it_never_offers_an_older_version():
    e, c = versions_written_under_a_wrong_date()
    before = dict(e.fd.all_objects())
    try:
        r = e.svc.handle("history-restore", {"container": "g1", "path": "a", "replace_local": True})
    except Refused as x:
        assert x.code == "version_order", x
        listed = [v["version"] for v in x.data["versions"]]
        assert len(listed) == 3 and [int(v.rsplit("-", 1)[1]) for v in listed] == sorted(
            int(v.rsplit("-", 1)[1]) for v in listed), listed
        assert e.fd.all_objects() == before, "nothing is moved or copied before the refusal"
        assert drive_bytes(e, c) == b"V4" * 1000
        return
    assert drive_bytes(e, c) == b"V3" * 1000, f"history-restore offered an older version: {r}"


def test_with_at_it_never_picks_by_a_wrong_name():
    e, c = versions_written_under_a_wrong_date()
    vs = e.svc.handle("history-list", {"container": "g1", "path": "a"})["versions"]
    with pytest.raises(Refused) as x:
        e.svc.handle("history-restore", {"container": "g1", "path": "a", "replace_local": True, "at": min(v["ts"] for v in vs) + 1})
    assert x.value.code == "version_order"


def test_an_explicit_version_still_works_and_moves_the_current_copy_to_history_first():
    e, c = versions_written_under_a_wrong_date()
    vs = e.svc.handle("history-list", {"container": "g1", "path": "a"})["versions"]
    newest = max(vs, key=lambda v: int(v["version"].rsplit("-", 1)[1]))
    e.svc.handle("history-restore", {"container": "g1", "path": "a", "replace_local": True, "version": newest["version"]})
    assert drive_bytes(e, c) == b"V3" * 1000
    after = e.svc.handle("history-list", {"container": "g1", "path": "a"})["versions"]
    assert len(after) == 4 and e.fd.violations == []


def test_with_a_right_date_nothing_changes():
    e = Env(name="b76ok")
    e.start()
    e.add_collection("Games")
    c = e.make("Games", "g1", {"a": b"V1" * 1000})
    put(e, c, b"V2" * 1000)
    e.clock.advance(minutes=30)
    put(e, c, b"V3" * 1000)
    e.svc.handle("history-restore", {"container": "g1", "path": "a", "replace_local": True})
    assert drive_bytes(e, c) == b"V2" * 1000
