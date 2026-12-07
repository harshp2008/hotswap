"""Integrity campaign, Stage 3: SIGKILL the REAL daemon process at a seeded random moment of an offload or a restore.

The real `hotswap.daemon` process, the real CLI over its socket, the real rclone binary against a LOCAL FOLDER as the
"Drive", live mode on a throwaway area (the go-live record is written for that area's config before the daemon starts).
For each seed: register and sync a container of 24 files, start an offload (or a restore) without waiting, kill -9 the
daemon after a seeded delay inside the measured duration of that operation, start a new daemon (recovery), restore,
then `hotswap verify` must exit 0 and the full manifest must equal the original.

HOTSWAP_DAEMON_KILL_SEEDS=n   seeds per operation (default 3; the background campaign runs more)
HOTSWAP_DAEMON_KILL_BASE=n    first seed (default 0)
"""
import json
import os
import random
import signal
import subprocess
import sys
import tempfile
import time

import pytest

from hotswap import golive
from hotswap.area import init_area
from hotswap.config import load_config
from hotswap.db import Database
from tests.conftest import sandbox_root
from tests.harness import fidelity as F

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
N = int(os.environ.get("HOTSWAP_DAEMON_KILL_SEEDS", "3"))
BASE = int(os.environ.get("HOTSWAP_DAEMON_KILL_BASE", "0"))


def cli(w, *args, timeout=180):
    r = subprocess.run([sys.executable, "-m", "hotswap.cli", "--socket", w["sock"], "--json", *args],
                       capture_output=True, text=True, cwd=ROOT, env=dict(os.environ, PYTHONPATH=ROOT), timeout=timeout)
    try:
        out = json.loads(r.stdout) if r.stdout.strip() else {}
    except ValueError:
        out = {"raw": r.stdout}
    return r.returncode, out


def start(w):
    p = subprocess.Popen([sys.executable, "-m", "hotswap.daemon", "--config", w["cfg"]], cwd=ROOT, env=w["env"],
                         stdout=open(os.path.join(w["base"], "daemon.log"), "a"), stderr=subprocess.STDOUT)
    for _ in range(200):
        if os.path.exists(w["sock"]):
            rc, out = cli(w, "status")
            if rc == 0:
                w["proc"] = p
                return out
        if p.poll() is not None:
            pytest.fail("daemon exited: " + open(os.path.join(w["base"], "daemon.log")).read()[-2000:])
        time.sleep(0.05)
    p.kill()
    pytest.fail("daemon did not answer")


def kill(w):
    w["proc"].send_signal(signal.SIGKILL)
    w["proc"].wait(10)
    try:
        os.unlink(w["sock"])                       # a killed daemon leaves its socket file
    except FileNotFoundError:
        pass


def world(name):
    base = tempfile.mkdtemp(prefix=f"{name}-", dir=sandbox_root())
    area, drive, st = (os.path.join(base, x) for x in ("area", "drive", "st"))
    for d in (area, drive, st):
        os.makedirs(d)
    init_area(area, "killarea1")
    sock = os.path.join(base, "h.sock")
    cfg = os.path.join(base, "config.toml")
    open(cfg, "w").write(f'''
[area]
mount = "{area}"
size_gb = 0.25
drive_remote = "{drive}"
require_mountpoint = false
label = "killtest"
[mode]
mode = "live"
[eviction]
idle_days = 30
low_free_gb = 0.01
target_free_gb = 0.02
max_txn_gb = 0.2
max_container_gb = 0.2
[activity]
settle_minutes = 0
[sync]
batch_files = 6
[paths]
db = "{st}/state.db"
state_dir = "{st}/state"
cache_dir = "{st}/cache"
socket = "{sock}"
lock_file = "{base}/d.lock"
''')
    c = load_config(cfg, live_allowed=True)
    db = Database(os.path.join(st, "state.db"))
    db.set_json(golive.RECORD_KEY, golive.make_record(c, time.time()))
    db.close()
    env = dict(os.environ, PYTHONPATH=ROOT)
    env.pop("HOTSWAP_REMOTE_BASE", None)
    w = dict(base=base, area=area, drive=drive, cfg=cfg, sock=sock, env=env)
    start(w)
    rc, out = cli(w, "status")
    assert out["result"]["mode"] == "live", out
    col = os.path.join(area, "Games")
    root = os.path.join(col, "hotswap-trial")
    rnd = random.Random(5)
    for i in range(24):
        F._write(os.path.join(root, f"d{i % 4}", f"f{i:02d}.bin"), rnd.randbytes(rnd.randint(1_000, 400_000)),
                 mtime_ns=F.PAST + i)
    os.symlink("d0/f00.bin", os.path.join(root, "link"))
    F._write(os.path.join(root, "bin/run"), b"#!/bin/sh\n", 0o755)
    rc, out = cli(w, "register", "--collection", col)
    assert rc == 0, out
    w["before"] = F.manifest(root)
    w["root"] = root
    rc, out = cli(w, "sync", "hotswap-trial")
    assert rc == 0, out
    return w


