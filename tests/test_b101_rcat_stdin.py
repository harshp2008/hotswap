"""B101: `rclone rcat` with more than a pipe's worth of input hung until the call's time limit.

`RcloneRemote._wait` waits in steps of at most 1 s (to check the stop flag and probe the remote). On a step that timed
out it called `communicate(None, ...)` again, and CPython then never writes the rest of the input nor closes stdin (it
registers stdin for writing only when `input` is given, and refuses it on a second call). rclone takes more than 1 s to
start, so any input larger than the 64 KiB pipe buffer, such as the manifest of a container with ~600 files or more,
was cut off: `rcat` waited for the end of its input until `timeout_s` (1 h). Found by the real-Drive campaign on
31 December (a container of 1000 small files). Fix: a thread feeds stdin and closes it; the wait loop only reads.
"""
import os
import stat
import sys
import time

import pytest

from hotswap.rclone import Offline, RcloneRemote

FAKE = r'''#!{py}
import sys, time, os
args = sys.argv[1:]
if args and args[0] == "rcat":
    time.sleep({delay})                       # rclone's start-up: longer than one step of the wait loop
    data = sys.stdin.buffer.read()            # rcat reads to the end of its input
    with open({out!r}, "wb") as fh:
        fh.write(data)
    sys.exit(0)
if args and args[0] == "lsf":                 # the probe: the remote answers
    sys.exit(0)
sys.exit(0)
'''


def fake_rclone(tmp_path, delay=1.6):
    out = tmp_path / "received.bin"
    p = tmp_path / "rclone"
    p.write_text(FAKE.format(py=sys.executable, delay=delay, out=str(out)))
    p.chmod(p.stat().st_mode | stat.S_IXUSR)
    return str(p), out


@pytest.mark.parametrize("size", [10, 64 * 1024 - 1, 64 * 1024 + 1, 300 * 1024, 3 * 1024 * 1024])
def test_rcat_hands_over_all_input_whatever_its_size(tmp_path, size):
    binary, out = fake_rclone(tmp_path)
    r = RcloneRemote("fake:base", binary=binary, timeout_s=20, watch_after_s=5)
    data = os.urandom(size)
    t0 = time.monotonic()
    r.write_bytes("x/manifest.json", data)
    assert out.read_bytes() == data
    assert time.monotonic() - t0 < 15


def test_rcat_that_never_reads_still_ends_at_the_time_limit(tmp_path):
    """A stuck rclone (never reads stdin) is still ended at timeout_s, and the feeding thread does not hang the caller."""
    p = tmp_path / "rclone"
    p.write_text(f"#!{sys.executable}\nimport sys, time\nif sys.argv[1] == 'lsf': sys.exit(0)\ntime.sleep(60)\n")
    p.chmod(p.stat().st_mode | stat.S_IXUSR)
    r = RcloneRemote("fake:base", binary=str(p), timeout_s=3, watch_after_s=60)
    t0 = time.monotonic()
    with pytest.raises(Offline):
        r.write_bytes("x/m.json", os.urandom(1024 * 1024))
    assert time.monotonic() - t0 < 10


def test_rcat_that_dies_early_is_an_error_not_a_hang(tmp_path):
    """rclone exits before reading its input (bad flag, no token): a RemoteError, at once; no BrokenPipe escapes."""
    p = tmp_path / "rclone"
    p.write_text(f"#!{sys.executable}\nimport sys\nsys.stderr.write('Failed to create file system\\n')\nsys.exit(1)\n")
    p.chmod(p.stat().st_mode | stat.S_IXUSR)
    r = RcloneRemote("fake:base", binary=str(p), timeout_s=20)
    t0 = time.monotonic()
    with pytest.raises(Exception) as e:
        r.write_bytes("x/m.json", os.urandom(2 * 1024 * 1024))
    assert "BrokenPipe" not in type(e.value).__name__
    assert time.monotonic() - t0 < 10
