"""Small shared helpers: units, hashing, atomic writes, clock."""
from __future__ import annotations

import calendar
import hashlib
import os
import time

GIB = 1 << 30
DAY = 86400.0


def gb(n: float) -> int:
    """Config GB -> bytes (1 GB = 1 GiB, see docs/DECISIONS.md D2)."""
    return int(n * GIB)


def human(n: float) -> str:
    """A byte count for people."""
    n = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024 or unit == "TiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.2f} {unit}"
        n /= 1024
    return str(n)


def md5_file(path: str, bufsize: int = 1 << 20) -> str:
    """MD5 of a file."""
    h = hashlib.md5(usedforsecurity=False)
    with open(path, "rb") as fh:
        while True:
            b = fh.read(bufsize)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def md5_bytes(data: bytes) -> str:
    """MD5 of bytes."""
    return hashlib.md5(data, usedforsecurity=False).hexdigest()


def fsync_dir(path: str) -> None:
    """fsync a folder, so that names created or removed in it survive a crash."""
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
    """Wall clock, plus what tells real elapsed time from a changed wall clock. Tests replace it with a controllable
    one."""

    def now(self) -> float:
        """Wall-clock time."""
        return time.time()

    def boottime(self) -> float | None:
        """Seconds since boot, counting time in suspend (CLOCK_BOOTTIME). Setting the wall clock does not move it."""
        try:
            return time.clock_gettime(time.CLOCK_BOOTTIME)
        except (AttributeError, OSError):
            return None

    def monotonic(self) -> float:
        """Seconds on a clock that setting the date does not move, for intervals (D68): CLOCK_BOOTTIME (it counts
        suspend), else CLOCK_MONOTONIC. Only differences between two readings of one process mean anything."""
        b = self.boottime()
        return b if b is not None else time.monotonic()

    def boot_id(self) -> str:
        """Which boot `boottime` counts from; "" when it cannot be told."""
        try:
            with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as fh:
                return fh.read().strip()
        except (OSError, ValueError):
            return ""


class FakeClock(Clock):
    """`advance` is time that really passes (running or suspended: both clocks move). `step` and `set` change only the
    wall clock (someone sets it, an RTC fault); a negative `advance` is the same thing. `reboot` starts a new boot."""

    def __init__(self, start: float = 1_800_000_000.0, *, up: float = 1000.0, boot: int = 1):
        self.t = float(start)
        self.up = float(up)
        self.boot = int(boot)

    def now(self) -> float:
        """The pretend wall clock."""
        return self.t

    def boottime(self) -> float | None:
        """Seconds since the pretend boot."""
        return self.up

    def boot_id(self) -> str:
        """Changes at every pretend reboot."""
        return f"fake-boot-{self.boot}"

    def advance(self, seconds: float = 0, *, days: float = 0, minutes: float = 0) -> None:
        """Let time pass."""
        d = seconds + days * DAY + minutes * 60
        self.t += d
        self.up += max(0.0, d)

    def step(self, seconds: float = 0, *, days: float = 0) -> None:
        """Jump the wall clock only, as a clock change does."""
        self.t += seconds + days * DAY

    def set(self, t: float) -> None:
        """Set the wall clock."""
        self.t = float(t)

    def reboot(self, off_seconds: float = 0) -> None:
        """Pretend the machine was off and came back."""
        self.t += off_seconds
        self.up = 30.0
        self.boot += 1


def ts_name(t: float, seq: int) -> str:
    """Sortable history folder name: time plus a monotonic counter (clock jumps keep ordering)."""
    return time.strftime("%Y%m%d-%H%M%S", time.gmtime(t)) + f"-{seq:06d}"


def parse_ts_name(name: str) -> float | None:
    """The time inside a history folder name, or None."""
    try:
        stamp, _seq = name.rsplit("-", 1)
        return float(calendar.timegm(time.strptime(stamp, "%Y%m%d-%H%M%S")))
    except Exception:
        return None


def real_space(mount: str) -> tuple[int, int]:
    """(size, free) of a mounted filesystem."""
    st = os.statvfs(mount)
    return st.f_blocks * st.f_frsize, st.f_bavail * st.f_frsize


