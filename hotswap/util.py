"""Small shared helpers: units, hashing, atomic writes, clock."""
from __future__ import annotations

import calendar
import hashlib
import os
import time
from typing import Callable

GIB = 1 << 30
DAY = 86400.0


def gb(n: float) -> int:
    """Config GB -> bytes (1 GB = 1 GiB, see docs/DECISIONS.md D2)."""
    return int(n * GIB)


def human(n: float) -> str:
    n = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024 or unit == "TiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.2f} {unit}"
        n /= 1024
    return str(n)


def md5_file(path: str, bufsize: int = 1 << 20) -> str:
    h = hashlib.md5(usedforsecurity=False)
    with open(path, "rb") as fh:
        while True:
            b = fh.read(bufsize)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def md5_bytes(data: bytes) -> str:
    return hashlib.md5(data, usedforsecurity=False).hexdigest()


def fsync_dir(path: str) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write(path: str, data: bytes, mode: int = 0o644) -> None:
    """Write beside the target, fsync, rename, fsync the folder."""
    d = os.path.dirname(path) or "."
    tmp = os.path.join(d, f".{os.path.basename(path)}.tmp{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    fsync_dir(d)


class Clock:
    """Wall clock. Tests replace it with a controllable one."""

    def now(self) -> float:
        return time.time()


class FakeClock(Clock):
    def __init__(self, start: float = 1_800_000_000.0):
        self.t = float(start)

    def now(self) -> float:
        return self.t

    def advance(self, seconds: float = 0, *, days: float = 0, minutes: float = 0) -> None:
        self.t += seconds + days * DAY + minutes * 60

    def set(self, t: float) -> None:
        self.t = float(t)


def stat_sig(st: os.stat_result) -> tuple[int, int, int]:
    return (st.st_size, st.st_mtime_ns, st.st_ino)


def ts_name(t: float, seq: int) -> str:
    """Sortable history folder name: time plus a monotonic counter (clock jumps keep ordering)."""
    return time.strftime("%Y%m%d-%H%M%S", time.gmtime(t)) + f"-{seq:06d}"


def parse_ts_name(name: str) -> float | None:
    try:
        stamp, _seq = name.rsplit("-", 1)
        return float(calendar.timegm(time.strptime(stamp, "%Y%m%d-%H%M%S")))
    except Exception:
        return None


SpaceFn = Callable[[str], tuple[int, int]]  # mount -> (size_bytes, free_bytes)


def real_space(mount: str) -> tuple[int, int]:
    st = os.statvfs(mount)
    return st.f_blocks * st.f_frsize, st.f_bavail * st.f_frsize
