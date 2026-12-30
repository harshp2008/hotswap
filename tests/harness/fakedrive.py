"""Fake Drive: a local folder behind the same interface as the rclone remote, with fault injection.

State lives only on disk (so a killed child process and its parent see the same Drive). Faults are in-memory
flags on the instance. There is deliberately NO permanent delete: `trash` moves objects into a hidden trash
folder, exactly like the Drive trash.

Strict history rule (the extra invariant of phase 4): the fake records a `violation` whenever an object that
already exists is overwritten (upload / write / moveto onto an existing path) or removed (`trash`) without having
been moved into `.history/` first. The daemon always moves the old copy away before touching a path, so the
violation list must stay empty. Scratch objects (suffix `.hotswap-tmp`) and anything under `.history/` itself are exempt.
"""
from __future__ import annotations

import errno
import fnmatch
import os
import shutil
import threading
import time

from hotswap.errors import AuthBroken, DuplicateName, Offline, RateLimited, RemoteError
from hotswap.rclone import SCRATCH_SUFFIX, Remote, RemoteEntry
from hotswap.util import md5_file

TRASH = ".fake-trash"
TMP = ".fake-tmp"


class FakeDrive(Remote):
    """A `Remote` kept in a local folder, with injectable failures."""
    def __init__(self, root: str, *, strict: bool = True):
        self.root = root
        os.makedirs(root, exist_ok=True)
        self.strict = strict
        self.lock = threading.RLock()
        # --- recording
        self.events: list[tuple] = []          # (op, path, extra)
        self.violations: list[str] = []
        self.calls: dict[str, int] = {}
        # --- faults (all optional)
        self.offline = False
        self.auth_broken = False
        self._fail: list[dict] = []            # {"op", "exc", "count", "match"}
        self.corrupt_next_upload = 0           # flip a byte of the stored object (wrong MD5)
        self.truncate_next_upload = 0          # store only half the object
        self.on_upload = None                  # callable(local, path): runs mid-upload (file changes under it)
        self.drop_download_after = None        # bytes: network drops mid-download
        self.enospc_download_after = None      # bytes: local disk fills during a download
        self.duplicates: set[str] = set()
        self.latency = 0.0
        self._seq = 0

    # ---- helpers ---------------------------------------------------------------------------------------------
    def _p(self, path: str) -> str:
        path = path.strip("/")
        full = os.path.normpath(os.path.join(self.root, path))
        if full != self.root and not full.startswith(self.root + os.sep):
            raise RemoteError(f"path escapes the fake Drive: {path}")
        return full

    def _count(self, op: str, path: str = "", extra=None) -> None:
        self.calls[op] = self.calls.get(op, 0) + 1
        self.events.append((op, path, extra))
        if self.latency:
            time.sleep(self.latency)

    def fail_next(self, op: str, exc: Exception | None = None, count: int = 1, match: str = "*") -> None:
        """Make the next matching operations fail."""
        self._fail.append({"op": op, "exc": exc or RemoteError("injected failure"), "count": count, "match": match})

    def _maybe_fail(self, op: str, path: str) -> None:
        if self.offline:
            raise Offline("network is unreachable (injected)")
        if self.auth_broken:
            raise AuthBroken("invalid_grant (injected)")
        for f in self._fail:
            if f["op"] == op and f["count"] > 0 and fnmatch.fnmatch(path, f["match"]):
                f["count"] -= 1
                raise f["exc"]

    def _exempt(self, path: str) -> bool:
        return path.endswith(SCRATCH_SUFFIX) or path.split("/")[0] in (".history",) or "/.history/" in "/" + path

    def _check_overwrite(self, path: str, what: str) -> None:
        if self.strict and os.path.lexists(self._p(path)) and not self._exempt(path):
            self.violations.append(f"{what} onto existing object without a history move: {path}")

    def _entry(self, rel: str, full: str) -> RemoteEntry:
        st = os.stat(full)
        return RemoteEntry(path=rel, size=st.st_size, md5=md5_file(full), mtime=st.st_mtime, is_dir=False)

    # ---- interface -------------------------------------------------------------------------------------------
    def reachable(self) -> bool:
        """False while offline or with a broken login."""
        self._count("reachable")
        return not self.offline and not self.auth_broken

    def lsjson(self, path: str = "", recursive: bool = False) -> list[RemoteEntry]:
        """List a folder."""
        with self.lock:
            self._count("lsjson", path)
            self._maybe_fail("lsjson", path)
            base = self._p(path)
            out: list[RemoteEntry] = []
            if not os.path.isdir(base):
                return out
            for dirpath, dirnames, filenames in os.walk(base):
                dirnames[:] = sorted(d for d in dirnames if d not in (TRASH, TMP) or dirpath != self.root)
                rel_dir = os.path.relpath(dirpath, base)
                rel_dir = "" if rel_dir == "." else rel_dir
                for d in dirnames:
                    out.append(RemoteEntry(os.path.join(rel_dir, d), is_dir=True))
                for f in sorted(filenames):
                    rel = os.path.join(rel_dir, f)
                    full = os.path.join(dirpath, f)
                    out.append(self._entry(rel, full))
                    if (path.strip("/") + "/" + rel).strip("/") in self.duplicates:
                        out.append(self._entry(rel, full))
                if not recursive:
                    dirnames[:] = []
            return out

    def stat(self, path: str) -> RemoteEntry | None:
        """One object, or None."""
        with self.lock:
            self._count("stat", path)
            self._maybe_fail("stat", path)
            full = self._p(path)
            if path.strip("/") in self.duplicates:
                raise DuplicateName(f"duplicate object names on Drive: {path}")
            if not os.path.isfile(full):
                return None
            return self._entry(path.strip("/"), full)

    def upload(self, local: str, path: str) -> None:
        """Upload one file."""
        with self.lock:
            self._count("upload", path)
            self._maybe_fail("upload", path)
            self._check_overwrite(path, "upload")
            tmpdir = os.path.join(self.root, TMP)
            os.makedirs(tmpdir, exist_ok=True)
            self._seq += 1
            tmp = os.path.join(tmpdir, f"{os.getpid()}-{self._seq}")
            shutil.copyfile(local, tmp)
            if self.on_upload is not None:
                cb, self.on_upload = self.on_upload, None
                cb(local, path)            # the source file changes while we are "uploading" it
            if self.truncate_next_upload > 0:
                self.truncate_next_upload -= 1
                with open(tmp, "r+b") as fh:
                    fh.truncate(max(0, os.path.getsize(tmp) // 2))
            if self.corrupt_next_upload > 0:
                self.corrupt_next_upload -= 1
                with open(tmp, "r+b") as fh:
                    b = fh.read(1)
                    fh.seek(0)
                    fh.write(bytes([(b[0] ^ 0xFF) if b else 0x41]))
            dst = self._p(path)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            os.replace(tmp, dst)

    def download(self, path: str, local: str) -> None:
        """Download one file."""
        with self.lock:
            self._count("download", path)
            self._maybe_fail("download", path)
            src = self._p(path)
            if not os.path.isfile(src):
                raise RemoteError(f"object not found: {path}")
            os.makedirs(os.path.dirname(local), exist_ok=True)
            limit = None
            if self.drop_download_after is not None:
                limit, self.drop_download_after, err = self.drop_download_after, None, Offline("connection dropped (injected)")
            elif self.enospc_download_after is not None:
                limit, self.enospc_download_after, err = self.enospc_download_after, None, OSError(errno.ENOSPC, "No space left on device")
            with open(src, "rb") as fi, open(local, "wb") as fo:
                if limit is None:
                    shutil.copyfileobj(fi, fo)
                else:
                    fo.write(fi.read(limit))
                    fo.flush()
                    raise err

    # ---- batches, modelled on `rclone copy --immutable`: the other files go on after one failure, an existing object
    # is never replaced, and a network / login / rate-limit error ends the call ------------------------------------
    def upload_many(self, local_root: str, prefix: str, rels: list[str], *, nbytes: int = 0) -> None:
        self._count("upload_many", prefix, len(rels))
        errors = []
        for rel in rels:
            dst = f"{prefix.strip('/')}/{rel}"
            src = os.path.join(local_root, rel)
            if os.path.isfile(self._p(dst)):
                if md5_file(self._p(dst)) != md5_file(src):
                    errors.append(f"{rel}: immutable file modified")
                continue
            try:
                self.upload(src, dst)
            except (AuthBroken, RateLimited, DuplicateName):
                raise
            except (RemoteError, OSError) as e:
                errors.append(f"{rel}: {e}")
        if errors:
            raise RemoteError("batch had failures: " + "; ".join(errors[:5]))

    def download_many(self, prefix: str, local_root: str, rels: list[str], *, nbytes: int = 0) -> None:
        """Download several files; failures are reported after the rest."""
        self._count("download_many", prefix, len(rels))
        errors = []
        for rel in rels:
            local = os.path.join(local_root, rel)
            os.makedirs(os.path.dirname(local), exist_ok=True)
            try:
                self.download(f"{prefix.strip('/')}/{rel}", local)
            except (AuthBroken, RateLimited):
                raise
            except RemoteError as e:
                errors.append(f"{rel}: {e}")
        if errors:
            raise RemoteError("batch had failures: " + "; ".join(errors[:5]))

    def moveto(self, src: str, dst: str) -> None:
        """Move an object."""
        with self.lock:
            self._count("moveto", src, dst)
            self._maybe_fail("moveto", src)
            s, d = self._p(src), self._p(dst)
            if not os.path.exists(s):
                raise RemoteError(f"moveto: source not found: {src}")
            if os.path.lexists(d) and not self._exempt(dst):
                self.violations.append(f"moveto onto existing object: {dst}")
            os.makedirs(os.path.dirname(d), exist_ok=True)
            os.replace(s, d)

    def copyto(self, src: str, dst: str) -> None:
        """Copy an object."""
        with self.lock:
            self._count("copyto", src, dst)
            self._maybe_fail("copyto", src)
            self._check_overwrite(dst, "copyto")
            s, d = self._p(src), self._p(dst)
            if not os.path.isfile(s):
                raise RemoteError(f"copyto: source not found: {src}")
            os.makedirs(os.path.dirname(d), exist_ok=True)
            shutil.copyfile(s, d)

    def trash(self, path: str) -> None:
        """Remove = move to the fake Drive trash. Removing a live object that is not history/scratch is a violation."""
        with self.lock:
            self._count("trash", path)
            self._maybe_fail("trash", path)
            s = self._p(path)
            if not os.path.exists(s):
                return
            if self.strict and not self._exempt(path):
                self.violations.append(f"trash of a live object without a history move: {path}")
            self._seq += 1
            d = os.path.join(self.root, TRASH, f"{int(time.time())}-{self._seq}", path.strip("/"))
            os.makedirs(os.path.dirname(d), exist_ok=True)
            os.replace(s, d)

    def read_bytes(self, path: str) -> bytes:
        """The content of an object."""
        with self.lock:
            self._count("read", path)
            self._maybe_fail("read", path)
            full = self._p(path)
            if not os.path.isfile(full):
                raise RemoteError(f"object not found: {path}")
            with open(full, "rb") as fh:
                return fh.read()

    def write_bytes(self, path: str, data: bytes) -> None:
        """Write an object."""
        with self.lock:
            self._count("write", path)
            self._maybe_fail("write", path)
            self._check_overwrite(path, "write")
            full = self._p(path)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            tmp = full + f".{os.getpid()}.part"
            with open(tmp, "wb") as fh:
                fh.write(data)
            os.replace(tmp, full)

    def mkdir(self, path: str) -> None:
        """Create a folder."""
        os.makedirs(self._p(path), exist_ok=True)

    def about(self) -> dict | None:
        """Space figures of the folder behind the fake."""
        st = os.statvfs(self.root)
        return {"total": st.f_blocks * st.f_frsize, "free": st.f_bavail * st.f_frsize}

    # ---- test conveniences -----------------------------------------------------------------------------------
    def exists(self, path: str) -> bool:
        """Is there an object at `path`?"""
        return os.path.isfile(self._p(path))

    def peek(self, path: str) -> bytes:
        """Read an object without counting an operation."""
        with open(self._p(path), "rb") as fh:
            return fh.read()

    def put_raw(self, path: str, data: bytes) -> None:
        """Create or change an object behind the daemon's back (someone edits Drive on the web)."""
        full = self._p(path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as fh:
            fh.write(data)

    def delete_raw(self, path: str) -> None:
        """Remove an object behind the daemon's back (Drive copy deleted from the web). Goes to the fake trash."""
        s = self._p(path)
        d = os.path.join(self.root, TRASH, "web", path.strip("/"))
        os.makedirs(os.path.dirname(d), exist_ok=True)
        os.replace(s, d)

    def find_in_trash(self, path: str) -> list[str]:
        """Trashed copies of a path."""
        out = []
        troot = os.path.join(self.root, TRASH)
        for dirpath, _d, files in os.walk(troot):
            for f in files:
                full = os.path.join(dirpath, f)
                rel = os.path.relpath(full, troot).split(os.sep, 1)[-1]
                if rel == path.strip("/"):
                    out.append(full)
        return out

    def all_objects(self, prefix: str = "") -> dict[str, str]:
        """{path: md5} of everything stored."""
        res = {}
        base = self._p(prefix)
        for dirpath, dirnames, files in os.walk(base):
            dirnames[:] = [d for d in dirnames if not (dirpath == self.root and d in (TRASH, TMP))]
            for f in files:
                full = os.path.join(dirpath, f)
                res[os.path.relpath(full, self.root)] = md5_file(full)
        return res
