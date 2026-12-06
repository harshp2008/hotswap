"""The systemd user unit and the pre-launch helper are files in the repo; nothing installs them."""
import configparser
import os
import shutil
import subprocess
import tempfile

import pytest

from tests.conftest import sandbox_root

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UNIT = os.path.join(ROOT, "packaging", "systemd", "hotswapd.service")
HELPER = os.path.join(ROOT, "packaging", "bin", "hotswap-before-launch")


def load_unit():
    cp = configparser.ConfigParser(strict=False, interpolation=None)
    cp.optionxform = str
    cp.read(UNIT)
    return cp


def test_unit_has_the_settings_the_daemon_relies_on():
    u = load_unit()
    s = u["Service"]
    assert s["Type"] == "notify" and s["NotifyAccess"] == "main", "hotswapd sends READY=1 (daemon.sd_notify)"
    assert s["ExecStart"] == "%h/.local/bin/hotswapd"
    assert s["Restart"] == "on-failure" and s["KillSignal"] == "SIGTERM"
    assert int(s["TimeoutStopSec"]) >= 60, "a running offload batch needs time to finish and re-lock"
    assert s["NoNewPrivileges"] == "yes"
    assert u["Install"]["WantedBy"] == "default.target", "a user unit"
    assert "network-online.target" in u["Unit"]["After"]
    text = open(UNIT).read()
    assert "sudo" not in [ln.split()[0] for ln in text.splitlines() if ln and not ln.startswith("#") and ln.split()]


def test_unit_passes_systemd_analyze_verify_on_a_sandbox_copy():
    exe = shutil.which("systemd-analyze")
    if not exe:
        pytest.skip("systemd-analyze not available")
    d = tempfile.mkdtemp(prefix="unit-", dir=sandbox_root())
    daemon = os.path.join(d, "hotswapd")
    open(daemon, "w").write("#!/bin/sh\nexit 0\n")
    os.chmod(daemon, 0o755)
    copy = os.path.join(d, "hotswapd.service")
    open(copy, "w").write(open(UNIT).read().replace("%h/.local/bin/hotswapd", daemon))
    r = subprocess.run([exe, "verify", copy], capture_output=True, text=True, timeout=60)
    bad = [ln for ln in (r.stdout + r.stderr).splitlines()
           if ln.strip() and "hotswapd.service" in ln and ("Unknown" in ln or "error" in ln.lower() or "Failed" in ln)]
    assert not bad, (r.returncode, r.stdout, r.stderr)


def test_helper_passes_its_argument_to_hotswap_run(tmp_path_factory):
    d = tempfile.mkdtemp(prefix="helper-", dir=sandbox_root())
    log = os.path.join(d, "args")
    shim = os.path.join(d, "hotswap")
    open(shim, "w").write(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{log}"\n')
    os.chmod(shim, 0o755)
    env = dict(os.environ, PATH=d + os.pathsep + os.environ["PATH"])
    env.pop("HOTSWAP_CONTAINER", None)
    r = subprocess.run([HELPER, "/some/game/dir"], env=env, capture_output=True, text=True)
    assert r.returncode == 0 and open(log).read().split() == ["run", "/some/game/dir", "--", "true"]
    r = subprocess.run([HELPER], env=env, capture_output=True, text=True)
    assert r.returncode == 64 and "usage" in r.stderr
