"""The three small fixes from REPORT-review2's minor list (B42 folder names, B43 form entry names, B44 restores), and
B45, found while making a stopped restore leave a consistent state.

Throwaway areas only; fake Drive, and the real rclone binary with a local folder as the remote.
"""
import json
import os
import stat

import pytest

from hotswap import scan
from hotswap.errors import HotswapError, Offline
from hotswap.hook_form import generate_scripts
from hotswap.lock import window
from hotswap.rclone import RcloneRemote
from tests.harness.env import Env
from tests.test_golive import (dry_run, go, w, write_config, xdg)  # noqa: F401
from tests.test_hooks import code, hook, make_world, metro


def new_env(name="mn", **kw):
    e = Env(name=name, **kw)
    e.start()
    e.add_collection("Games")
    return e


def rename(e, c, new):
    to = os.path.join(os.path.dirname(c["path"]), new)
    os.rename(c["path"], to)
    return to


def restart(e):
    e.restart()
    e.start()


def detail(e, cid):
    return e.svc.handle("detail", {"container": cid})["container"]


def flag_notices(e):
    return [n["message"] for n in e.svc.handle("notices", {})["notices"] if n["kind"] == "bad_folder_name"]


# ---- B42: containers already registered under a name B37 refuses ------------------------------------------------------
@pytest.mark.parametrize("new,words", [("bad\nname", "a newline"), ("bad\tname", "a tab"), ("bad\x07name", "a control character"),
                                       ("bad‛name", "the character U+201B")])
def test_a_bad_folder_name_is_flagged_at_start_and_cannot_be_offloaded(new, words):
    e = new_env()
    c = e.make("Games", "g1", {"a.bin": 5000, "b.bin": 4000})
    rename(e, c, new)
    restart(e)
    d = detail(e, c["id"])
    assert d["state"] == "ATTENTION" and d["attention"] == "bad_folder_name"
    assert f"folder name contains {words}: rename it or unregister" in d["last_error"]
    assert f"folder name contains {words}: rename it or unregister" in flag_notices(e)[0]
    assert code(e.offload, c["id"]) == "attention"
    assert code(e.svc.handle, "resolve", {"container": c["id"], "action": "clear"}) == "bad_request"
    r = e.svc.handle("make-room", {"gb": 1, "absolute": False, "wait": 30})
    assert r["result"]["actions"] == [] and sorted(os.listdir(os.path.join(os.path.dirname(c["path"]), new)))[-2:] == ["a.bin", "b.bin"]


@pytest.mark.parametrize("how", ["offload", "make-room"])
def test_clearing_another_attention_reason_does_not_make_a_bad_name_offloadable(how):
    e = new_env()
    c = e.make("Games", "g1", {"a.bin": 5000})
    bad = rename(e, c, "bad\nname")
    e.svc.db.update("containers", "id", c["id"], attention="mass_delete")      # one flag at a time: this one is older
    restart(e)
    e.svc.handle("resolve", {"container": c["id"], "action": "clear"})
    if how == "offload":
        assert code(e.offload, c["id"]) == "attention"
    else:
        assert e.svc.handle("make-room", {"gb": 1, "absolute": False, "wait": 30})["result"]["actions"] == []
    assert detail(e, c["id"])["attention"] == "bad_folder_name"
    with window(bad):
        assert "a.bin" in os.listdir(bad)


def test_renaming_it_clears_the_flag_at_the_next_scan():
    e = new_env()
    c = e.make("Games", "g1", {"a.bin": 5000})
    bad = rename(e, c, "bad\nname")
    restart(e)
    os.rename(bad, c["path"])
    e.svc.handle("scan", {})
    d = detail(e, c["id"])
    assert d["attention"] is None and d["last_error"] is None and flag_notices(e) == []
    assert e.offload(c["id"])["state"] == "done"


def test_an_offloaded_container_with_a_bad_name_can_still_be_restored_and_stays_flagged():
    e = new_env()
    c = e.make("Games", "g1", {"a.bin": 5000, "b.bin": 4000})
    e.offload(c["id"])
    bad = rename(e, c, "bad\nname")
    restart(e)
    assert detail(e, c["id"])["attention"] == "bad_folder_name"
    assert e.restore(c["id"])["state"] == "done"
    assert os.path.getsize(os.path.join(bad, "a.bin")) == 5000
    assert detail(e, c["id"])["attention"] == "bad_folder_name" and code(e.offload, c["id"]) == "attention"


