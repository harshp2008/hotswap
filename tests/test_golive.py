"""Phase 6b stage 3: `hotswap go-live` / `--revoke` (D33), and hooks in observe, dry-run and live (D28).

Every test gets its own XDG_DATA_HOME / XDG_RUNTIME_DIR inside the sandbox, a throwaway area and a fake Drive; the
session fixture `real_home_untouched` proves the real ~/.local/share/applications did not change.
"""
import json
import os
import tempfile
import tomllib

import pytest

from hotswap import cli, golive
from hotswap.errors import HotswapError, RemoteError
from tests.conftest import sandbox_root
from tests.test_hooks import link, make_world, metro

UUID = "1111-test-uuid"


@pytest.fixture(autouse=True)
def xdg(monkeypatch):
    d = tempfile.mkdtemp(prefix="gl-xdg-", dir=sandbox_root())
    for var, sub in (("XDG_DATA_HOME", "data"), ("XDG_RUNTIME_DIR", "run")):
        os.makedirs(os.path.join(d, sub), mode=0o700)
        monkeypatch.setenv(var, os.path.join(d, sub))
    return d


def toml(d: dict, prefix: str = "") -> str:
    plain = "".join(f"{json.dumps(k)} = {json.dumps(v)}\n" for k, v in d.items() if not isinstance(v, dict))
    out = (f"[{prefix}]\n" if prefix else "") + plain
    for k, v in d.items():
        if isinstance(v, dict):
            out += toml(v, f"{prefix}.{k}" if prefix else k)
    return out


def write_config(w, mode="dry-run", **sections) -> str:
    d = w.e.cfg.to_dict()
    for sec, vals in sections.items():
        d[sec].update(vals)
    d.pop("mode")
    path = os.path.join(w.d, "config.toml")
    with open(path, "w") as fh:
        fh.write("# my settings\n" + toml(d) + f'\n[mode]\nmode = "{mode}"   # changed by go-live\n')
    w.e.svc.config_path = path
    return path


def world(**area):
    def mounted(e):
        e.svc.ctx.area.uuid_fn = lambda p: UUID
        e.svc.ctx.area.label_fn = lambda p: "Test Area"
    w = make_world(live=False, name="gl", before_start=mounted,
                   extra={"area": {"area_id": "testarea1", "uuid": UUID, "require_mountpoint": True, **area},
                          "paths": {"applications_dir": "", "hooks_dir": "", "parked_dir": ""}})
    write_config(w)
    return w


@pytest.fixture
def w():
    x = world()
    yield x
    x.srv.stop()


def dry_run(w, name="g1", files=None):
    """A container, uploaded, with a planned (not executed) offload on record."""
    c = w.e.make("Games", name, files or {"a.bin": 40_000, "b.bin": 30_000, "c.bin": 20_000})
    r = w.e.svc.handle("offload", {"container": name, "force": True})
    w.e.svc.run_jobs()
    assert w.e.svc._job(r["job"]).result["dry_run"] is True
    return c


def go(w, **args):
    return w.e.svc.handle("go-live", args)


def refusal(w, **args):
    with pytest.raises(HotswapError) as x:
        go(w, **args)
    assert x.value.code == "preflight_failed", x.value
    return {c["name"]: c["detail"] for c in x.value.data["checks"] if not c["ok"]}


def record(w):
    return w.e.svc.db.get_json(golive.RECORD_KEY)


def file_mode(w):
    with open(w.e.svc.config_path, "rb") as fh:
        return tomllib.load(fh)["mode"]["mode"]


def offload(w, name):
    r = w.e.svc.handle("offload", {"container": name, "force": True})
    w.e.svc.run_jobs()
    return w.e.svc._job(r["job"]).result


