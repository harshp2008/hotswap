"""The control socket: mode 0600, JSON lines, event stream, error codes, CLI as a client."""
import json
import os
import stat
import subprocess
import sys

import pytest

from hotswap.api import ApiServer, Client
from tests.harness.env import MB, Env


@pytest.fixture
def served():
    e = Env(name="api")
    e.start()
    e.add_collection("Games")
    srv = ApiServer(e.svc, e.paths.socket)
    srv.start()
    yield e, srv
    srv.stop()


def test_socket_is_0600_and_status_works(served):
    e, srv = served
    assert stat.S_IMODE(os.stat(e.paths.socket).st_mode) == 0o600
    with Client(e.paths.socket) as c:
        r = c.call("status")
        assert r["daemon_state"] == "READY" and r["mode"] == "live"


def test_unknown_command_and_bad_json(served):
    e, _ = served
    with Client(e.paths.socket) as c:
        r = c.request("frobnicate")
        assert not r["ok"] and r["error"]["code"] == "unknown_command"
        c.f.write(b"this is not json\n")
        msg = json.loads(c.f.readline())
        assert msg["ok"] is False and msg["error"]["code"] == "bad_request"
        assert c.call("status")                      # the connection survives


def test_client_cannot_claim_auto(served):
    e, _ = served
    e.make("Games", "g1", {"a": 1 * MB})
    with Client(e.paths.socket) as c:
        c.call("keep", {"container": "g1"}, who="auto")
    ents = e.svc.handle("log", {"kind": "pin"})["entries"]
    assert ents and all(x["who"] != "auto" for x in ents)


def test_events_are_streamed(served):
    e, _ = served
    e.make("Games", "g1", {"a": 2 * MB})
    with Client(e.paths.socket) as c:
        c.call("subscribe")
        c.call("offload", {"container": "g1", "force": True, "wait": 30})
        evs = [x["event"] for x in c.events]
        assert "job" in evs or "state" in evs or "progress" in evs, c.events


def test_errors_carry_codes(served):
    e, _ = served
    e.make("Games", "g1", {"a": 1 * MB})
    with Client(e.paths.socket) as c:
        r = c.request("restore", {"container": "nope"})
        assert not r["ok"] and r["error"]["code"]
        r = c.request("offload", {"container": "g1"})       # idle 40d >= 30d => fine; but not forced
        assert r["ok"] or r["error"]["code"] in ("confirm_required", "active")


def test_cli_roundtrip(served):
    e, _ = served
    env = dict(os.environ, HOTSWAP_SOCKET=e.paths.socket)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-m", "hotswap.cli", "--json", "status"], capture_output=True, text=True, env=env, cwd=root)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["ok"] is True
    r = subprocess.run([sys.executable, "-m", "hotswap.cli", "list"], capture_output=True, text=True, env=env, cwd=root)
    assert r.returncode == 0, r.stderr


def test_cli_without_daemon_says_so():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-m", "hotswap.cli", "--socket", "/nonexistent/x.sock", "status"],
                       capture_output=True, text=True, cwd=root)
    assert r.returncode == 3 and "not running" in r.stderr


def test_tree_and_list_work_on_a_locked_container(served):
    e, _ = served
    e.make("Games", "g1", {"a": 1000, "sub/b": 2000, "sub/deep/c": 3000})
    e.offload("g1")
    with Client(e.paths.socket) as c:
        top = c.call("tree", {"container": "g1"})
        names = [x["name"] for x in top["entries"]]
        assert names == ["sub", "a"], names                      # dirs first, markers hidden
        assert top["locked"] and top["state"] == "OFFLOADED"
        sub = c.call("tree", {"container": "g1", "prefix": "sub"})
        assert [x["name"] for x in sub["entries"]] == ["deep", "b"]
        assert c.call("tree", {})["collections"][0]["containers"][0]["name"] == "g1"
        assert c.call("list", {})["containers"][0]["state"] == "OFFLOADED"