def registered_before_b37(monkeypatch, e, name="old\nname"):
    """Registered when the folder's own name was not checked: the bad name is in the Drive path too."""
    with monkeypatch.context() as m:
        m.setattr(scan, "has_bad_name", lambda n: False)
        return e.make("Games", name, {"a.bin": 5000}, sync=False)


def test_a_container_registered_before_b37_can_be_unregistered_and_registered_again(monkeypatch):
    e = new_env()
    c = registered_before_b37(monkeypatch, e)
    restart(e)
    d = detail(e, c["id"])
    assert d["attention"] == "bad_folder_name" and d["files"]["NEW"] >= 1
    assert "unregister it, rename the folder and register it again" in d["last_error"]
    good = rename(e, c, "new-name")
    e.svc.handle("scan", {})
    assert detail(e, c["id"])["attention"] == "bad_folder_name", "the Drive path still holds the old name"
    assert code(e.svc.handle, "unregister", {"container": c["id"], "delete_from_drive": True}) == "not_local_synced"
    e.svc.handle("unregister", {"container": c["id"]})
    assert os.path.getsize(os.path.join(good, "a.bin")) == 5000
    assert e.svc.db.q("SELECT name FROM containers WHERE attention IS NOT NULL") == [], "go-live would refuse for ever"
    assert flag_notices(e) == []
    e.svc.handle("scan", {})                          # an unmarked folder stays unmarked until `register` (D13)
    e.svc.handle("register", {"path": good})
    again = e.svc.ctx.resolve("new-name")
    assert again["attention"] is None and "\n" not in again["drive_path"] and "new-name" in again["drive_path"]
    assert detail(e, again["id"])["files"].get("SYNCED", 0) == 0, "nothing counts as uploaded to the new Drive folder"
    e.sync(again["id"])
    assert e.fd.exists(e.svc.ctx.store.p(again["drive_path"] + "/a.bin"))


def test_rebuild_flags_a_bad_folder_name_too():
    e = new_env()
    c = e.make("Games", "g1", {"a.bin": 5000})
    rename(e, c, "bad\nname")
    e.lose_database()
    e.start()
    rep = e.svc.handle("rebuild", {})
    assert [x["id"] for x in rep["containers"]] == [c["id"]]
    assert detail(e, c["id"])["attention"] == "bad_folder_name"


# ---- B43: form entry names -------------------------------------------------------------------------------------------
@pytest.fixture
def hw():
    x = make_world()
    yield x
    x.srv.stop()


def entries(*names):
    return {"desktop_entries": [{"name": n, "exec": "bin/metro.sh"} for n in names]}


@pytest.mark.parametrize("form,words", [
    (entries("My Game", "my-game"), "'My Game' and 'my-game' would share one launcher file"),
    (entries("Metro", "Metro"), "would share one launcher file"),
    (entries("ゲーム", "игра"), "would share one launcher file"),
    (entries("-Metro"), "'-Metro' starts with '-'"),
    ({"bin_links": [{"name": "-m", "target": "bin/metro.sh"}]}, "'-m' starts with '-'"),
    ({"bin_links": [{"name": "m", "target": "bin/metro.sh"}, {"name": "m", "target": "data.bin"}]}, "two links named 'm'"),
])
def test_form_save_refuses_names_that_cannot_work(hw, form, words):
    c = metro(hw, form=False)
    with pytest.raises(HotswapError) as x:
        hook(hw, c, "form", form=form)
    assert x.value.code == "bad_request" and words in x.value.message
    assert hook(hw, c, "status")["mode"] == "none", "nothing was written"


def test_a_form_saved_before_the_check_still_loads_and_only_saving_it_again_is_refused(hw):
    c = metro(hw, form=False)
    form = {"version": 1, "bin_links": [], "desktop_entries": [{"name": n, "exec": "bin/metro.sh", "on_offload": "remove"}
                                                              for n in ("My Game", "my-game")]}
    d = os.path.join(hw.hooks, c["id"])
    os.makedirs(d)
    with open(os.path.join(d, "form.json"), "w") as fh:
        json.dump(form, fh)
    for ev, text in generate_scripts(form).items():
        with open(os.path.join(d, f"{ev}.sh"), "w") as fh:
            fh.write(text)
    st = hook(hw, c, "status")
    assert st["mode"] == "form" and all(s["approved"] for s in st["scripts"].values())
    assert code(hook, hw, c, "reset") == "bad_request"