# ---- success ---------------------------------------------------------------------------------------------------------------
def test_go_live_writes_the_record_changes_one_line_and_offloads_become_real(w):
    c = dry_run(w)
    before = open(w.e.svc.config_path).read()
    assert w.e.svc.handle("status", {})["mode"] == "dry-run"
    r = go(w)
    assert r["live"] and w.e.svc.cfg.mode.mode == "live"
    assert all(x["ok"] for x in r["checks"]) and len(r["checks"]) == 10
    rec = record(w)
    assert rec["at"] == w.e.clock.now() and rec["config_hash"] == golive.config_hash(w.e.svc.cfg)
    assert rec["versions"]["hotswap"] == "0.1.0" and rec["versions"]["python"] and rec["versions"]["db_schema"]
    assert rec["identity"] == {"mount": w.e.area, "drive_remote": "fake:HotSwap", "area_id": "testarea1", "uuid": UUID}
    assert rec["dry_run"]["files"] == 3
    after = open(w.e.svc.config_path).read()
    assert after == before.replace('mode = "dry-run"   # changed by go-live', 'mode = "live"   # changed by go-live')
    text = "\n".join(r["changes"])
    assert "evictions are real" in text and "hooks now run automatically" in text and w.e.svc.config_path in text
    assert r["not_checked"]
    assert offload(w, "g1")["files"] == 3 and not os.path.exists(os.path.join(c["path"], "a.bin"))
    assert go(w)["already"] is True


def test_check_only_changes_nothing(w):
    dry_run(w)
    before = open(w.e.svc.config_path, "rb").read()
    r = go(w, check=True)
    assert r["ready"] is True and r["live"] is False
    assert record(w) is None and open(w.e.svc.config_path, "rb").read() == before and w.e.svc.cfg.mode.mode == "dry-run"


def test_the_version_numbers_match_the_package():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "pyproject.toml"), "rb") as fh:
        assert tomllib.load(fh)["project"]["version"] == golive.__version__
    assert os.path.isfile(golive.UNIT_FILE)


# ---- every check refuses on its own ------------------------------------------------------------------------------------------
def break_config_gone(w):
    os.unlink(w.e.svc.config_path)


def break_config_invalid(w):
    with open(w.e.svc.config_path, "a") as fh:
        fh.write("\n[eviction.nonsense]\nx = 1\n")


def break_config_not_reloaded(w):
    write_config(w, eviction={"idle_days": 7})


def break_uuid(w):
    w.e.svc.ctx.area.uuid_fn = lambda p: "another-disk"


def break_uuid_unknown(w):
    w.e.svc.ctx.area.uuid_fn = lambda p: ""


def break_unmounted(w):
    w.e.mounted = False


def break_marker(w):
    with open(os.path.join(w.e.area, ".hotswap-area-id"), "w") as fh:
        fh.write("someoneelse\n")


def break_offline(w):
    w.e.fd.offline = True


def break_other_remote(w):
    w.e.fd.base = "fake:Elsewhere"


def break_database(w):
    w.e.svc.db.exec("PRAGMA foreign_keys=OFF")
    w.e.svc.db.exec("INSERT INTO plan(txn_id,rel,status) VALUES(999999,'x','PLANNED')")
    w.e.svc.db.exec("PRAGMA foreign_keys=ON")


def break_open_txn(w):
    cid = w.e.container("g1")["id"]
    w.e.svc.ctx.journal.begin_txn("EVICT", cid, who="user", reason="left over", rules="t", rows=[("a.bin", 1, "x")])


def break_remote_op(w):
    w.e.svc.db.exec("INSERT INTO remote_ops(kind,rel,status,created_at) VALUES('REPLACE','x','MOVED',1)")


def break_queued_job(w):
    w.e.svc._submit("sync", w.e.container("g1")["id"], "auto")


def break_attention(w):
    w.e.svc.db.update("containers", "id", w.e.container("g1")["id"], attention="mass_delete")


def break_no_dry_run(w):
    w.e.svc.db.set_meta(golive.DRY_RUN_KEY, None)


def break_dry_run_errors(w):
    c = w.e.make("Games", "g2", {"z.bin": 1000}, sync=False)
    w.e.clock.advance(minutes=30)                          # past the "just changed" window
    w.e.fd.fail_next("upload", RemoteError("quota says no"), match="*z.bin")
    w.e.svc.handle("offload", {"container": c["id"], "force": True})
    w.e.svc.run_jobs()


def break_config_after_dry_run(w):
    w.e.svc.ctx.set_config(w.e.svc.cfg.with_changes(eviction={"idle_days": 7}))
    d = w.e.cfg.to_dict()
    d["eviction"]["idle_days"] = 7
    w.e.cfg = w.e.svc.cfg
    write_config(w)


