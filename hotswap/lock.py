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
    """One way a process is using a path (open file, mapping, program or working folder)."""
    pid: int
    kind: str       # cwd | exe | fd | map
    target: str
    name: str = ""  # the process name (/proc/<pid>/comm)
    ino: int = 0    # set for a file seen through another path (another mount namespace, a bind mount, a portal)


def _comm(pid: int) -> str:
    try:
        with open(f"/proc/{pid}/comm", "r", errors="replace") as fh:
            return fh.read().strip()
    except OSError:
        return "?"


def describe(handles) -> str:
    """'python3 (pid 1234, cwd), sleep (pid 99, exe)' - for refusals the user can act on."""
    seen, parts = set(), []
    for h in handles:
        if h.pid in seen:
            continue
        seen.add(h.pid)
        parts.append(f"{h.name or _comm(h.pid)} (pid {h.pid}, {h.kind})")
    return ", ".join(parts[:5]) + (f" and {len(seen) - 5} more" if len(seen) > 5 else "")


def _under(target: str, root: str) -> bool:
    return target == root or target.startswith(root + os.sep)


def open_handles(root: str, *, exclude_pids: tuple = (), known: tuple | None = None) -> list[Handle]:
    """Processes with their working directory, an open file or a memory mapping inside `root`.

    `known` = (st_dev, inodes): the files of `root` as the database knows them. A program in another mount namespace
    (Flatpak, a container, a bind mount, the document portal) shows its own path for a file in /proc, not ours, so
    the path test misses it; a stat through /proc/<pid>/fd/N (or exe, cwd) reaches the file itself, and its device and
    inode say whether it is one of ours (D47). A working folder below the container root has no recorded inode."""
    root = os.path.realpath(root)
    out: list[Handle] = []
    kdev, kino = known if known else (None, None)

    def other_view(link: str) -> int:
        """The inode of a file reached through a /proc link when it is one of `known`, else 0."""
        if not kino:
            return 0
        try:
            st = os.stat(link)
        except OSError:
            return 0
        return st.st_ino if st.st_dev == kdev and st.st_ino in kino else 0
    try:
        pids = [int(p) for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return out
    for pid in pids:
        if pid in exclude_pids:
            continue
        base = f"/proc/{pid}"
        name = None
        try:
            cwd = os.readlink(f"{base}/cwd")
            if _under(cwd, root):
                name = name or _comm(pid)
                out.append(Handle(pid, "cwd", cwd, name))
            elif (ino := other_view(f"{base}/cwd")):
                name = name or _comm(pid)
                out.append(Handle(pid, "cwd", cwd, name, ino))
        except OSError:
            pass
        try:                                          # the program itself runs from inside
            exe = os.readlink(f"{base}/exe").removesuffix(" (deleted)")
            if _under(exe, root):
                name = name or _comm(pid)
                out.append(Handle(pid, "exe", exe, name))
            elif (ino := other_view(f"{base}/exe")):
                name = name or _comm(pid)
                out.append(Handle(pid, "exe", exe, name, ino))
        except OSError:
            pass
        try:
            for fd in os.listdir(f"{base}/fd"):
                try:
                    t = os.readlink(f"{base}/fd/{fd}")
                except OSError:
                    continue
                if t.startswith("/") and _under(t.removesuffix(" (deleted)"), root):
                    name = name or _comm(pid)
                    out.append(Handle(pid, "fd", t, name))
                elif t.startswith("/") and (ino := other_view(f"{base}/fd/{fd}")):
                    name = name or _comm(pid)
                    out.append(Handle(pid, "fd", t, name, ino))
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
                            name = name or _comm(pid)
                            out.append(Handle(pid, "map", t, name))
                        elif kino and t.startswith("/") and t not in seen:
                            try:                     # maps carry the device (major:minor in hex) and the inode
                                ino = int(parts[4])
                                mj, mn = (int(x, 16) for x in parts[3].split(":"))
                            except ValueError:
                                continue
                            if ino in kino and os.makedev(mj, mn) == kdev:
                                seen.add(t)
                                name = name or _comm(pid)
                                out.append(Handle(pid, "map", t, name, ino))
        except OSError:
            pass
    return out


SAVED_MODE_XATTR = "user.hotswap.saved_mode"


def lock_dir(path: str, mode: int | None = None) -> int:
    """chmod 0000. Returns the previous mode so unlock can put it back. B58: the mode to give back is also written on
    the folder itself (an extended attribute, before the chmod) so that it survives a database that lost its last
    commits; unlock removes it. A filesystem without user xattrs only has the database copy. A user xattr needs read
    and write permission on the folder, so a folder without them is opened to 0700 (owner only) for that step."""
    cur = stat.S_IMODE(os.lstat(path).st_mode)
    keep = mode or cur
    if keep and saved_mode_of(path) is None:
        if cur & 0o700 != 0o700:
            os.chmod(path, 0o700)
        try:
            os.setxattr(path, SAVED_MODE_XATTR, oct(keep).encode(), follow_symlinks=False)
        except OSError:
            pass
    if stat.S_IMODE(os.lstat(path).st_mode) != 0:
        os.chmod(path, 0)
    return cur


def saved_mode_of(path: str) -> int | None:
    """The mode recorded on the folder by lock_dir, or None (also when the folder cannot be read: mode 0000)."""
    try:
        return int(os.getxattr(path, SAVED_MODE_XATTR, follow_symlinks=False).decode(), 8) or None
    except (OSError, ValueError):
        return None


def unlock_dir(path: str, mode: int | None) -> None:
    """Give back the folder's mode: the one recorded on the folder by lock_dir wins over `mode` (the database's)."""
    if stat.S_IMODE(os.lstat(path).st_mode) & 0o700 != 0o700:
        os.chmod(path, 0o700)                        # read and remove the xattr first (they need r and w)
    mode = saved_mode_of(path) or mode
    try:
        os.removexattr(path, SAVED_MODE_XATTR, follow_symlinks=False)
    except OSError:
        pass
    os.chmod(path, 0o755 if not mode else mode)


def is_locked(path: str) -> bool:
    """Is this folder closed (mode 0000) because it is offloaded?"""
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
        """Take the lock file; raises if another daemon holds it."""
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
        """Give the lock back."""
        if self.fd is not None:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
            finally:
                os.close(self.fd)
                self.fd = None
