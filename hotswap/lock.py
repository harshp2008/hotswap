"""Locking: the container lock (chmod 0000), open-handle detection, and the single-daemon file lock.

D7: the daemon runs as the same user as everything else, so a 0000 folder is closed to it too. It opens a
short WINDOW (0700) per file it must read, delete or rename, and the window always closes in a `finally`.
Handles are found by reading /proc (cwd, open fds, memory maps) like `lsof` would.
"""
from __future__ import annotations

import fcntl
import os
import stat
from contextlib import contextmanager
from dataclasses import dataclass

from .errors import Refused


@dataclass(frozen=True)
class Handle:
    pid: int
    kind: str       # cwd | fd | map
    target: str


def _under(target: str, root: str) -> bool:
    return target == root or target.startswith(root + os.sep)


def open_handles(root: str, *, exclude_pids: tuple = ()) -> list[Handle]:
    """Processes with their working directory, an open file or a memory mapping inside `root`."""
    root = os.path.realpath(root)
    out: list[Handle] = []
    try:
        pids = [int(p) for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return out
    for pid in pids:
        if pid in exclude_pids:
            continue
        base = f"/proc/{pid}"
        try:
            cwd = os.readlink(f"{base}/cwd")
            if _under(cwd, root):
                out.append(Handle(pid, "cwd", cwd))
        except OSError:
            pass
        try:
            for fd in os.listdir(f"{base}/fd"):
                try:
                    t = os.readlink(f"{base}/fd/{fd}")
                except OSError:
                    continue
                if t.startswith("/") and _under(t.removesuffix(" (deleted)"), root):
                    out.append(Handle(pid, "fd", t))
        except OSError:
            pass
        try:
            seen = set()
            with open(f"{base}/maps", "r", errors="replace") as fh:
                for line in fh:
                    parts = line.split(None, 5)
                    if len(parts) == 6:
                        t = parts[5].strip().removesuffix(" (deleted)")
                        if t.startswith("/") and t not in seen and _under(t, root):
                            seen.add(t)
                            out.append(Handle(pid, "map", t))
        except OSError:
            pass
    return out


def lock_dir(path: str) -> int:
    """chmod 0000. Returns the previous mode so unlock can put it back."""
    mode = stat.S_IMODE(os.lstat(path).st_mode)
    if mode != 0:
        os.chmod(path, 0)
    return mode


def unlock_dir(path: str, mode: int | None) -> None:
    os.chmod(path, 0o755 if not mode else mode)


def is_locked(path: str) -> bool:
    try:
        return stat.S_IMODE(os.lstat(path).st_mode) == 0
    except FileNotFoundError:
        return False


@contextmanager
def window(path: str):
    """Open a locked container root for the daemon's own work; always close it again (if it was closed)."""
    was_locked = is_locked(path)
    if was_locked:
        os.chmod(path, 0o700)
    try:
        yield
    finally:
        if was_locked:
            try:
                os.chmod(path, 0)
            except FileNotFoundError:
                pass


class DaemonLock:
    """Invariant 6: only one daemon runs. A flock on a file in $XDG_RUNTIME_DIR; a second holder is refused."""

    def __init__(self, path: str):
        self.path = path
        self.fd: int | None = None

    def acquire(self) -> None:
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise Refused("another hotswapd is already running (lock held)", code="already_running")
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        self.fd = fd

    def release(self) -> None:
        if self.fd is not None:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
            finally:
                os.close(self.fd)
                self.fd = None
