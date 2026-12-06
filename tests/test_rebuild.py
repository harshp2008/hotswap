"""`rebuild`: DB lost, area + Drive survive. Markers (local) and manifests on Drive (offloaded) bring the catalog back."""
import os

import pytest

from hotswap.errors import HotswapError
from tests.harness.env import MB, Env


def code(fn, *a, **k):
    try:
        fn(*a, **k)
    except HotswapError as x:
        return x.code
    return None


def build_world():
    e = Env(name="rbd")
    e.start()
    e.add_collection("Games")
    e.add_collection("Projects")
    c1 = e.make("Games", "local1", {"a": 100_000, "s/b": 50_000})
    c2 = e.make("Games", "off1", {"a": 200_000, "s/b": 50_000})
    c3 = e.make("Projects", "pinned1", {"x": 70_000})
    e.svc.handle("keep", {"container": "pinned1"})
    e.offload("off1")
    return e, c1, c2, c3


def test_rebuild_restores_catalog_and_everything_still_works():
    e, c1, c2, c3 = build_world()
    before = {n: e.snapshot_tree(p["path"]) for n, p in (("local1", c1), ("pinned1", c3))}
    e.lose_database()
    e.svc.start()
    assert e.svc.handle("list", {})["containers"] == []
    dry = e.svc.handle("rebuild", {"dry": True})
    assert e.svc.handle("list", {})["containers"] == [], "a dry rebuild must not write"
    assert dry["apply"] is False
    rep = e.svc.handle("rebuild", {})
    names = {c["name"]: c for c in e.svc.handle("list", {})["containers"]}
    assert set(names) == {"local1", "off1", "pinned1"}, names
    assert names["off1"]["state"] == "OFFLOADED" and names["off1"]["locked"]
    assert names["local1"]["state"] == "LOCAL"
    assert names["pinned1"]["pinned"], "the pin lives in the marker and survives a rebuild"
    # local trees untouched
    assert e.snapshot_tree(c1["path"]) == before["local1"]
    assert e.snapshot_tree(c3["path"]) == before["pinned1"]
    # an offloaded container restores byte for byte through the rebuilt catalog
    assert e.restore("off1")["state"] == "done"
    assert e.container("off1")["state"] == "LOCAL"
    assert len(open(os.path.join(c2["path"], "a"), "rb").read()) == 200_000
    assert e.fd.violations == []


def test_rebuild_is_idempotent_and_additive():
    e, c1, c2, c3 = build_world()
    n = len(e.svc.handle("list", {})["containers"])
    r = e.svc.handle("rebuild", {})
    assert len(e.svc.handle("list", {})["containers"]) == n
    assert len(r["already_known"]) == n and r["new_local"] == []
    objs = dict(e.fd.all_objects())
    e.svc.handle("rebuild", {})
    assert e.fd.all_objects() == objs, "rebuild never writes to Drive"


def test_rebuild_refused_offline_or_unmounted():
    e, *_ = build_world()
    e.fd.offline = True
    assert code(e.svc.handle, "rebuild", {}) == "offline"
    e.fd.offline = False


def test_rebuild_reports_orphans_on_drive():
    e, c1, c2, c3 = build_world()
    e.lose_database()
    e.svc.start()
    # a container that exists on Drive only: its local folder was deleted by hand while the DB was lost
    import shutil
    from hotswap.lock import window
    with window(c1["path"]):
        pass
    os.chmod(c2["path"], 0o700)
    shutil.rmtree(c2["path"])
    rep = e.svc.handle("rebuild", {})
    assert any("off1" in str(o) for o in rep["orphans_on_drive"]) or any("off1" in str(o) for o in rep["skipped"]), rep