def break_unit_file(w):
    w.e.svc.unit_file = os.path.join(w.d, "no-such.service")


@pytest.mark.parametrize("breaker,check,words", [
    (break_config_gone, "config", "no config file"),
    (break_config_invalid, "config", "invalid"),
    (break_config_not_reloaded, "config", "hotswap reload"),
    (break_uuid, "area", "another-disk"),
    (break_uuid_unknown, "area", "unknown"),
    (break_unmounted, "mountpoint guard", "not a mount point"),
    (break_marker, "area", "someoneelse"),
    (break_offline, "remote", "does not answer"),
    (break_other_remote, "remote", "Elsewhere"),
    (break_database, "database", "foreign key"),
    (break_open_txn, "journal", "unfinished transaction"),
    (break_remote_op, "journal", "unfinished Drive operation"),
    (break_queued_job, "journal", "queued or running"),
    (break_attention, "attention", "g1: mass_delete"),
    (break_no_dry_run, "dry-run", "no dry-run on record"),
    (break_dry_run_errors, "dry-run", "had errors"),
    (break_config_after_dry_run, "dry-run", "config changed since"),
    (break_unit_file, "unit file", "missing"),
])
def test_each_failed_check_refuses_and_changes_nothing(w, breaker, check, words):
    dry_run(w)
    breaker(w)
    path = w.e.svc.config_path
    before = open(path, "rb").read() if os.path.exists(path) else None
    failed = refusal(w)
    assert check in failed and words in failed[check], failed
    assert record(w) is None and w.e.svc.cfg.mode.mode == "dry-run"
    assert (open(path, "rb").read() if os.path.exists(path) else None) == before


@pytest.mark.parametrize("area,words", [
    ({"require_mountpoint": False}, ("mountpoint guard", "require_mountpoint is false")),
    ({"area_id": ""}, ("area", "area_id is not set")),
    ({"uuid": ""}, ("area", "set [area] uuid")),
])
def test_area_settings_that_are_not_good_enough(area, words):
    w = world(**area)
    try:
        dry_run(w)
        failed = refusal(w)
        assert words[1] in failed.get(words[0], ""), failed
        assert record(w) is None
    finally:
        w.srv.stop()


def test_a_wrong_label_is_refused_and_also_stops_the_daemon_using_the_area(w):
    dry_run(w)
    w.e.svc.ctx.set_config(w.e.svc.cfg.with_changes(area={"label": "Test Area"}))
    w.e.cfg = w.e.svc.cfg
    write_config(w)
    dry_run(w, "g2")
    assert go(w, check=True)["ready"], "the right label passes"
    w.e.svc.ctx.area.label_fn = lambda p: "Backup Disk"
    assert "Backup Disk" in refusal(w)["area"]
    assert w.e.svc.ctx.area.check().reason == "label_mismatch"


def test_a_symlinked_mount_is_refused(w):
    dry_run(w)
    alias = os.path.join(w.d, "alias")
    os.symlink(w.e.area, alias)
    w.e.svc.ctx.set_config(w.e.svc.cfg.with_changes(area={"mount": alias}))
    assert "symlink" in refusal(w)["mountpoint guard"]


def test_observe_mode_cannot_go_live(w):
    dry_run(w)
    w.e.svc.ctx.set_config(w.e.svc.cfg.with_changes(mode={"mode": "observe"}))
    assert "observe" in refusal(w)["mode"]


def test_all_problems_are_listed_at_once(w):
    break_offline(w)
    break_unit_file(w)
    with pytest.raises(HotswapError) as x:
        go(w)
    for word in ("remote:", "dry-run:", "unit file:", "nothing was changed"):
        assert word in x.value.message


def test_a_failed_config_write_leaves_dry_run(w, monkeypatch):
    dry_run(w)

    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(golive, "rewrite_mode", boom)
    with pytest.raises(HotswapError) as x:
        go(w)
    assert x.value.code == "go_live_failed" and record(w) is None and w.e.svc.cfg.mode.mode == "dry-run"