# ---- fidelity: extended attributes and sparse files (integrity campaign, Stage 2) ----------------------------------
# Kept through an offload and a restore: user.* attributes and POSIX ACLs (an owner can set both on their own files).
# security.selinux is relabelled by the system and ignored. Anything else (security.capability, trusted.*) cannot be
# set back by an unprivileged daemon: a container holding one is refused (scan problem "xattr").
XATTR_KEEP_PREFIXES = ("user.", "system.posix_acl_access", "system.posix_acl_default")
XATTR_IGNORED = ("security.selinux",)


def read_xattrs(path: str, *, dir_fd: int | None = None) -> tuple[dict, list]:
    """({name: hex value} for the kept namespaces, [names that cannot be kept]) of one entry, never following a
    symlink. A filesystem without xattr support gives ({}, [])."""
    import errno as _errno
    target = path
    try:
        names = os.listxattr(target, follow_symlinks=False)
    except OSError as e:
        if e.errno in (_errno.ENOTSUP, _errno.EPERM, _errno.ENODATA):
            return {}, []
        raise
    keep, bad = {}, []
    for n in sorted(names):
        if n in XATTR_IGNORED:
            continue
        if not n.startswith(XATTR_KEEP_PREFIXES):
            bad.append(n)
            continue
        keep[n] = os.getxattr(target, n, follow_symlinks=False).hex()
    return keep, bad


def apply_xattrs(path, attrs: dict | None) -> list:
    """Set the recorded attributes on `path` (a path, never followed if it is a symlink, or an open fd) and remove
    kept-namespace ones that are not recorded. Returns the names that could not be set (the caller reports them;
    the bytes of the file are what matter most)."""
    failed = []
    attrs = attrs or {}
    kw = {} if isinstance(path, int) else {"follow_symlinks": False}
    try:
        present = [n for n in os.listxattr(path, **kw) if n.startswith(XATTR_KEEP_PREFIXES)]
    except OSError:
        present = []
    for n in present:
        if n not in attrs:
            try:
                os.removexattr(path, n, **kw)
            except OSError:
                failed.append(n)
    for n, v in attrs.items():
        try:
            os.setxattr(path, n, bytes.fromhex(v), **kw)
        except (OSError, ValueError):
            failed.append(n)
    return failed


def is_sparse(st: os.stat_result) -> bool:
    """Does the file have holes?"""
    return st.st_blocks * 512 < st.st_size


_FALLOC_PUNCH = 0x02 | 0x01          # FALLOC_FL_PUNCH_HOLE | FALLOC_FL_KEEP_SIZE


def punch_zero_holes(path: str) -> bool:
    """Give back the space of every all-zero block of `path` (a hole reads as zeros: the bytes do not change). Used for
    a file that was sparse when it was recorded, so a restored disk image does not take its full size. False when the
    filesystem cannot punch holes (the file is then whole, and correct)."""
    import ctypes
    import ctypes.util
    try:
        libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6", use_errno=True)
        fallocate = libc.fallocate
        fallocate.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_long, ctypes.c_long)
    except (OSError, AttributeError):
        return False
    fd = os.open(path, os.O_RDWR)
    try:
        bs = max(4096, os.fstat(fd).st_blksize)
        chunk = bs * 256
        zero_chunk, zero_blk = bytes(chunk), bytes(bs)
        off = 0
        while True:
            data = os.pread(fd, chunk, off)
            if not data:
                break
            if data == zero_chunk[:len(data)] and len(data) % bs == 0:
                runs = [(off, len(data))]
            else:
                runs = []
                for i in range(0, len(data) - len(data) % bs, bs):
                    if data[i:i + bs] == zero_blk:
                        if runs and runs[-1][0] + runs[-1][1] == off + i:
                            runs[-1] = (runs[-1][0], runs[-1][1] + bs)
                        else:
                            runs.append((off + i, bs))
            for start, length in runs:
                if fallocate(fd, _FALLOC_PUNCH, start, length) != 0:
                    return False
            off += len(data)
        os.fsync(fd)
        return True
    finally:
        os.close(fd)