# ---- B44: revoke or a reload to dry-run stops a running restore at the next batch -------------------------------------
FILES = {f"f{i}.bin": 3000 + i for i in range(7)}


def offloaded(e, name="g1"):
    c = e.make("Games", name, dict(FILES))
    with window(c["path"]):
        want = {r: open(os.path.join(c["path"], r), "rb").read() for r in FILES}
    e.offload(c["id"])
    assert e.container(c["id"])["state"] == "OFFLOADED"
    return c, want


def during_batch(monkeypatch, remote, action, n=2):
    """Run `action` when the nth batch has arrived but none of its files is in place yet."""
    real = remote.download_many
    calls = []

    def download_many(prefix, local_root, rels, **kw):
        real(prefix, local_root, rels, **kw)
        calls.append(list(rels))
        if len(calls) == n:
            action()
    monkeypatch.setattr(remote, "download_many", download_many)
    return calls


def assert_consistent_partial(e, c, want, placed):
    d = e.container(c["id"])
    assert d["state"] == "PARTIAL" and d["locked"] and stat.S_IMODE(os.stat(c["path"]).st_mode) == 0
    states = {r: s for r, s in e.files(c["id"]).items() if r in want}
    assert sorted(states.values()) == ["EVICTED"] * (len(want) - placed) + ["SYNCED"] * placed
    with window(c["path"]):
        for rel, s in states.items():
            p = os.path.join(c["path"], rel)
            if s == "SYNCED":
                assert open(p, "rb").read() == want[rel], f"{rel} is marked synced"
            else:
                assert not os.path.lexists(p), f"{rel} is marked evicted"
    assert not e.svc.ctx.journal.unfinished() and e.svc.ctx.journal.reserved_bytes() == 0
    assert not os.path.isdir(e.svc.ctx.stage_dir) or os.listdir(e.svc.ctx.stage_dir) == []


def assert_all_back(e, c, want):
    assert e.restore(c["id"])["state"] == "done"
    assert e.container(c["id"])["state"] == "LOCAL" and not e.container(c["id"])["locked"]
    for rel, data in want.items():
        assert open(os.path.join(c["path"], rel), "rb").read() == data


@pytest.mark.parametrize("remote", ["fake", "rclone"])
def test_revoke_stops_a_running_restore_at_the_next_batch(monkeypatch, remote):
    e = Env(name="rv", cfg={"sync": {"batch_files": 2}})
    if remote == "rclone":
        e.fd = RcloneRemote(os.path.join(e.root, "rclone-remote"))
        e.restart()
    e.start()
    e.add_collection("Games")
    c, want = offloaded(e)
    calls = during_batch(monkeypatch, e.fd, lambda: e.svc.handle("go-live", {"revoke": True}))
    r = e.restore(c["id"])
    assert r["state"] == "cancelled" and r["result"]["files"] == 2 and len(calls) == 2
    assert_consistent_partial(e, c, want, 2)
    monkeypatch.undo()
    e.restart()                                                  # the harness records a go-live again
    e.start()
    assert_all_back(e, c, want)


@pytest.mark.parametrize("change", [{"mode": "dry-run"}, pytest.param({"mode": "live", "sync": {"delete_grace_hours": 0.0}}, marks=pytest.mark.expects_dry_run)])
def test_a_reload_that_drops_to_dry_run_stops_a_running_restore(w, monkeypatch, change):
    write_config(w, sync={"batch_files": 2})
    w.e.svc.handle("reload", {})
    dry_run(w, "other")
    go(w)
    c, want = offloaded(w.e)
    mode = change.pop("mode")

    def reload():
        write_config(w, mode=mode, **{"sync": {"batch_files": 2, **change.get("sync", {})}})
        w.e.svc.handle("reload", {})
    calls = during_batch(monkeypatch, w.e.fd, reload)
    r = w.e.restore(c["id"])
    assert r["state"] == "cancelled" and r["result"]["files"] == 2 and len(calls) == 2
    assert w.e.svc.cfg.mode.mode == "dry-run"
    assert_consistent_partial(w.e, c, want, 2)


