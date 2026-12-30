"""Write-step tracing for crash enumeration (integrity campaign, Stage 3).

The named crash points of `hotswap.faults` sit at journal steps. This module goes finer: in a child process it wraps
every call that changes something durable and counts it as one *write step*:

  file system  unlink, rename, replace, link, symlink, mkdir, rmdir, chmod, utime, setxattr, removexattr, truncate,
               ftruncate, fsync, os.open / open() for writing
  database     every COMMIT, and every write statement run outside a transaction (autocommit)
  Drive        every mutating call of the fake remote (upload, upload_many, moveto, copyto, trash, write_bytes, mkdir)

HOTSWAP_WS_TRACE=path   append "n<TAB>kind<TAB>detail" per step (enumeration run)
HOTSWAP_WS_KILL=k       SIGKILL this process right AFTER step k completed (a real kill -9: no finally, no atexit)
HOTSWAP_WS_UNDO=path    lost-fsync simulation, file-system side: before each directory change, write how to undo it;
                        an fsync of a folder marks the changes in it as durable. After the kill the parent calls
                        `lose_unsynced(path)`, which undoes (newest first) every change whose folder was never fsynced
                        afterwards: what a power cut can do to directory entries that were not fsynced.
HOTSWAP_WS_DBSNAP=dir   lost-fsync simulation, database side: a copy of the database is taken before each COMMIT. After
                        the kill the parent calls `lose_last_commit(dir, db_path)`, which puts back the copy from before
                        the last COMMIT (a disk that acknowledged a flush it never did), while the file system and Drive
                        keep everything that happened after it.
"""
from __future__ import annotations

import builtins
import json
import os
import shutil
import signal
import sqlite3

_orig = {}
_n = 0
_kill_at: int | None = None
_trace: str | None = None
_undo: str | None = None
_dbsnap: str | None = None
_ghosts: str | None = None
_dbpath: str | None = None
_busy = False                        # our own bookkeeping never counts as a step
_armed = False                       # steps count from `arm()` on (after the daemon started)


def _write_line(path: str, line: str) -> None:
    fd = _orig["os.open"](path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, (line + "\n").encode("utf-8", "surrogateescape"))
    finally:
        os.close(fd)


def arm() -> None:
    """Start counting write steps."""
    global _armed
    _armed = True


def _step(kind: str, detail="") -> None:
    global _n
    if _busy or not _armed:
        return
    _n += 1
    if _trace:
        _write_line(_trace, f"{_n}\t{kind}\t{detail}")
    if _kill_at is not None and _n == _kill_at:
        os.kill(os.getpid(), signal.SIGKILL)


def _abs(path, dir_fd=None) -> str | None:
    if isinstance(path, int):
        try:
            return os.readlink(f"/proc/self/fd/{path}")
        except OSError:
            return None
    if isinstance(path, bytes):
        path = os.fsdecode(path)
    if dir_fd is not None and not os.path.isabs(path):
        try:
            return os.path.join(os.readlink(f"/proc/self/fd/{dir_fd}"), path)
        except OSError:
            return None
    return os.path.abspath(path)


# ---- lost-fsync, file-system side ---------------------------------------------------------------------------------
_ghost_n = 0


def _ghost(p: str) -> str | None:
    """Keep the inode at `p` alive under a hidden name (same file system) so that undoing an unlink can put it back."""
    global _ghost_n, _busy
    if not _ghosts or p is None or not _armed or not os.path.lexists(p):
        return None
    _ghost_n += 1
    g = os.path.join(_ghosts, f"g{_ghost_n}")
    _busy = True
    try:
        if os.path.isdir(p) and not os.path.islink(p):
            return None
        _orig["os.link"](p, g, follow_symlinks=False)
        return g
    except OSError:
        return None
    finally:
        _busy = False


def _record_undo(op: str, **kw) -> None:
    if _undo and not _busy and _armed:
        try:                                 # a lost change also loses the folder time it caused
            kw["dir_mtime"] = os.lstat(kw["dir"]).st_mtime_ns if kw.get("dir") else None
        except OSError:
            kw["dir_mtime"] = None
        _write_line(_undo, json.dumps({"op": op, **kw}))


def _durable_dir(path: str | None) -> None:
    if _undo and path and not _busy and _armed:
        _write_line(_undo, json.dumps({"op": "fsync_dir", "path": path}))


