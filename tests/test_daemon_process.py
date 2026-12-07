"""The real daemon process + CLI + real rclone binary, with a LOCAL FOLDER as the 'Drive' and a throwaway area.
Default mode is dry-run; nothing here can reach /mnt/hotswap."""
import json
import os
import signal
import subprocess
import sys
import tempfile
import time

import pytest

from hotswap.area import init_area
from tests.conftest import sandbox_root

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def cli(sock, *args, expect_ok=True):
    r = subprocess.run([sys.executable, "-m", "hotswap.cli", "--socket", sock, "--json", *args],
                       capture_output=True, text=True, cwd=ROOT, env=dict(os.environ, PYTHONPATH=ROOT), timeout=120)
    out = json.loads(r.stdout) if r.stdout.strip() else {}
    if expect_ok:
        assert r.returncode == 0, (args, r.stdout, r.stderr)
    return out


@pytest.fixture
def daemon():
    base = tempfile.mkdtemp(prefix="dmn-", dir=sandbox_root())
    area, drive, st = (os.path.join(base, x) for x in ("area", "drive", "st"))
    for d in (area, drive, st):
        os.makedirs(d)
    init_area(area, "procarea1")
    sock = os.path.join(base, "h.sock")
    cfg = os.path.join(base, "config.toml")
    open(cfg, "w").write(f'''
[area]
mount = "{area}"
size_gb = 0.0625
drive_remote = "unused:HotSwap"
require_mountpoint = false
[mode]
mode = "dry-run"
[eviction]
idle_days = 30
low_free_gb = 0.0078
target_free_gb = 0.0156
max_txn_gb = 0.04
max_container_gb = 0.04
[activity]
settle_minutes = 0
[paths]
db = "{st}/state.db"
state_dir = "{st}/state"
cache_dir = "{st}/cache"
socket = "{sock}"
lock_file = "{base}/d.lock"
''')
    env = dict(os.environ, PYTHONPATH=ROOT, HOTSWAP_REMOTE_BASE=drive)
    p = subprocess.Popen([sys.executable, "-m", "hotswap.daemon", "--config", cfg], cwd=ROOT, env=env,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    for _ in range(100):
        if os.path.exists(sock):
            break
        if p.poll() is not None:
            pytest.fail("daemon exited: " + (p.stdout.read() if p.stdout else ""))
        time.sleep(0.1)
    else:
        p.kill()
        pytest.fail("daemon did not create its socket")
    yield dict(proc=p, sock=sock, area=area, drive=drive, cfg=cfg, env=env, base=base)
    if p.poll() is None:
        p.send_signal(signal.SIGTERM)
        try:
            p.wait(10)
        except subprocess.TimeoutExpired:
            p.kill()


def test_daemon_starts_in_dry_run_and_socket_is_private(daemon):
    assert (os.stat(daemon["sock"]).st_mode & 0o777) == 0o600
    st = cli(daemon["sock"], "status")["result"]
    assert st["dry_run"] is True and st["daemon_state"] == "READY"


def test_register_sync_with_real_rclone_and_dry_run_offload(daemon):
    s, area = daemon["sock"], daemon["area"]
    col = os.path.join(area, "Games")
    c1 = os.path.join(col, "g1")
    os.makedirs(c1)
    for name, n in (("a.bin", 300_000), ("sub/b.bin", 100_000)):
        os.makedirs(os.path.dirname(os.path.join(c1, name)), exist_ok=True)
        with open(os.path.join(c1, name), "wb") as fh:
            fh.write(os.urandom(n))
    c2 = os.path.join(col, "g2")
    os.makedirs(c2)
    open(os.path.join(c2, "x"), "w").write("x")
    assert cli(s, "preflight", c2)["result"]["errors"] == []
    cli(s, "register", "--collection", col)               # registers the collection; children are discovered
    rows = cli(s, "list")["result"]["containers"]
    assert "g1" in [x["name"] for x in rows], rows
    assert cli(s, "preflight", c1)["result"]["errors"], "an already registered folder must not be registered twice"
    cli(s, "sync", "g1")
    # the objects really are on the 'Drive' folder, uploaded by the rclone binary
    found = []
    for dp, _d, fs in os.walk(daemon["drive"]):
        found += [os.path.join(dp, f) for f in fs]
    assert any(f.endswith("a.bin") for f in found) and any(f.endswith(".hotswap-manifest.json") for f in found), found
    # dry-run: an offload is planned and logged, nothing is deleted locally
    # Stage 4 (D44): just synced, so inside the 6 h quiet window; --trial skips only that, and only in dry-run
    # (or for hotswap-trial when live)
    r = cli(s, "offload", "g1", "--force", expect_ok=False)
    assert r["error"]["code"] == "active", r
    r = cli(s, "offload", "g1", "--force", "--trial")
    assert os.path.exists(os.path.join(c1, "a.bin")) and os.path.exists(os.path.join(c1, "sub", "b.bin"))
    assert (os.stat(c1).st_mode & 0o777) != 0
    log = cli(s, "log")["result"]["entries"]
    assert any("dry-run" in e["summary"] for e in log), log
    h = cli(s, "history-list", "g1")["result"]
    assert "versions" in h


def test_second_daemon_refused_and_sigterm_is_clean(daemon):
    p2 = subprocess.run([sys.executable, "-m", "hotswap.daemon", "--config", daemon["cfg"]], cwd=ROOT, env=daemon["env"],
                        capture_output=True, text=True, timeout=30)
    assert p2.returncode != 0 and "already" in (p2.stdout + p2.stderr).lower()
    daemon["proc"].send_signal(signal.SIGTERM)
    assert daemon["proc"].wait(15) == 0
    assert not os.path.exists(daemon["sock"])


def test_live_mode_without_go_live_falls_back_to_dry_run(daemon):
    daemon["proc"].send_signal(signal.SIGTERM)
    daemon["proc"].wait(15)
    txt = open(daemon["cfg"]).read().replace('mode = "dry-run"', 'mode = "live"')
    open(daemon["cfg"], "w").write(txt)
    p = subprocess.Popen([sys.executable, "-m", "hotswap.daemon", "--config", daemon["cfg"]], cwd=ROOT, env=daemon["env"],
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        for _ in range(100):
            if os.path.exists(daemon["sock"]):
                break
            time.sleep(0.1)
        st = cli(daemon["sock"], "status")["result"]
        assert st["dry_run"] is True, "live must not be honoured without the go_live record"
    finally:
        p.send_signal(signal.SIGTERM)
        p.wait(15)


def test_cli_error_codes_for_the_user(daemon):
    r = cli(daemon["sock"], "restore", "does-not-exist", expect_ok=False)
    assert r["ok"] is False and r["error"]["code"] == "not_found"
