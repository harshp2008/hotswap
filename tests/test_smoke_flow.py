"""First end-to-end flow on throwaway data: register -> sync -> offload -> restore, fake Drive, fake area."""
import os
import stat

from tests.harness.env import MB, Env


def test_register_sync_offload_restore_roundtrip():
    e = Env(name="smoke")
    e.start()
    e.add_collection("Games")
    files = {"a.bin": 3 * MB, "sub/b.bin": 2 * MB, "sub/deep/c.txt": b"hello", "l.lnk": ("link", "sub/b.bin")}
    c = e.make("Games", "g1", files, idle=40)
    assert e.container("g1")["state"] == "LOCAL"
    states = e.files("g1")
    assert set(states.values()) == {"SYNCED"}, states
    before = e.snapshot_tree(c["path"])
    # Drive holds files + manifest
    objs = e.fd.all_objects()
    assert any(k.endswith(".hotswap-manifest.json") for k in objs)
    # offload everything
    r = e.offload("g1")
    assert r["state"] == "done", r
    d = e.container("g1")
    assert d["state"] == "OFFLOADED" and d["locked"]
    assert stat.S_IMODE(os.lstat(c["path"]).st_mode) == 0
    # restore
    r = e.restore("g1")
    assert r["state"] == "done", r
    assert e.container("g1")["state"] == "LOCAL"
    assert stat.S_IMODE(os.lstat(c["path"]).st_mode) != 0
    assert e.snapshot_tree(c["path"]) == before
    assert e.fd.violations == []