def test_the_last_dry_run_is_what_counts_and_live_jobs_do_not_touch_it(w):
    dry_run(w)
    break_dry_run_errors(w)
    assert w.e.svc.db.get_json(golive.DRY_RUN_KEY)["ok"] is False
    dry_run(w, "g3")
    last = w.e.svc.db.get_json(golive.DRY_RUN_KEY)
    assert last["ok"] is True and last["errors"] == []
    go(w)
    offload(w, "g3")
    assert w.e.svc.db.get_json(golive.DRY_RUN_KEY) == last


def test_a_dry_cleaner_run_counts_as_a_dry_run(w):
    w.e.make("Games", "big", {"x.bin": 8_000_000})
    r = w.e.svc.handle("make-room", {"bytes": w.e.svc.ctx.free_bytes() + 4_000_000})
    w.e.svc.run_jobs()
    assert w.e.svc._job(r["job"]).state == "done"
    last = w.e.svc.db.get_json(golive.DRY_RUN_KEY)
    assert last["ok"] and last["kind"] == "cleaner" and last["files"] == 1
    assert go(w)["live"]


def test_an_offline_dry_run_is_not_recorded_until_it_finishes(w):
    c = w.e.make("Games", "g1", {"a.bin": 1000})
    r = w.e.svc.handle("offload", {"container": c["id"], "force": True})
    w.e.fd.offline = True
    w.e.svc.run_jobs()
    assert w.e.svc._job(r["job"]).state == "waiting_network"
    assert w.e.svc.db.get_json(golive.DRY_RUN_KEY) is None
    w.e.fd.offline = False
    w.e.clock.advance(seconds=31)
    w.e.svc.run_jobs()
    assert w.e.svc.db.get_json(golive.DRY_RUN_KEY)["ok"]


def test_the_installed_unit_counts_when_there_is_no_repo_beside_the_package(w, monkeypatch):
    dry_run(w)
    break_unit_file(w)
    home = os.path.join(w.d, "cfg-home")
    monkeypatch.setenv("XDG_CONFIG_HOME", home)
    assert "missing" in refusal(w)["unit file"]
    os.makedirs(os.path.join(home, "systemd", "user"))
    with open(os.path.join(home, "systemd", "user", "hotswapd.service"), "w") as fh:
        fh.write("[Service]\n")
    assert go(w)["live"]


# ---- revoke ------------------------------------------------------------------------------------------------------------------
def test_revoke_returns_to_dry_run_at_once(w):
    dry_run(w)
    c2 = dry_run(w, "g2")
    go(w)
    queued = w.e.svc.handle("offload", {"container": "g2", "force": True})["job"]
    r = go(w, revoke=True)
    assert r["revoked"] and r["mode"] == "dry-run" and r["config_changed"] and r["stopped_jobs"] == [queued]
    assert record(w) is None and file_mode(w) == "dry-run" and w.e.svc.cfg.mode.mode == "dry-run"
    w.e.svc.run_jobs()
    assert w.e.svc._job(queued).state == "cancelled" and os.path.exists(os.path.join(c2["path"], "a.bin"))
    assert offload(w, "g2")["dry_run"] is True and os.path.exists(os.path.join(c2["path"], "a.bin"))
    assert go(w, revoke=True)["revoked"] is False
    assert go(w)["live"], "and it can go live again"


def test_revoke_during_a_running_offload_stops_the_deletes(w, monkeypatch):
    c = dry_run(w)
    go(w)
    real = w.e.svc.offload_engine._one
    deleted = []

    def one(cont, f, live, *, delete=True):
        out = real(cont, f, live, delete=delete)
        if delete:
            deleted.append(f["rel"])
            go(w, revoke=True)                      # arrives while the delete loop is running
        return out
    monkeypatch.setattr(w.e.svc.offload_engine, "_one", one)
    res = offload(w, "g1")
    assert len(deleted) == 1 and res["files"] == 1 and len(res["cancelled"]) == 2
    states = {k: v for k, v in w.e.files("g1").items() if k.endswith(".bin")}      # not the id marker
    assert sorted(states.values()) == ["EVICTED", "SYNCED", "SYNCED"]
    assert not w.e.svc.ctx.journal.unfinished()
    monkeypatch.undo()
    go(w)                                           # nothing was left half done: it may go live again
    w.e.restore("g1")
    assert sorted(os.listdir(c["path"]))[-3:] == ["a.bin", "b.bin", "c.bin"]