# ---- B45: a restore that stops before it repaired a corrupt file -------------------------------------------------------
def partial_with_a_corrupt_file(e):
    """z.bin stays local, then rots: same size and times, different bytes."""
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 3001, "z.bin": 3002})
    p = os.path.join(c["path"], "z.bin")
    good = open(p, "rb").read()
    e.svc.offload_engine.offload(c["id"], ["a.bin", "b.bin"], who="user", reason="t", rules="t")
    assert e.container(c["id"])["state"] == "PARTIAL"
    with window(c["path"]):
        st = os.lstat(p)
        with open(p, "r+b") as fh:
            fh.write(b"ROT" * 100)
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
    return c, p, good


class Crash(BaseException):
    pass


@pytest.mark.parametrize("how", ["network", "cancel", "revoke", "crash"])
def test_a_stopped_restore_does_not_turn_a_corrupt_file_into_your_edit(monkeypatch, how):
    e = new_env(cfg={"sync": {"batch_files": 1}})
    c, p, good = partial_with_a_corrupt_file(e)
    drive_before = e.fd.all_objects()
    prep = e.svc.restore_engine.prepare(c["id"])
    assert prep.corrupt == ["z.bin"]
    real = e.fd.download_many

    def stop(*a, **k):
        if how == "network":
            raise Offline("gone")
        if how == "crash":
            raise Crash()
        raise AssertionError("not reached")
    from hotswap.events import CancelToken
    token = CancelToken()
    if how in ("network", "crash"):
        monkeypatch.setattr(e.fd, "download_many", stop)
    elif how == "cancel":
        token.cancel()
    else:
        real_dry = type(e.svc.ctx).dry_run
        seen = []

        def dry(ctx):                     # revoked right after the restore started, before its first batch
            seen.append(1)
            if len(seen) == 2:
                ctx.set_config(ctx.cfg.with_changes(mode={"mode": "dry-run"}))
            return real_dry.fget(ctx)
        monkeypatch.setattr(type(e.svc.ctx), "dry_run", property(dry))
    try:
        e.svc.restore_engine.run(c["id"], prep, who="user", reason="t", cancel=token)
    except (Offline, Crash):
        pass
    monkeypatch.undo()
    assert real is not None
    restart(e)                            # recovery closes what the crash left; the harness records a go-live again
    e.svc.run_jobs()
    if e.container(c["id"])["state"] != "LOCAL":
        assert e.restore(c["id"])["state"] == "done"
    assert open(p, "rb").read() == good, "repaired from Drive"
    assert e.files(c["id"])["z.bin"] == "SYNCED"
    e.sync(c["id"])
    assert e.fd.all_objects()[f"{e.area_id}/{e.svc.ctx.row(c['id'])['drive_path']}/z.bin"] == \
        drive_before[f"{e.area_id}/{e.svc.ctx.row(c['id'])['drive_path']}/z.bin"]


def test_corrupt_files_are_repaired_first(monkeypatch):
    """Otherwise a stop after the last missing file would leave a LOCAL container with a rotten file marked synced."""
    from hotswap import restore as restore_module
    e = new_env(cfg={"sync": {"batch_files": 1}})
    c, p, good = partial_with_a_corrupt_file(e)
    real, placed = restore_module.place, []

    def place(tmp, base, rel, **kw):
        out = real(tmp, base, rel, **kw)
        placed.append(rel)
        e.svc.handle("go-live", {"revoke": True})
        return out
    monkeypatch.setattr(restore_module, "place", place)
    assert e.restore(c["id"])["state"] == "cancelled" and placed == ["z.bin"]
    assert e.container(c["id"])["state"] == "PARTIAL"
    with window(c["path"]):
        assert open(p, "rb").read() == good


def test_a_stop_before_the_corrupt_file_is_replaced_leaves_it_to_the_next_restore(monkeypatch):
    e = new_env(cfg={"sync": {"batch_files": 1}})
    c, p, good = partial_with_a_corrupt_file(e)
    during_batch(monkeypatch, e.fd, lambda: e.svc.handle("go-live", {"revoke": True}), n=1)
    assert e.restore(c["id"])["state"] == "cancelled"
    d = e.container(c["id"])
    assert d["base_state"] == "PARTIAL" and d["locked"]
    # integrity campaign (B47): not SYNCED, which would be a lying record; UNVERIFIED and flagged, repaired next time
    assert e.files(c["id"])["z.bin"] == "UNVERIFIED" and d["attention"] == "unverified_files"
    monkeypatch.undo()
    e.restart()
    e.start()
    assert e.restore(c["id"])["state"] == "done"
    with window(c["path"]):
        assert open(p, "rb").read() == good
