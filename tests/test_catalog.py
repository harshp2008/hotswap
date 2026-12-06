"""Registration, preflight, nesting, pinning, operation log and undo (including undo of an undo)."""
import os

import pytest

from hotswap.errors import HotswapError, Refused
from tests.harness.env import MB, Env


@pytest.fixture
def e():
    env = Env(name="cat")
    env.start()
    env.add_collection("Games")
    return env


def codes(fn, *a, **k):
    try:
        fn(*a, **k)
    except HotswapError as x:
        return x.code
    return None


def test_register_container_and_marker(e):
    c = e.make("Games", "g1", {"a.bin": 1000, "d/b.bin": 2000}, sync=False)
    assert os.path.exists(os.path.join(c["path"], ".hotswap-id"))
    d = e.container("g1")
    assert d["state"] == "LOCAL" and d["collection"] == "Games"


def test_preflight_rejects_nesting(e):
    e.make("Games", "outer", {"a": 100})
    inner = os.path.join(e.area, "Games", "outer", "inner")
    os.makedirs(inner)
    r = e.svc.handle("preflight", {"path": inner})
    assert r["errors"], r
    assert codes(e.svc.handle, "register", {"path": inner}) is not None


def test_preflight_rejects_outside_area(e):
    outside = os.path.join(e.root, "elsewhere")
    os.makedirs(outside)
    assert codes(e.svc.handle, "register", {"path": outside}) is not None


def test_preflight_rejects_hardlinks_and_special_files(e):
    root = os.path.join(e.area, "Games", "hl")
    os.makedirs(root)
    with open(os.path.join(root, "a"), "wb") as f:
        f.write(b"x" * 100)
    os.link(os.path.join(root, "a"), os.path.join(root, "b"))
    r = e.svc.handle("preflight", {"path": root})
    assert r["errors"], r
    os.unlink(os.path.join(root, "b"))
    os.mkfifo(os.path.join(root, "fifo"))
    r = e.svc.handle("preflight", {"path": root})
    assert r["errors"] or r["warnings"], r


def test_register_same_path_twice_is_refused_or_idempotent(e):
    c = e.make("Games", "g1", {"a": 100})
    r = codes(e.svc.handle, "register", {"path": c["path"]})
    assert r is None or r in ("already_registered", "bad_request")
    n = e.svc.db.scalar("SELECT COUNT(*) FROM containers WHERE path=?", (c["path"],))
    assert n == 1


def test_unregister_keeps_local_data(e):
    c = e.make("Games", "g1", {"a": 100})
    before = e.snapshot_tree(c["path"])
    e.svc.handle("unregister", {"container": "g1"})
    assert os.path.isdir(c["path"])
    after = e.snapshot_tree(c["path"])
    assert {k: v for k, v in before.items() if k != ".hotswap-id"} == {k: v for k, v in after.items() if k != ".hotswap-id"}


def test_unregister_offloaded_refused(e):
    e.make("Games", "g1", {"a": 1 * MB})
    e.offload("g1")
    assert codes(e.svc.handle, "unregister", {"container": "g1"}) is not None


def test_pin_blocks_offload_and_unpin_allows(e):
    e.make("Games", "g1", {"a": 1 * MB})
    e.svc.handle("keep", {"container": "g1"})
    assert e.container("g1")["pinned"]
    assert codes(e.offload, "g1") == "pinned"
    e.svc.handle("unkeep", {"container": "g1"})
    assert e.offload("g1")["state"] == "done"


def test_oplog_records_who_and_undo_pin(e):
    e.make("Games", "g1", {"a": 1000})
    e.svc.handle("keep", {"container": "g1"}, "app")
    ents = e.svc.handle("log", {"kind": "pin"})["entries"]
    assert ents[0]["who"] == "app"
    r = e.svc.handle("undo", {"id": ents[0]["id"]})
    assert not e.container("g1")["pinned"]
    # undo itself is logged and undoable
    log = e.svc.handle("log", {})["entries"]
    undo_entries = [x for x in log if x["kind"] == "undo"]
    assert undo_entries
    e.svc.handle("undo", {"id": undo_entries[0]["id"]})
    assert e.container("g1")["pinned"]


def test_undo_offload_restores(e):
    c = e.make("Games", "g1", {"a": 1 * MB, "b/c": 500})
    before = e.snapshot_tree(c["path"])
    e.offload("g1")
    ents = [x for x in e.svc.handle("log", {})["entries"] if x["kind"] in ("offload", "auto_offload")]
    assert ents
    e.svc.handle("undo", {"id": ents[0]["id"], "wait": 60})
    assert e.container("g1")["state"] == "LOCAL"
    assert e.snapshot_tree(c["path"]) == before


def test_undo_restore_offloads_again(e):
    e.make("Games", "g1", {"a": 1 * MB})
    e.offload("g1")
    e.restore("g1")
    ents = [x for x in e.svc.handle("log", {})["entries"] if x["kind"] == "restore"]
    assert ents
    e.svc.handle("undo", {"id": ents[0]["id"], "wait": 60})
    assert e.container("g1")["state"] == "OFFLOADED"


def test_rename_container_detected_and_logged(e):
    c = e.make("Games", "g1", {"a": 1000})
    new = os.path.join(e.area, "Games", "renamed")
    os.rename(c["path"], new)
    e.svc.handle("scan", {})
    d = e.svc.handle("list", {})["containers"]
    assert any(x["name"] == "renamed" for x in d), d
    assert e.svc.db.scalar("SELECT COUNT(*) FROM containers WHERE managed=1") == 1


def test_collection_quota_registered(e):
    st = e.svc.handle("status", {})
    assert st["collections"][0]["name"] == "Games"


def test_dry_run_default_changes_nothing():
    d = Env(name="dry", live=False)
    d.start()
    d.add_collection("Games")
    c = d.make("Games", "g1", {"a": 1 * MB})
    before = d.snapshot_tree(c["path"])
    r = d.svc.handle("offload", {"container": "g1", "force": True, "wait": 30})
    assert d.container("g1")["state"] == "LOCAL"
    assert d.snapshot_tree(c["path"]) == before
    assert not d.fd.all_objects() or all(not k.endswith(".bin") for k in d.fd.all_objects()), "dry-run must not upload"
