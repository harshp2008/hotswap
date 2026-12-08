"""D34: the go-live record also covers the safety settings (REPORT-review2 Q1).

Throwaway areas and a fake Drive only; the `xdg` fixture of test_golive gives every test its own XDG folders.
"""
import json

import pytest

from hotswap import cli, golive
from hotswap.errors import HotswapError
from tests.test_golive import (daemon_mode, dry_run, file_mode, go, offload, record, w, write_config, xdg)  # noqa: F401

# (section, key, value while live, old text, new text)
BOUND = [
    ("area", "require_mountpoint", False, "true", "false"),
    ("history", "enabled", False, "true", "false"),
    ("history", "keep_days", 1.0, "30", "1"),
    ("history", "keep_days", 90.0, "30", "90"),                   # any difference counts, also a "safer" one
    ("sync", "delete_grace_hours", 0.0, "24", "0"),
    ("sync", "max_user_delete_pct", 100.0, "20", "100"),
    ("sync", "max_user_delete_files", 100000, "500", "100000"),
    # integrity campaign, Stage 4: what decides that a container is not in use
    ("eviction", "idle_days", 7, "30", "7"),
    ("activity", "recent_change_minutes", 60.0, "10", "60"),
    # D62: which clock jumps are subtracted from idle time, or hold automatic offloads
    ("activity", "clock_jump_hours", 48.0, "24", "48"),
    ("activity", "clock_jump_hours", 100000.0, "24", "100000"),
]


def live(w):
    dry_run(w)
    go(w)
    assert w.e.svc.cfg.mode.mode == "live"


def refused_notices(w):
    return [n["message"] for n in w.e.svc.handle("notices", {})["notices"] if n["kind"] == "live_refused"]


def test_go_live_records_the_bound_values(w):
    live(w)
    assert record(w)["safety"] == {
        "area.require_mountpoint": True, "history.enabled": True, "history.keep_days": 30.0,
        "sync.delete_grace_hours": 24.0, "sync.max_user_delete_pct": 20.0, "sync.max_user_delete_files": 500,
        "eviction.idle_days": 30, "activity.recent_change_minutes": 10.0, "activity.in_use_check": True,
        "activity.clock_jump_hours": 24.0}


@pytest.mark.expects_dry_run
@pytest.mark.parametrize("sec,key,value,old,new", BOUND)
def test_reload_with_a_changed_bound_setting_drops_to_dry_run(w, sec, key, value, old, new):
    live(w)
    write_config(w, mode="live", **{sec: {key: value}})
    r = w.e.svc.handle("reload", {})
    assert r["mode"] == "dry-run" and w.e.svc.cfg.mode.mode == "dry-run" and w.e.svc.ctx.dry_run
    assert getattr(getattr(w.e.svc.cfg, sec), key) == value, "the other settings of the file are in use"
    msg = refused_notices(w)[0]
    assert f"{sec}.{key} changed from {old} to {new}" in msg and "hotswap go-live" in msg
    assert w.e.svc.handle("status", {})["mode"] == "dry-run"


@pytest.mark.expects_dry_run
@pytest.mark.parametrize("sec,key,value,old,new", BOUND)
def test_restart_with_a_changed_bound_setting_is_dry_run(w, sec, key, value, old, new):
    live(w)
    write_config(w, mode="live", **{sec: {key: value}})
    mode, why = daemon_mode(w)
    assert mode == "dry-run" and f"{sec}.{key} changed from {old} to {new}" in why[0]


@pytest.mark.expects_dry_run
def test_it_stays_dry_run_until_go_live_is_run_again(w):
    live(w)
    write_config(w, mode="live", sync={"delete_grace_hours": 0.0})
    w.e.svc.handle("reload", {})
    write_config(w, mode="live")                                  # the old value again: not enough by itself
    assert w.e.svc.handle("reload", {})["mode"] == "dry-run"
    assert "delete_grace_hours" in refused_notices(w)[0]
    assert daemon_mode(w)[0] == "dry-run"