def lose_unsynced(undo_path: str) -> list:
    """Parent side, after the kill: undo every directory change whose folder was not fsynced after it. Returns what
    was undone (newest first)."""
    try:
        lines = [json.loads(x) for x in open(undo_path).read().splitlines() if x.strip()]
    except OSError:
        return []
    pending: list = []
    for rec in lines:
        if rec["op"] == "fsync_dir":
            pending = [p for p in pending if p["dir"] != rec["path"]]
        else:
            pending.append(rec)
    done = []
    for rec in reversed(pending):
        try:
            op = rec["op"]
            if op in ("link", "symlink", "create"):
                if os.path.lexists(rec["path"]) and not os.path.isdir(rec["path"]):
                    os.unlink(rec["path"])
            elif op == "unlink":
                if rec.get("ghost") and not os.path.lexists(rec["path"]):
                    os.link(rec["ghost"], rec["path"], follow_symlinks=False)
            elif op == "rename":
                if os.path.lexists(rec["dst"]) and not os.path.lexists(rec["src"]):
                    os.rename(rec["dst"], rec["src"])
                if rec.get("ghost") and not os.path.lexists(rec["dst"]):
                    os.link(rec["ghost"], rec["dst"], follow_symlinks=False)
            elif op == "mkdir":
                if os.path.isdir(rec["path"]) and not os.listdir(rec["path"]):
                    os.rmdir(rec["path"])
            elif op == "rmdir":
                if not os.path.lexists(rec["path"]):
                    os.mkdir(rec["path"], 0o700)
            else:
                continue
            done.append(rec)
            if rec.get("dir") and rec.get("dir_mtime") is not None and os.path.isdir(rec["dir"]):
                os.utime(rec["dir"], ns=(rec["dir_mtime"], rec["dir_mtime"]), follow_symlinks=False)
        except OSError:
            continue
    gdir = os.path.join(os.path.dirname(undo_path), "ghosts")      # the kept inodes are not part of the world
    if os.path.isdir(gdir):
        for g in os.listdir(gdir):
            os.unlink(os.path.join(gdir, g))
    return done


# ---- lost-fsync, database side ----------------------------------------------------------------------------------------
_snap_n = 0


def _snapshot_db(conn) -> None:
    """Copy the database file and its WAL as they are just before a COMMIT: the WAL holds only committed frames that
    a reader trusts (a transaction's own pages reach it at the commit), so the copy is the last committed state."""
    global _snap_n, _busy
    if not _dbsnap or _busy or not _armed or not _dbpath:
        return
    _snap_n += 1
    _busy = True
    try:
        dst = os.path.join(_dbsnap, f"s{_snap_n:06d}.db")
        shutil.copyfile(_dbpath, dst)
        if os.path.exists(_dbpath + "-wal"):
            shutil.copyfile(_dbpath + "-wal", dst + "-wal")
    finally:
        _busy = False


def lose_last_commit(snap_dir: str, db_path: str) -> str | None:
    """Parent side: put back the database as it was before the last COMMIT of the killed process."""
    snaps = sorted(f for f in os.listdir(snap_dir) if f.endswith(".db")) if os.path.isdir(snap_dir) else []
    if not snaps:
        return None
    last = os.path.join(snap_dir, snaps[-1])
    for suffix in ("-wal", "-shm"):
        try:
            os.unlink(db_path + suffix)
        except FileNotFoundError:
            pass
    shutil.copyfile(last, db_path)
    if os.path.exists(last + "-wal"):
        shutil.copyfile(last + "-wal", db_path + "-wal")
    return last


