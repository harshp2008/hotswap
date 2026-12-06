"""The real /proc scan (no fakes): a process with an open file, one with its cwd inside, and a quiet folder."""
import os
import subprocess
import sys
import tempfile
import time

from hotswap.lock import open_handles
from tests.conftest import sandbox_root


def _wait_for(pred, secs=5.0):
    end = time.time() + secs
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.05)
    return False


def test_open_file_and_cwd_are_seen_and_release_is_noticed():
    base = tempfile.mkdtemp(prefix="hnd-", dir=sandbox_root())
    busy = os.path.join(base, "busy")
    quiet = os.path.join(base, "quiet")
    cwdd = os.path.join(base, "cwd")
    for d in (busy, quiet, cwdd):
        os.makedirs(d)
    target = os.path.join(busy, "game.dat")
    open(target, "wb").write(b"x" * 100)
    code = "import sys,time\nf=open(sys.argv[1],'rb')\nprint('ready',flush=True)\ntime.sleep(60)\n"
    p1 = subprocess.Popen([sys.executable, "-c", code, target], stdout=subprocess.PIPE, text=True)
    p2 = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(60)"], cwd=cwdd)
    try:
        assert p1.stdout.readline().strip() == "ready"
        assert _wait_for(lambda: any(h.pid == p1.pid for h in open_handles(busy)))
        assert _wait_for(lambda: any(h.pid == p2.pid for h in open_handles(cwdd)))
        assert open_handles(quiet) == []
        assert not any(h.pid == os.getpid() for h in open_handles(busy)), "the daemon itself is not a game"
        p1.kill()
        p1.wait()
        assert _wait_for(lambda: not any(h.pid == p1.pid for h in open_handles(busy)))
    finally:
        for p in (p1, p2):
            if p.poll() is None:
                p.kill()
                p.wait()