@pytest.mark.expects_dry_run
def test_go_live_again_binds_the_new_values(w):
    live(w)
    write_config(w, mode="live", sync={"delete_grace_hours": 2.0})
    w.e.svc.handle("reload", {})
    with pytest.raises(HotswapError) as x:
        go(w)                                                     # the settings changed: a new dry-run is wanted first
    assert "dry-run" in x.value.message
    dry_run(w, "g2")
    assert go(w)["live"] and record(w)["safety"]["sync.delete_grace_hours"] == 2.0
    assert refused_notices(w) == [] and file_mode(w) == "live"
    assert w.e.svc.handle("reload", {})["mode"] == "live"


def test_a_setting_that_is_not_bound_can_change_while_live(w):
    live(w)
    write_config(w, mode="live", eviction={"low_free_gb": 0.005}, history={"max_gb": 50.0, "auto_purge": False},
                 sync={"transfers": 8})
    assert w.e.svc.handle("reload", {})["mode"] == "live"
    assert not w.e.svc.ctx.dry_run and refused_notices(w) == []
    assert daemon_mode(w) == ("live", [])


@pytest.mark.expects_dry_run
def test_revoke_works_after_a_bound_setting_changed(w):
    live(w)
    write_config(w, mode="live", history={"enabled": False})
    w.e.svc.handle("reload", {})
    r = go(w, revoke=True)
    assert r["revoked"] and r["mode"] == "dry-run" and record(w) is None and file_mode(w) == "dry-run"


@pytest.mark.parametrize("mode", ["dry-run", "observe"])
def test_dry_run_and_observe_are_not_affected(w, mode):
    live(w)
    write_config(w, mode=mode, sync={"delete_grace_hours": 0.0})
    assert w.e.svc.handle("reload", {})["mode"] == mode
    assert refused_notices(w) == [] and "suspended" not in record(w)
    write_config(w, mode="live")                                  # back with the recorded values: the record still fits
    assert w.e.svc.handle("reload", {})["mode"] == "live"


@pytest.mark.expects_dry_run
def test_a_record_without_the_safety_values_does_not_allow_live(w):
    live(w)
    rec = record(w)
    del rec["safety"]
    w.e.svc.db.set_meta(golive.RECORD_KEY, json.dumps(rec))
    mode, why = daemon_mode(w)
    assert mode == "dry-run" and "safety settings" in why[0]


@pytest.mark.expects_dry_run
@pytest.mark.parametrize("cmd", ["status", "list", "offload"])
def test_every_command_checks_the_record_before_it_uses_the_mode(w, cmd):
    """The config object in use and the record are compared on the way into every command, not only at start/reload."""
    live(w)
    c = w.e.container("g1")
    rec = record(w)
    rec["safety"]["sync.delete_grace_hours"] = 99.0
    w.e.svc.db.set_meta(golive.RECORD_KEY, json.dumps(rec))
    w.e.svc.handle(cmd, {"container": c["id"], "force": True} if cmd == "offload" else {})
    assert w.e.svc.cfg.mode.mode == "dry-run"
    assert "sync.delete_grace_hours changed from 99 to 24" in refused_notices(w)[0]


@pytest.mark.expects_dry_run
def test_a_config_object_swapped_in_without_a_reload_is_checked_too(w):
    live(w)
    w.e.svc.ctx.set_config(w.e.svc.cfg.with_changes(history={"enabled": False}))
    assert w.e.svc.ctx.dry_run and w.e.svc.cfg.mode.mode == "dry-run"


@pytest.mark.expects_dry_run
def test_reload_with_a_bound_change_stops_a_running_offload(w, monkeypatch):
    live(w)
    real = w.e.svc.offload_engine._one

    def one(cont, f, listing, *, delete=True):
        out = real(cont, f, listing, delete=delete)
        if delete:
            write_config(w, mode="live", sync={"delete_grace_hours": 0.0})
            w.e.svc.handle("reload", {})
        return out
    monkeypatch.setattr(w.e.svc.offload_engine, "_one", one)
    res = offload(w, "g1")
    assert res["files"] == 1 and len(res["cancelled"]) == 2
    assert not w.e.svc.ctx.journal.unfinished()


def test_the_help_text_says_what_the_record_does_not_protect_against(capsys):
    with pytest.raises(SystemExit):
        cli.main(["go-live", "--help"])
    out = " ".join(capsys.readouterr().out.split())
    assert "plain database value" in out and "mistakes, not against an attacker" in out