def test_reload_to_dry_run_during_a_running_offload_also_stops_the_deletes(w, monkeypatch):
    dry_run(w)
    go(w)
    real = w.e.svc.offload_engine._one

    def one(cont, f, live, *, delete=True):
        out = real(cont, f, live, delete=delete)
        if delete:
            golive.rewrite_mode(w.e.svc.config_path, "dry-run")
            w.e.svc.handle("reload", {})
        return out
    monkeypatch.setattr(w.e.svc.offload_engine, "_one", one)
    assert offload(w, "g1")["files"] == 1


def test_revoke_works_even_if_the_config_file_is_broken(w):
    dry_run(w)
    go(w)
    break_config_invalid(w)
    r = go(w, revoke=True)
    assert r["revoked"] and r["problem"] and record(w) is None and w.e.svc.cfg.mode.mode == "dry-run"


# ---- restarts and reloads: live needs the record AND the line --------------------------------------------------------------------
def daemon_mode(w):
    from hotswap.daemon import Daemon
    path = w.e.svc.config_path
    w.srv.stop()
    w.e.svc.close()
    d = Daemon(path, remote=w.e.fd, service_kwargs={"clock": w.e.clock, "space_fn": w.e.space, "handles_fn": w.e.handles,
                                                    "ismount_fn": lambda p: True})
    d.start()
    try:
        return d.svc.cfg.mode.mode, [n["message"] for n in d.svc.handle("notices", {})["notices"] if n["kind"] == "live_refused"]
    finally:
        d.stop()


def test_a_restart_stays_live(w):
    dry_run(w)
    go(w)
    assert daemon_mode(w) == ("live", [])


@pytest.mark.expects_dry_run
def test_a_restart_after_pointing_the_config_elsewhere_is_dry_run(w):
    dry_run(w)
    go(w)
    write_config(w, mode="live", area={"drive_remote": "fake:SomewhereElse"})
    mode, why = daemon_mode(w)
    assert mode == "dry-run" and "different drive_remote" in why[0]


def test_reload_refuses_live_for_a_different_remote_and_keeps_the_old_settings(w):
    dry_run(w)
    go(w)
    write_config(w, mode="live", area={"drive_remote": "fake:SomewhereElse"})
    with pytest.raises(HotswapError) as x:
        w.e.svc.handle("reload", {})
    assert x.value.code == "bad_config" and w.e.svc.cfg.area.drive_remote == "fake:HotSwap"


@pytest.mark.expects_dry_run
def test_a_hand_written_live_line_without_a_record_is_refused(w):
    write_config(w, mode="live")
    with pytest.raises(HotswapError):
        w.e.svc.handle("reload", {})
    assert w.e.svc.cfg.mode.mode == "dry-run"
    assert daemon_mode(w)[0] == "dry-run"


def test_a_record_alone_does_not_make_it_live(w):
    dry_run(w)
    go(w)
    golive.rewrite_mode(w.e.svc.config_path, "dry-run")
    assert daemon_mode(w)[0] == "dry-run"


# ---- the one-line config edit --------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text", [
    '[mode]\nmode = "dry-run"\n', "[mode]\n  mode='dry-run' # keep me\n[log]\nlog_keep_days = 3\n", "[mode]\n",
    '[area]\nmount = "/x"\n', "", '[area]\nmount = "/x"', '# mode = "observe"\n[mode] # the mode\nmode = "dry-run"',
])
def test_set_mode_changes_only_the_mode(text):
    new = golive.set_mode_in_text(text, "live")
    want = tomllib.loads(text)
    want.setdefault("mode", {})["mode"] = "live"
    assert tomllib.loads(new) == want
    for line in text.splitlines():
        if line.strip().startswith("#"):
            assert line in new


@pytest.mark.parametrize("text", ['mode.mode = "dry-run"\n', 'mode = { mode = "dry-run" }\n', 'mode = "x"\n'])
def test_set_mode_refuses_what_it_cannot_edit_safely(text):
    with pytest.raises(ValueError):
        golive.set_mode_in_text(text, "live")


def test_rewrite_keeps_a_symlinked_config_and_its_permissions(w):
    real = w.e.svc.config_path
    os.chmod(real, 0o600)
    alias = os.path.join(w.d, "alias.toml")
    os.symlink(real, alias)
    assert golive.rewrite_mode(alias, "live")
    assert os.path.islink(alias) and os.stat(real).st_mode & 0o777 == 0o600 and file_mode(w) == "live"


