"""Phase 5: pins in every form (DB, `.hotswap-keep`, `keep_paths`, `keep = true`) and the CLI, sub-command by sub-command."""
import json
import os

import pytest

from hotswap import cli
from hotswap.api import ApiServer
from hotswap.errors import HotswapError
from hotswap.lock import window
from tests.harness.env import MB, Env


def code(fn, *a, **k):
    try:
        fn(*a, **k)
    except HotswapError as x:
        return x.code
    return None


@pytest.fixture
def e():
    env = Env(name="pins")
    env.start()
    env.add_collection("Games")
    return env


# ---- pins -------------------------------------------------------------------------------------------------------------
def test_marker_created_by_hand_pins_in_the_database(e):
    c = e.make("Games", "g1", {"a": 1 * MB})
    open(os.path.join(c["path"], ".hotswap-keep"), "w").close()
    e.svc.handle("scan", {})
    d = e.container("g1")
    assert d["pinned"] and d["pin_source"] == "marker"
    assert code(e.offload, "g1") == "pinned"


def test_deleted_marker_is_recreated_and_the_pin_stays(e):
    c = e.make("Games", "g1", {"a": 1 * MB})
    e.svc.handle("keep", {"container": "g1"})
    marker = os.path.join(c["path"], ".hotswap-keep")
    assert os.path.exists(marker)
    os.unlink(marker)
    e.svc.handle("scan", {})
    assert e.container("g1")["pinned"] and os.path.exists(marker)
    e.svc.handle("unkeep", {"container": "g1"})
    assert not os.path.exists(marker) and not e.container("g1")["pinned"]


def test_pin_from_keep_paths_cannot_be_removed_by_unkeep_and_goes_away_with_the_config(e):
    c = e.make("Games", "g1", {"a": 1 * MB})
    cfg = e.cfg.with_changes(keep={"keep_paths": [c["path"]]})
    e.svc.ctx.set_config(cfg)
    e.svc.handle("scan", {})
    d = e.container("g1")
    assert d["pinned"] and d["pin_source"] == "config"
    assert code(e.svc.handle, "unkeep", {"container": "g1"}) == "pinned_by_config"
    e.svc.ctx.set_config(e.cfg.with_changes(keep={"keep_paths": []}))
    e.svc.handle("scan", {})
    assert not e.container("g1")["pinned"]


def test_keep_true_in_the_container_toml_pins_and_unkeep_points_at_the_file(e):
    c = e.make("Games", "g1", {"a": 1 * MB, ".hotswap.toml": b"keep = true\n"})
    e.svc.handle("scan", {})
    d = e.container("g1")
    assert d["pinned"] and d["pin_source"] == "toml"
    assert code(e.svc.handle, "unkeep", {"container": "g1"}) == "pinned_by_toml"


def test_pinning_an_offloaded_container_keeps_it_locked_and_writes_the_marker_after_restore(e):
    c = e.make("Games", "g1", {"a": 1 * MB})
    e.offload("g1")
    e.svc.handle("keep", {"container": "g1"})
    assert e.container("g1")["pinned"] and (os.stat(c["path"]).st_mode & 0o777) == 0, "pinning must not unlock"
    e.restore("g1")
    e.svc.handle("scan", {})
    assert os.path.exists(os.path.join(c["path"], ".hotswap-keep")) and e.container("g1")["pinned"]


def test_pinned_container_survives_a_rename_and_is_never_a_cleaner_victim(e):
    c = e.make("Games", "g1", {"a": 4 * MB})
    e.make("Games", "g2", {"a": 4 * MB})
    e.svc.handle("keep", {"container": "g1"})
    new = os.path.join(e.area, "Games", "g1-renamed")
    os.rename(c["path"], new)
    e.svc.handle("scan", {})
    assert e.container("g1-renamed")["pinned"]
    e.clock.advance(days=60)
    e.svc.handle("make-room", {"gb": 0.0625 - 0.0001, "wait": 60})
    assert e.container("g1-renamed")["state"] == "LOCAL" and e.container("g2")["state"] == "OFFLOADED"


def test_pin_of_unknown_container_and_double_pin(e):
    e.make("Games", "g1", {"a": 1000})
    assert code(e.svc.handle, "keep", {"container": "nope"}) == "not_found"
    e.svc.handle("keep", {"container": "g1"})
    assert e.svc.handle("keep", {"container": "g1"}).get("unchanged") is True


# ---- the CLI: every sub-command ------------------------------------------------------------------------------------------
@pytest.fixture
def served(e):
    c = e.make("Games", "g1", {"a.bin": 1 * MB, "sub/b.bin": 5000})
    e.make("Games", "g2", {"a.bin": 1000})
    srv = ApiServer(e.svc, e.paths.socket)
    srv.start()
    yield e, srv, c
    srv.stop()


def run_cli(e, capsys, *args, json_out=True):
    argv = ["--socket", e.paths.socket] + (["--json"] if json_out else []) + [str(a) for a in args]
    rc = cli.main(argv)
    cap = capsys.readouterr()
    return rc, cap.out, cap.err


