"""Round-trip fidelity: a full manifest of a folder tree and a fixture tree with every awkward feature.

`manifest(root)` records, for every entry below `root` (and `root` itself as ""), without following any symlink:
type, permission bits, size, SHA-256 (regular files), mtime_ns, symlink target, extended attributes, link count, and
whether the file is sparse (fewer blocks than its size). Locked (0000) folders are opened for the walk and closed again.

`compare(before, after)` lists every difference as (path, field, before, after).
"""
from __future__ import annotations

import errno
import hashlib
import os
import stat

from hotswap.lock import is_locked

FIELDS = ("type", "mode", "size", "sha256", "mtime_ns", "target", "xattrs", "nlink", "sparse")
IGNORED_XATTRS = ("security.selinux",)


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb", buffering=0) as fh:
        while True:
            b = fh.read(1 << 22)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def xattrs(path: str) -> dict:
    try:
        names = os.listxattr(path, follow_symlinks=False)
    except OSError as e:
        if e.errno in (errno.ENOTSUP, errno.EPERM):
            return {}
        raise
    out = {}
    for n in sorted(names):
        if n in IGNORED_XATTRS:
            continue
        try:
            out[n] = os.getxattr(path, n, follow_symlinks=False).hex()
        except OSError:
            out[n] = "<unreadable>"
    return out


def is_sparse(st) -> bool:
    return stat.S_ISREG(st.st_mode) and st.st_blocks * 512 < st.st_size


def _entry(full: str, st, mode: int) -> dict:
    t = "dir" if stat.S_ISDIR(st.st_mode) else "symlink" if stat.S_ISLNK(st.st_mode) else \
        "file" if stat.S_ISREG(st.st_mode) else "other"
    return {"type": t, "mode": mode, "size": st.st_size if t == "file" else None,
            "sha256": _sha256(full) if t == "file" else None,
            "mtime_ns": st.st_mtime_ns, "target": os.readlink(full) if t == "symlink" else None,
            "xattrs": xattrs(full) if t != "symlink" else {}, "nlink": st.st_nlink if t == "file" else None,
            "sparse": is_sparse(st) if t == "file" else None}


def manifest(root: str, *, skip=(".hotswap-id", ".hotswap-keep")) -> dict:
    """{rel: entry}. Folders that are 0000 (locked) are opened for the walk; their recorded mode is the real one, and
    the mtime of every folder is read before anything below it is opened (opening changes no mtime)."""
    out: dict = {}
    reopened: list = []
    try:
        def visit(full: str, rel: str):
            st = os.lstat(full)
            mode = stat.S_IMODE(st.st_mode)
            out[rel] = _entry(full, st, mode) if not stat.S_ISDIR(st.st_mode) else \
                {**_entry(full, st, mode), "xattrs": _dir_xattrs(full, mode)}
            if stat.S_ISDIR(st.st_mode):
                if mode & 0o500 != 0o500:
                    os.chmod(full, mode | 0o700)
                    reopened.append((full, mode))
                for name in sorted(os.listdir(full)):
                    r = f"{rel}/{name}" if rel else name
                    if not rel and name in skip:
                        continue
                    visit(os.path.join(full, name), r)
        visit(root, "")
    finally:
        for full, mode in reversed(reopened):
            os.chmod(full, mode)
    return out


def _dir_xattrs(full: str, mode: int) -> dict:
    if mode & 0o400:
        return xattrs(full)
    os.chmod(full, mode | 0o400)
    try:
        return xattrs(full)
    finally:
        os.chmod(full, mode)


def compare(before: dict, after: dict, *, fields=FIELDS, ignore=()) -> list:
    diffs = []
    for rel in sorted(set(before) | set(after)):
        if rel in ignore:
            continue
        b, a = before.get(rel), after.get(rel)
        if b is None or a is None:
            diffs.append((rel, "exists", b is not None, a is not None))
            continue
        for f in fields:
            if b.get(f) != a.get(f):
                diffs.append((rel, f, b.get(f), a.get(f)))
    return diffs


# ---- the nasty fixture ------------------------------------------------------------------------------------------------
PAST = 631152000 * 10**9 + 123456789          # 1990-01-01, with nanoseconds
FUTURE = 2208988800 * 10**9 + 987654321       # 2040-01-01


def _write(p: str, data: bytes, mode: int | None = None, mtime_ns: int | None = None) -> None:
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as fh:
        fh.write(data)
    if mode is not None:
        os.chmod(p, mode)
    if mtime_ns is not None:
        os.utime(p, ns=(mtime_ns, mtime_ns))