def finish_and_check(w):
    rc, out = cli(w, "restore", "hotswap-trial")
    for _ in range(30):
        rc, st = cli(w, "status", "hotswap-trial")
        c = st.get("result", {})
        state = c.get("state") or (c.get("containers") or [{}])[0].get("state")
        if state == "LOCAL":
            break
        time.sleep(0.5)
        cli(w, "restore", "hotswap-trial")
    rc, out = cli(w, "verify", "hotswap-trial")
    assert rc == 0, out
    diffs = F.compare(w["before"], F.manifest(w["root"]))
    assert diffs == [], diffs[:8]


def measured(w, op):
    t = time.time()
    rc, out = cli(w, op, "hotswap-trial", *(["--force", "--trial"] if op == "offload" else []))
    assert rc == 0 and out.get("state") in ("done", None) or out.get("result"), out
    return time.time() - t


@pytest.mark.parametrize("seed", range(BASE, BASE + N))
@pytest.mark.parametrize("op", ["offload", "restore"])
def test_sigkill_the_real_daemon_at_a_seeded_moment(op, seed):
    w = world(f"dk{seed}")
    try:
        rnd = random.Random(seed * 7919 + (op == "restore"))
        # calibration in this very world: one clean offload and restore, timed end to end (CLI start included)
        t_off = measured(w, "offload")
        t_res = measured(w, "restore")
        if op == "restore":
            measured(w, "offload")
        dur = t_off if op == "offload" else t_res
        delay = rnd.uniform(0.15 * dur, dur)        # inside the operation, after the CLI has reached the daemon
        args = [sys.executable, "-m", "hotswap.cli", "--socket", w["sock"], "--json", op, "hotswap-trial"] + \
            (["--force", "--trial"] if op == "offload" else [])
        req = subprocess.Popen(args, cwd=ROOT, env=dict(os.environ, PYTHONPATH=ROOT), stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL)
        time.sleep(delay)
        kill(w)
        req.wait(30)
        db = Database(os.path.join(w["base"], "st", "state.db"))
        left = {"open_txns": db.scalar("SELECT COUNT(*) FROM txns WHERE status='PLANNED'", (), 0),
                "states": dict(db.q("SELECT state, COUNT(*) FROM files GROUP BY state")),
                "container": db.scalar("SELECT state FROM containers WHERE name='hotswap-trial'")}
        db.close()
        start(w)                                    # recovery runs first
        finish_and_check(w)
        out = os.environ.get("HOTSWAP_DAEMON_KILL_OUT")
        if out:
            with open(out, "a") as fh:
                fh.write(json.dumps({"op": op, "seed": seed, "delay": round(delay, 3), "duration": round(dur, 3),
                                     "left": left, "ok": True}) + "\n")
    finally:
        if w.get("proc") and w["proc"].poll() is None:
            w["proc"].send_signal(signal.SIGTERM)
            try:
                w["proc"].wait(10)
            except subprocess.TimeoutExpired:
                w["proc"].kill()
