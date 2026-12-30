"""Walking a container path without following symlinks (review fix B8/B9).

`os.path.join(root, rel)` follows any symlink in the middle of `rel`. If the user replaced a folder inside a
container with a symlink after the last scan, an unlink, a rename or a chmod through that path would act OUTSIDE the
container. Every helper here opens each folder component with O_NOFOLLOW relative to the previous one (openat),
so a symlinked component raises `UnsafePath` instead of being followed. The final name is then used with the
`*at` calls (`dir_fd=`), which never follow a symlink in the parent part.

`place()` puts a verified temp file at its final name without ever replacing an existing entry (link(2) fails with
EEXIST); replacement happens only when the caller says so explicitly.
"""
from __future__ import annotations

import errno
import hashlib
import os
import stat

_DIR_FLAGS = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class UnsafePath(OSError):
    """A component of the path is a symlink, not a folder, or `..` / `.` / empty."""


def split_rel(rel: str) -> list[str]:
    """The parts of a relative path, refusing `..`, empty parts and absolute paths."""
    parts = rel.split("/")
    if not rel or rel.startswith("/") or any(p in ("", ".", "..") for p in parts):
        raise UnsafePath(errno.EINVAL, f"not a plain relative path: {rel!r}")
    return parts


def open_dir(base: str, parts: list[str], *, create: bool = False, mode: int = 0o755) -> int:
    """fd (O_PATH) of base/parts[0]/parts[1]/... with no symlink followed below `base` (base itself included).
    Missing folders are created when `create` is set. Raises UnsafePath or FileNotFoundError."""
    try:
        fd = os.open(base, _DIR_FLAGS)
    except OSError as e:
        if e.errno in (errno.ENOTDIR, errno.ELOOP):
            raise UnsafePath(e.errno, f"{base} is not a plain folder") from e
        raise
    try:
        for comp in parts:
            if comp in ("", ".", ".."):
                raise UnsafePath(errno.EINVAL, f"bad component {comp!r}")
            try:
                nfd = os.open(comp, _DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(comp, mode, dir_fd=fd)
                    fsync_at(fd)              # B54: the new folder's own entry is durable before anything goes in it
                except FileExistsError:
                    pass
                try:
                    nfd = os.open(comp, _DIR_FLAGS, dir_fd=fd)
                except OSError as e:
                    if e.errno in (errno.ENOTDIR, errno.ELOOP):
                        raise UnsafePath(e.errno, f"{comp} is not a plain folder") from e
                    raise
            except OSError as e:
                if e.errno in (errno.ENOTDIR, errno.ELOOP):
                    raise UnsafePath(e.errno, f"{comp} is a symlink or not a folder") from e
                raise
            os.close(fd)
            fd = nfd
        return fd
    except BaseException:
        os.close(fd)
        raise


def lstat_at(dfd: int, name: str) -> os.stat_result:
    """`lstat` of a name inside an open folder."""
    return os.stat(name, dir_fd=dfd, follow_symlinks=False)


def md5_at(dfd: int, name: str, bufsize: int = 1 << 20) -> tuple[str, os.stat_result]:
    """MD5 of the regular file `name` in folder `dfd` (never through a symlink) plus the fstat of what was hashed."""
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dfd)
    try:
        st = os.fstat(fd)
        h = hashlib.md5(usedforsecurity=False)
        while True:
            b = os.read(fd, bufsize)
            if not b:
                break
            h.update(b)
        return h.hexdigest(), st
    finally:
        os.close(fd)


def fsync_at(dfd: int) -> None:
    """fsync an open folder."""
    fd = os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=dfd)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


ANY = object()               # place(expect=ANY): whatever is at the name may be replaced