def nasty_tree(root: str, rnd, *, big_bytes: int = 0, xattr_ok: bool = True, sparse_mb: int = 16,
               future: bool = True) -> list:
    """Fill `root` with every awkward feature the round trip must keep. Returns the feature names it could create
    (xattrs need filesystem support). Hard links are not here: they are refused (see the tests)."""
    made = ["nested", "empty_file", "empty_dir", "exec", "modes", "readonly_file", "names", "long_name",
            "symlinks", "mtimes", "dir_mtimes"]
    os.makedirs(root, exist_ok=True)
    _write(os.path.join(root, "a/b/c/d/deep.txt"), rnd.randbytes(700))
    _write(os.path.join(root, "empty.dat"), b"")
    _write(os.path.join(root, "sub/also-empty"), b"")
    os.makedirs(os.path.join(root, "empty-dir/inner-empty"), exist_ok=True)
    _write(os.path.join(root, "bin/game.x86_64"), b"\x7fELF" + rnd.randbytes(5000), 0o755)
    _write(os.path.join(root, "bin/run.sh"), b"#!/bin/sh\necho hi\n", 0o750)
    _write(os.path.join(root, "modes/private"), rnd.randbytes(100), 0o600)
    _write(os.path.join(root, "modes/group-read"), rnd.randbytes(100), 0o640)
    _write(os.path.join(root, "modes/readonly"), rnd.randbytes(300), 0o444)
    _write(os.path.join(root, "modes/odd"), rnd.randbytes(10), 0o604)
    os.chmod(os.path.join(root, "modes"), 0o750)
    for name in ("with space.txt", "ünïcödé-é.txt", "日本語.bin", "emoji-😀.dat", ".hidden", ".hidden dir/inside",
                 "quote'and\"double.txt", "#hash;semi&amp.txt", "-leading-dash", "trailing.dot."):
        _write(os.path.join(root, "names", name), rnd.randbytes(rnd.randint(0, 400)))
    _write(os.path.join(root, "names", "L" * 250 + ".bin"), rnd.randbytes(64))          # 254 bytes, near NAME_MAX
    os.symlink("../a/b/c/d/deep.txt", os.path.join(root, "names", "rel-link"))
    os.symlink(os.path.join(root, "bin", "run.sh"), os.path.join(root, "abs-link-inside"))
    os.symlink("/etc/hostname", os.path.join(root, "abs-link-outside"))
    os.symlink("does/not/exist", os.path.join(root, "dangling"))
    os.symlink("a/b", os.path.join(root, "dir-link"))
    os.symlink("../bin", os.path.join(root, "sub/link-to-dir-up"))
    _write(os.path.join(root, "times/past.sav"), rnd.randbytes(50), mtime_ns=PAST)
    _write(os.path.join(root, "times/future.sav"), rnd.randbytes(50), mtime_ns=FUTURE if future else PAST + 1)
    try:
        os.utime(os.path.join(root, "dangling"), ns=(PAST, PAST), follow_symlinks=False)
        made.append("symlink_mtime")
    except OSError:
        pass
    # sparse: a hole, data, a hole
    sp = os.path.join(root, "disk/sparse.img")
    os.makedirs(os.path.dirname(sp), exist_ok=True)
    with open(sp, "wb") as fh:
        fh.truncate(sparse_mb << 20)
        fh.seek((sparse_mb << 20) // 2)
        fh.write(rnd.randbytes(65536))
    if os.lstat(sp).st_blocks * 512 < os.lstat(sp).st_size:
        made.append("sparse")
    if xattr_ok:
        try:
            os.setxattr(os.path.join(root, "names/with space.txt"), "user.xdg.origin.url", b"https://example.invalid/x")
            os.setxattr(os.path.join(root, "bin/game.x86_64"), "user.hotswap.test", b"\x00\x01binary\xff")
            os.setxattr(os.path.join(root, "a/b"), "user.dir.attr", b"on a folder")
            made.append("xattrs")
        except OSError:
            pass
    if big_bytes:
        big = os.path.join(root, "data/big.pak")
        os.makedirs(os.path.dirname(big), exist_ok=True)
        chunk = rnd.randbytes(1 << 20)
        with open(big, "wb") as fh:
            left = big_bytes
            i = 0
            while left > 0:
                n = min(left, len(chunk))
                fh.write(chunk[:n - 8] + i.to_bytes(8, "little") if n >= 8 else chunk[:n])  # no two MiB are equal
                left -= n
                i += 1
        made.append("big")
    # folder times last: every write above changed them
    os.utime(os.path.join(root, "times"), ns=(PAST, PAST))
    os.utime(os.path.join(root, "a/b/c"), ns=(FUTURE, FUTURE) if future else (PAST, PAST))
    return made


def readonly_dir_tree(root: str, rnd) -> None:
    """A folder the owner cannot write (0555) with a file inside: an unlink there fails with EACCES."""
    _write(os.path.join(root, "ro/inside.bin"), rnd.randbytes(2000))
    _write(os.path.join(root, "rw.bin"), rnd.randbytes(2000))
    os.chmod(os.path.join(root, "ro"), 0o555)


def locked(path: str) -> bool:
    return is_locked(path)