# ---- the command line ------------------------------------------------------------------------------------------------------------------
def test_the_command_line(w, capsys):
    def run(*args):
        rc = cli.main(["--socket", w.e.paths.socket, "go-live", *args])
        cap = capsys.readouterr()
        return rc, cap.out, cap.err
    rc, out, err = run()
    assert rc == 1 and "go-live refused" in err and "dry-run:" in err and "[preflight_failed]" in err
    rc, out, _ = run("--check")
    assert rc == 0 and "FAIL dry-run" in out and "not ready" in out
    dry_run(w)
    rc, out, _ = run()
    assert rc == 0 and "now LIVE" in out and "evictions are real" in out and "hooks now run automatically" in out
    rc, out, _ = run("--revoke")
    assert rc == 0 and "mode is now dry-run" in out
    with pytest.raises(SystemExit):
        run("--revoke", "--check")
    capsys.readouterr()
    rc = cli.main(["--socket", os.path.join(w.d, "nobody.sock"), "go-live", "--revoke"])
    assert rc == 3 and 'mode = "dry-run"' in capsys.readouterr().err


# ---- hooks in the three modes (D28) ------------------------------------------------------------------------------------------------------
def runs(w):
    return w.e.svc.db.scalar("SELECT COUNT(*) FROM hook_runs", (), 0)


def planned(w):
    return [x for x in w.e.svc.handle("log", {"kind": "hook", "limit": 100})["entries"] if "would run" in x["summary"]]


def entry(w, c):
    return os.path.join(w.e.paths.applications_dir, f"hotswap-{c['id'][:8]}-metro.desktop")


def launchers(w, xdg):
    d = os.path.join(xdg, "data", "applications")
    return sorted(os.listdir(d)) if os.path.isdir(d) else []


def exercise(w):
    """Everything that fires hooks automatically."""
    w.e.svc.tick(force_scan=True)
    w.e.svc.hooks_reconcile(force_watch=True)
    w.e.svc.run_jobs()


def test_observe_runs_no_hook(w, xdg):
    c = metro(w, name="metro")
    w.e.svc.ctx.set_config(w.e.svc.cfg.with_changes(mode={"mode": "observe"}))
    exercise(w)
    for event, why in (("offboard", "offload"), ("onboard", "restore")):
        assert w.e.svc.ctx.hooks.fire(c["id"], event, why)["ran"] is False
    assert runs(w) == 0 and launchers(w, xdg) == [] and not os.path.lexists(link(w)) and planned(w)


def test_dry_run_runs_no_hook_even_for_an_offload(w, xdg):
    c = metro(w, name="metro")
    r = w.e.svc.handle("offload", {"container": "metro", "force": True})
    w.e.svc.run_jobs()
    assert w.e.svc._job(r["job"]).result["dry_run"]
    exercise(w)
    assert w.e.svc.ctx.hooks.fire(c["id"], "onboard", "restore") == {"ran": False, "skipped": "plan_only"}
    assert runs(w) == 0 and launchers(w, xdg) == [] and not os.path.lexists(link(w)) and planned(w)


def test_live_runs_hooks_by_itself_and_stops_after_revoke(w, xdg):
    c = metro(w, name="metro")
    dry_run(w, "other")
    exercise(w)
    assert runs(w) == 0
    r = go(w)
    assert "metro" in r["changes"][-1]
    exercise(w)                                                    # nobody runs `hook run`: the reconciler does it
    assert runs(w) == 1 and os.path.exists(entry(w, c)) and os.path.islink(link(w))
    assert w.e.paths.applications_dir == os.path.join(xdg, "data", "applications") and len(launchers(w, xdg)) == 1
    offload(w, "metro")
    assert runs(w) == 2 and not os.path.exists(entry(w, c)), "offboard ran on the offload"
    w.e.restore("metro")
    assert runs(w) == 3 and os.path.exists(entry(w, c)), "onboard ran after the restore"
    go(w, revoke=True)
    n = runs(w)
    offload(w, "metro")
    exercise(w)
    assert runs(w) == n and os.path.exists(entry(w, c))