def sign(st: os.stat_result) -> tuple:
    """Which file it is, and when it last changed in any way (ctime: a program cannot set it)."""
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def place(tmp: str, base: str, rel: str, *, want_md5: str | None, replace: bool = False, keep: str | None = None,
          expect=ANY, busy=None):
    """Put the verified file `tmp` (same filesystem) at base/rel. Returns (outcome, stat):

    placed    - the file is now at its final name
    same      - an identical regular file was already there (tmp discarded)
    conflict  - something else is there; it is left untouched (tmp discarded)
    unsafe    - the parent path goes through a symlink or a non-folder; nothing written
    changed   - not the file `expect` describes any more; it is left untouched (tmp discarded)

    A different regular file at the name is replaced only when `replace` or `keep` is given. With `keep` (an absolute
    path on the same filesystem) it is first hard-linked there, so its bytes are never dropped (D40); the link must
    succeed, or nothing is replaced.

    `expect` (B91): the `sign()` of the file that may be replaced, None for "no file". It is looked at last of all,
    right before the rename: comparing the contents above can take as long as reading the whole file.

    in_use    - `busy()` said a program holds the file that would be replaced; it is left untouched (tmp discarded)

    `busy` (B96, D85): asked right before that last look, only when a file would be replaced. A program that keeps the
    old file open would write its next save into a file that is no longer at the name.
    """
    try:
        parts = split_rel(rel)
        pfd = open_dir(base, parts[:-1], create=True)
    except UnsafePath:
        _rm(tmp)
        return "unsafe", None
    name = parts[-1]
    try:
        try:
            cur = lstat_at(pfd, name)
        except FileNotFoundError:
            cur = None
        if cur is not None and (replace or keep):
            if not stat.S_ISREG(cur.st_mode):
                _rm(tmp)
                return "conflict", cur                  # never replace a folder or a symlink with a file
            same = False
            if want_md5:
                try:
                    same = md5_at(pfd, name)[0] == want_md5
                except OSError:
                    same = False
            if same:
                _rm(tmp)
                return "same", cur
            if keep:
                keep_aside(pfd, name, keep)
            if busy is not None and busy():
                _rm(tmp)
                return "in_use", None
            if expect is not ANY and _sign_at(pfd, name) != expect:
                _rm(tmp)
                return "changed", None
            os.replace(tmp, name, dst_dir_fd=pfd)
        elif cur is None and expect is not ANY and expect is not None:
            _rm(tmp)                                     # deleted meanwhile
            return "changed", None
        else:
            try:
                os.link(tmp, name, dst_dir_fd=pfd)       # fails if anything exists at the name: no overwrite, ever
            except FileExistsError:
                cur = lstat_at(pfd, name)
                same = False
                if stat.S_ISREG(cur.st_mode) and want_md5:
                    try:
                        same = md5_at(pfd, name)[0] == want_md5
                    except OSError:
                        same = False
                _rm(tmp)
                return ("same" if same else "conflict"), cur
            _rm(tmp)
        fsync_at(pfd)
        return "placed", lstat_at(pfd, name)
    finally:
        os.close(pfd)


def _sign_at(pfd: int, name: str):
    try:
        return sign(lstat_at(pfd, name))
    except FileNotFoundError:
        return None


def keep_aside(pfd: int, name: str, keep: str) -> str:
    """Hard-link the regular file `name` (in folder `pfd`) to `keep`, or to `keep.1`, `keep.2`... if taken. Returns the
    path used. The folders are created 0700; the link and the folder are fsynced."""
    os.makedirs(os.path.dirname(keep), mode=0o700, exist_ok=True)
    dst, n = keep, 0
    while True:
        try:
            os.link(name, dst, src_dir_fd=pfd, follow_symlinks=False)
            break
        except FileExistsError:
            n += 1
            dst = f"{keep}.{n}"
    fd = os.open(os.path.dirname(dst), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    return dst


def rmdir_at(base: str, rel: str) -> None:
    """Remove an empty folder base/rel without following a symlink in its path. Errors are ignored."""
    try:
        parts = split_rel(rel)
        pfd = open_dir(base, parts[:-1])
    except OSError:
        return
    try:
        os.rmdir(parts[-1], dir_fd=pfd)
    except OSError:
        pass
    finally:
        os.close(pfd)


def _rm(p: str) -> None:
    try:
        os.unlink(p)
    except OSError:
        pass