def test_every_cli_subcommand_is_exercised(served, capsys, monkeypatch):
    e, srv, c = served
    execs = []
    monkeypatch.setattr(os, "execvp", lambda f, a: execs.append((f, list(a))))      # `run` would replace pytest itself
    sub = cli._parser()._subparsers._group_actions[0].choices
    rc, out, err = run_cli(e, capsys, "status")
    assert rc == 0 and json.loads(out)["result"]["daemon_state"] == "READY"
    covered = {"status"}

    def ok(*args, want=0):
        covered.add(args[0])
        rc, out, err = run_cli(e, capsys, *args)
        assert rc == want, (args, rc, out, err)
        return json.loads(out) if out.strip() else {}

    ok("list")
    assert [x["name"] for x in ok("list", "--collection", "Games")["result"]["containers"]] == ["g1", "g2"]
    ok("tree")
    assert any(x["name"] == "a.bin" for x in ok("tree", "g1")["result"]["entries"])
    ok("detail", "g1")
    ok("notices")
    ok("preflight", c["path"], want=0)
    ok("keep", "g1")
    assert ok("list", "--state", "LOCAL")["result"]["containers"][0]["pinned"] in (True, False)
    ok("unkeep", "g1")
    ok("touch", "g1")
    ok("scan")
    ok("sync", "g1")
    ok("sync")
    ok("jobs")
    ok("doctor")
    assert ok("verify", "g1")["result"]["result"]["ok"] is True      # its own tests: test_integrity_verify.py
    assert ok("verify", "--all")["result"]["result"]["ok"] is True
    assert ok("steam", "list", "--steam-root", os.path.join(e.root, "no-steam")) == []     # its own tests: test_steam.py
    cfgp = os.path.join(e.root, "reload.toml")                # a real file: with none, reload would load the DEFAULT config
    open(cfgp, "w").write(f'[area]\nmount = "{e.area}"\nsize_gb = {e.capacity / (1 << 30)}\ndrive_remote = "fake:HotSwap"\n'
                          'require_mountpoint = false\n[mode]\nmode = "live"\n[eviction]\nlow_free_gb = 0.0078\n'
                          'target_free_gb = 0.0156\nmax_txn_gb = 0.0375\nmax_container_gb = 0.0375\n[restore]\nreserve_extra_gb = 0.0\n'
                          '[activity]\nrecent_change_minutes = 10\n'
                          f'[paths]\ndb = "{e.paths.db}"\nstate_dir = "{e.paths.state_dir}"\nsocket = "{e.paths.socket}"\n'
                          f'lock_file = "{e.paths.lock_file}"\n')
    e.svc.config_path = cfgp
    ok("reload")
    ok("log")
    ok("history-list", "g1")
    ok("rebuild", "--dry")
    ok("make-room", "--gb", "0.001")
    r = ok("offload", "g1", "--force")
    assert r["result"]["state"] == "done"
    assert e.container("g1")["state"] == "OFFLOADED"
    ok("job", r["result"]["job"])
    ok("cancel", want=1)                                     # nothing to cancel is a refusal, not a crash
    ok("restore", "g1")
    assert e.container("g1")["state"] == "LOCAL"
    ok("run", "g1", "--", "true")                            # hotswap run: container is local -> starts at once
    assert execs == [("true", ["true"])]
    ents = ok("log", "--kind", "pin")["result"]["entries"]
    covered.add("undo")
    rc, out, err = run_cli(e, capsys, "undo", ents[0]["id"] if ents else 0)
    assert rc in (0, 1)
    ok("history-restore", "g1", "--path", "a.bin", want=1)   # nothing in history yet: refused with a message
    ok("resolve", "g1", "--action", "restore", want=1)       # nothing to resolve
    ok("unregister", "g2")
    ok("register", e.make("Games", "g3", {"x": 10}, register=False)["path"])
    assert ok("scan-stats", c["path"])["files"] >= 1          # local, no daemon needed; its own tests: test_scan_stats.py
    # watch blocks by design (event stream) and setup-area has its own tests (test_setup_area.py)
    # `hook` has its own tests in test_hooks.py (the CLI test, and a real `hotswap` process inside the scripts)
    # `go-live` has its own tests in test_golive.py
    assert set(sub) - covered <= {"watch", "setup-area", "hook", "go-live"}, set(sub) - covered


def test_human_output_for_status_list_and_log(served, capsys):
    e, srv, c = served
    for cmd in ("status", "list", "log"):
        rc, out, err = run_cli(e, capsys, cmd, json_out=False)
        assert rc == 0 and out.strip(), (cmd, out, err)
    assert "g1" in run_cli(e, capsys, "list", json_out=False)[1]


def test_cli_refusal_prints_code_and_exits_1(served, capsys):
    e, srv, c = served
    rc, out, err = run_cli(e, capsys, "offload", "nope", json_out=False)
    assert rc == 1 and "[not_found]" in err
    e.svc.handle("keep", {"container": "g1"})
    rc, out, err = run_cli(e, capsys, "offload", "g1", "--force", json_out=False)
    assert rc == 1 and "[pinned]" in err
    rc, out, err = run_cli(e, capsys, "run", "g1", json_out=False)           # no command
    assert rc == 1 and "no command" in err