class _Conn(sqlite3.Connection):
    WRITES = ("INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "DROP", "ALTER")

    def execute(self, sql, *a, **k):
        """Run a statement, treating a commit as a write step."""
        head = sql.lstrip()[:8].upper()
        commit = head.startswith(("COMMIT", "END"))
        auto = not self.in_transaction and head.startswith(self.WRITES)
        if commit or auto:
            _snapshot_db(self)
        r = super().execute(sql, *a, **k)
        if commit:
            _step("db_commit")
        elif auto:
            _step("db_autocommit", head.strip())
        return r


# ---- installing the wrappers --------------------------------------------------------------------------------------
def _wrap_os(name: str, kind: str, undo=None, durable=None):
    f = getattr(os, name)
    _orig[f"os.{name}"] = f

    def w(*a, **k):
        if undo and not _busy:
            undo(*a, **k)
        r = f(*a, **k)
        if durable and not _busy:
            durable(*a, **k)
        _step(kind, _detail(a))
        return r
    setattr(os, name, w)


def _detail(a) -> str:
    x = a[0] if a else ""
    return x if isinstance(x, str) else repr(x)[:80]


def install() -> bool:
    """Install the wrappers if the environment asks for it (child side). Returns True when installed."""
    global _kill_at, _trace, _undo, _dbsnap, _ghosts
    k = os.environ.get("HOTSWAP_WS_KILL")
    _kill_at = int(k) if k else None
    _trace = os.environ.get("HOTSWAP_WS_TRACE") or None
    _undo = os.environ.get("HOTSWAP_WS_UNDO") or None
    _dbsnap = os.environ.get("HOTSWAP_WS_DBSNAP") or None
    if not (_kill_at or _trace or _undo or _dbsnap):
        return False
    _orig["os.open"] = os.open
    _orig["os.link"] = os.link
    if _undo:
        _ghosts = os.path.join(os.path.dirname(_undo), "ghosts")
        os.makedirs(_ghosts, exist_ok=True)
    if _dbsnap:
        os.makedirs(_dbsnap, exist_ok=True)

    def u_unlink(path, *, dir_fd=None):
        p = _abs(path, dir_fd)
        _record_undo("unlink", path=p, dir=os.path.dirname(p) if p else None, ghost=_ghost(p))

    def u_rename(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        s, d = _abs(src, src_dir_fd), _abs(dst, dst_dir_fd)
        _record_undo("rename", src=s, dst=d, dir=os.path.dirname(d) if d else None, ghost=_ghost(d))

    def u_link(src, dst, *, src_dir_fd=None, dst_dir_fd=None, follow_symlinks=True):
        d = _abs(dst, dst_dir_fd)
        _record_undo("link", path=d, dir=os.path.dirname(d) if d else None)

    def u_symlink(src, dst, target_is_directory=False, *, dir_fd=None):
        d = _abs(dst, dir_fd)
        _record_undo("symlink", path=d, dir=os.path.dirname(d) if d else None)

    def u_mkdir(path, mode=0o777, *, dir_fd=None):
        p = _abs(path, dir_fd)
        _record_undo("mkdir", path=p, dir=os.path.dirname(p) if p else None)

    def u_rmdir(path, *, dir_fd=None):
        p = _abs(path, dir_fd)
        _record_undo("rmdir", path=p, dir=os.path.dirname(p) if p else None)

    def d_fsync(fd):
        try:
            if os.path.isdir(f"/proc/self/fd/{fd}"):
                _durable_dir(_abs(fd))
        except OSError:
            pass

    _wrap_os("unlink", "unlink", u_unlink)
    _wrap_os("remove", "unlink", u_unlink)
    _wrap_os("rename", "rename", u_rename)
    _wrap_os("replace", "rename", u_rename)
    _wrap_os("link", "link", u_link)
    _wrap_os("symlink", "symlink", u_symlink)
    _wrap_os("mkdir", "mkdir", u_mkdir)
    _wrap_os("rmdir", "rmdir", u_rmdir)
    for name in ("chmod", "utime", "setxattr", "removexattr", "truncate", "ftruncate"):
        _wrap_os(name, name)
    _wrap_os("fsync", "fsync", durable=d_fsync)

    o_open = os.open
    WRITE = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND

    def w_open(path, flags, mode=0o777, *, dir_fd=None):
        creating = bool(flags & os.O_CREAT) and not _busy
        p = _abs(path, dir_fd) if creating else None
        existed = os.path.lexists(p) if p else True
        fd = o_open(path, flags, mode, dir_fd=dir_fd)
        if creating and not existed:
            _record_undo("create", path=p, dir=os.path.dirname(p))
        if flags & WRITE:
            _step("open_w", _detail((path,)))
        return fd
    os.open = w_open

    b_open = builtins.open

    def w_bopen(file, mode="r", *a, **k):
        writing = any(c in mode for c in "wax+")
        p = _abs(file) if writing and isinstance(file, (str, bytes)) and not _busy else None
        existed = os.path.lexists(p) if p else True
        fh = b_open(file, mode, *a, **k)
        if writing:
            if p and not existed:
                _record_undo("create", path=p, dir=os.path.dirname(p))
            _step("open_w", _detail((file,)))
        return fh
    builtins.open = w_bopen

    import hotswap.db as dbmod
    real_connect = sqlite3.connect

    def connect(*a, **k):
        global _dbpath
        k.setdefault("factory", _Conn)
        if a and isinstance(a[0], str) and a[0] != ":memory:" and _dbpath is None:
            _dbpath = os.path.abspath(a[0])
        return real_connect(*a, **k)
    dbmod.sqlite3 = type("S", (), {**{n: getattr(sqlite3, n) for n in dir(sqlite3) if not n.startswith("__")},
                                   "connect": staticmethod(connect)})

    from tests.harness.fakedrive import FakeDrive
    for name in ("upload", "upload_many", "moveto", "copyto", "trash", "write_bytes", "mkdir"):
        f = getattr(FakeDrive, name)

        def make(f=f, name=name):
            def w(self, *a, **k):
                global _busy
                outer = not _busy
                _busy = True                 # the fake remote's own file writes are one remote step, not many
                try:
                    r = f(self, *a, **k)
                finally:
                    if outer:
                        _busy = False
                _step("drive_" + name, _detail(a))
                return r
            return w
        setattr(FakeDrive, name, make())
    return True
