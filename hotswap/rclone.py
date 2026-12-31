"""The transfer layer: the Remote interface and the real rclone implementation.

rclone is only ever a subprocess that moves or checks objects (`copy --files-from-raw` for a batch, `copyto`,
`moveto`, `lsjson`, `cat`...). A batch says nothing reliable about single files: the caller verifies by listing.
Never `bisync`. All paths given to a Remote are relative to its base (for example `gdrive:HotSwap`).
`RcloneRemote` also works with a LOCAL FOLDER as its base, which is how the adapter is tested without any network.
The test harness fake Drive implements the same interface (tests/harness/fakedrive.py).
"""
from __future__ import annotations

import errno
import json
import os
import re
import subprocess
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass

from .errors import AuthBroken, DuplicateName, Offline, RateLimited, RemoteError
from .events import check_stop

SCRATCH_SUFFIX = ".hotswap-tmp"      # our own scratch objects on Drive; exempt from the history rule


@dataclass
class RemoteEntry:
    """One object in a remote listing."""
    path: str
    size: int = 0
    md5: str | None = None
    mtime: float = 0.0
    is_dir: bool = False


class Remote(ABC):
    """What hotswap needs from a cloud drive; paths are relative to the remote's base folder."""
    @abstractmethod
    def reachable(self) -> bool:
        """Can the remote be reached now?"""
        ...
    @abstractmethod
    def lsjson(self, path: str = "", recursive: bool = False) -> list[RemoteEntry]:
        """List a folder."""
        ...
    @abstractmethod
    def stat(self, path: str) -> RemoteEntry | None:
        """One object, or None."""
        ...
    @abstractmethod
    def upload(self, local: str, path: str) -> None:
        """Upload one file."""
        ...
    @abstractmethod
    def download(self, path: str, local: str) -> None:
        """Download one file."""
        ...
    @abstractmethod
    def moveto(self, src: str, dst: str) -> None:
        """Move an object on the remote."""
        ...
    @abstractmethod
    def copyto(self, src: str, dst: str) -> None:
        """Copy an object on the remote."""
        ...
    @abstractmethod
    def trash(self, path: str) -> None:
        """Move an object to the Drive trash."""
        ...
    @abstractmethod
    def read_bytes(self, path: str) -> bytes:
        """The content of a small object."""
        ...
    @abstractmethod
    def write_bytes(self, path: str, data: bytes) -> None:
        """Write a small object."""
        ...
    @abstractmethod
    def mkdir(self, path: str) -> None:
        """Create a folder."""
        ...
    @abstractmethod
    def about(self) -> dict | None:
        """Quota figures of the drive, or None."""
        ...

    # ---- batches (D29): implementations may do these in one call; per-file results come from a listing afterwards ----
    def upload_many(self, local_root: str, prefix: str, rels: list[str], *, nbytes: int = 0) -> None:
        """Upload `rels` (relative to `local_root`) under `prefix`. An existing object is never replaced."""
        for rel in rels:
            self.upload(os.path.join(local_root, rel), f"{prefix.strip('/')}/{rel}")

    def download_many(self, prefix: str, local_root: str, rels: list[str], *, nbytes: int = 0) -> None:
        """Download several files of one folder."""
        for rel in rels:
            local = os.path.join(local_root, rel)
            os.makedirs(os.path.dirname(local), exist_ok=True)
            self.download(f"{prefix.strip('/')}/{rel}", local)


# file names appear in rclone's messages (and in the URLs it quotes); they must not decide the error class (B28)
_NAME_IN_LOG = re.compile(r"((?:ERROR|NOTICE|INFO|DEBUG) *: ).*?(?=: (?:Failed|failed|Duplicate|Can't|Couldn't|corrupted|Source))")
_QUOTED = re.compile(r'"[^"\n]*"')


_NETWORK = ("no such host", "dial tcp", "i/o timeout", "network is unreachable", "connection refused", "context deadline exceeded",
            "tls handshake", "proxyconnect", "no route to host", "connection reset by peer", "awaiting response headers",
            "client.timeout exceeded", "failure in name resolution")


def _classify(stderr: str, rc: int) -> RemoteError | Offline:
    s = _QUOTED.sub('""', _NAME_IN_LOG.sub(r"\1<file>", stderr)).lower()
    network = any(k in s for k in _NETWORK)
    # a token that cannot be refreshed because there is no network is "offline", not a broken login (B30)
    if "invalid_grant" in s or (not network and any(k in s for k in ("couldn't fetch token", "token expired", "oauth2: cannot fetch"))):
        return AuthBroken(stderr.strip()[-400:])
    if any(k in s for k in ("ratelimitexceeded", "rate limit", "userratelimit")) or re.search(r"\b429\b", s):
        return RateLimited(stderr.strip()[-400:])
    if network:
        return Offline(stderr.strip()[-400:])
    if "duplicate" in s:
        return DuplicateName(stderr.strip()[-400:])
    return RemoteError(f"rclone exited {rc}: {stderr.strip()[-400:]}")


def _feed(pipe, data: bytes) -> None:
    """Write all of `data` to rclone's stdin, then close it (B101). `communicate()` with a time limit cannot be used for
    this: after its first timeout CPython never writes the rest of the input. A rclone that exits or is killed before
    it has read everything ends the write with a broken pipe, which is not an error here (rclone's exit code is)."""
    try:
        pipe.write(data)
    except (BrokenPipeError, ValueError, OSError):
        pass
    finally:
        try:
            pipe.close()
        except (BrokenPipeError, OSError):
            pass


class RcloneRemote(Remote):
    """`Remote` over the rclone binary, with time limits, rate limits and error classification."""
    def __init__(self, base: str, *, binary: str = "rclone", config: str = "", tpslimit: float = 4,
                 transfers: int = 4, checkers: int = 8, bwlimit: str = "", timeout_s: float = 3600,
                 probe_timeout_s: float = 10, contimeout_s: float = 5, io_timeout_s: float = 60, retries: int = 2,
                 low_level_retries: int = 3, watch_after_s: float = 20, extra: list[str] | None = None):
        self.base = base.rstrip("/")
        self.binary = binary
        self.config = config
        self.tpslimit = tpslimit
        self.transfers = transfers
        self.checkers = checkers
        self.bwlimit = bwlimit
        self.timeout_s = timeout_s
        self.probe_timeout_s = probe_timeout_s
        self.contimeout_s = contimeout_s
        self.io_timeout_s = io_timeout_s
        self.retries = retries
        self.low_level_retries = low_level_retries
        self.watch_after_s = watch_after_s
        self.extra = extra or []

    # ---- plumbing --------------------------------------------------------------------------------------------
    def full(self, path: str) -> str:
        """A path as rclone takes it."""
        path = path.strip("/")
        return self.base if not path else f"{self.base}/{path}"

    def version(self) -> str:
        """The first line of `rclone version`."""
        r = subprocess.run([self.binary, "version"], capture_output=True, text=True, timeout=15)
        return (r.stdout.splitlines() or ["unknown"])[0].strip()

    def _common(self, own: list[str] = ()) -> list[str]:
        """Flags for every call. One that the call sets itself is left out: rclone would take the later value (B29)."""
        flags = {"--retries": str(self.retries), "--low-level-retries": str(self.low_level_retries),
                 "--contimeout": f"{self.contimeout_s:g}s", "--timeout": f"{self.io_timeout_s:g}s", "--tpslimit": str(self.tpslimit)}
        if self.config:
            flags["--config"] = self.config
        return [x for k, v in flags.items() if k not in own for x in (k, v)] + self.extra

    def _run(self, args: list[str], *, stdin: bytes | None = None, timeout: float | None = None,
             ok_codes=(0,), watch: bool = True) -> subprocess.CompletedProcess:
        cmd = [self.binary, *args, *self._common(args)]
        try:
            p = subprocess.Popen(cmd, stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except FileNotFoundError as e:
            raise RemoteError(f"rclone binary not found: {self.binary}") from e
        if stdin is not None:                              # B101: a thread hands over the input, then closes stdin
            pipe, p.stdin = p.stdin, None                  # so the wait loop below only reads
            threading.Thread(target=_feed, args=(pipe, stdin), name="rclone-stdin", daemon=True).start()
        r = self._wait(p, args, None, timeout or self.timeout_s, watch)
        if r.returncode not in ok_codes:
            raise _classify(r.stderr.decode("utf-8", "replace"), r.returncode)
        return r

    def _wait(self, p, args, stdin, limit: float, watch: bool) -> subprocess.CompletedProcess:
        """Wait for rclone. A call that runs long is checked with the probe: if the remote stops answering (twice in a
        row) the call is ended as Offline. rclone alone can take a minute or more to give up, for example while it
        retries a token refresh; a healthy slow transfer is left alone."""
        what = " ".join(args[:2])
        end = time.monotonic() + limit
        probe_at = time.monotonic() + self.watch_after_s
        try:
            while True:
                left = end - time.monotonic()
                if left <= 0:
                    raise Offline(f"rclone timed out: {what}")
                if watch:
                    check_stop()                           # the `finally` below ends rclone
                    left = max(min(left, probe_at - time.monotonic(), 1.0), 0.05)
                try:
                    out, err = p.communicate(stdin, timeout=left)
                    return subprocess.CompletedProcess(p.args, p.returncode, out, err)
                except subprocess.TimeoutExpired:
                    now = time.monotonic()
                    if watch and probe_at <= now < end:
                        if not self.reachable() and not self.reachable():
                            raise Offline(f"the remote stopped answering during: {what}") from None
                        probe_at = time.monotonic() + self.watch_after_s
        finally:
            if p.poll() is None:
                p.kill()
                p.communicate()

    # ---- interface -------------------------------------------------------------------------------------------
    def reachable(self) -> bool:
        """One bounded question to the remote: at most `probe_timeout_s` in total, whatever the network does."""
        remote_root = self.base.split(":", 1)[0] + ":" if ":" in self.base else self.base
        t = self.probe_timeout_s
        try:
            self._run(["lsf", remote_root, "--max-depth", "1", "--dirs-only", "--timeout", f"{t:g}s",
                       "--contimeout", f"{t * 0.8:g}s", "--retries", "1", "--low-level-retries", "1"],
                      timeout=t, ok_codes=(0, 3), watch=False)         # 3 = folder missing: the service still answered
            return True
        except (Offline, RemoteError):
            return False

    @staticmethod
    def _entry(j: dict) -> RemoteEntry:
        import calendar
        mt = 0.0
        try:
            mt = calendar.timegm(time.strptime(j["ModTime"][:19], "%Y-%m-%dT%H:%M:%S"))
        except Exception:
            pass
        h = j.get("Hashes") or {}
        return RemoteEntry(path=j["Path"], size=max(int(j.get("Size", 0)), 0), md5=(h.get("md5") or h.get("MD5")),
                           mtime=float(mt), is_dir=bool(j.get("IsDir")))

    def lsjson(self, path: str = "", recursive: bool = False) -> list[RemoteEntry]:
        """List a folder with checksums."""
        args = ["lsjson", self.full(path), "--hash"] + (["-R"] if recursive else [])
        r = self._run(args, ok_codes=(0, 3))
        if r.returncode == 3:        # directory not found
            return []
        return [self._entry(j) for j in json.loads(r.stdout or b"[]")]

    def stat(self, path: str) -> RemoteEntry | None:
        """One object, or None. Real Drive allows two objects with the same name in one folder (measured, phase 6):
        `lsjson --stat` silently returns one of them, so the PARENT is listed and a duplicate raises DuplicateName
        before anything is overwritten or moved."""
        path = path.strip("/")
        parent, _, name = path.rpartition("/")
        r = self._run(["lsjson", self.full(parent), "--hash"], ok_codes=(0, 3, 4))
        if r.returncode in (3, 4):
            return None
        hits = [j for j in json.loads(r.stdout or b"[]") if j.get("Name") == name]
        files = [j for j in hits if not j.get("IsDir")]
        if len(files) > 1:
            raise DuplicateName(f"duplicate object names on Drive: {path}")
        return self._entry(files[0]) if files else None

    def _bwlimit(self) -> str:
        """The --bwlimit of the next transfer. `bwlimit` is a fixed value, or a callable asked before every transfer
        (hotswapd: `Service.transfer_bwlimit`, the cap only while a program runs in the area, B100). A failing callable
        means no cap: the rate never decides whether a transfer happens."""
        b = self.bwlimit
        if callable(b):
            try:
                b = b()
            except Exception:
                b = ""
        return b or ""

    def upload(self, local: str, path: str) -> None:
        """Upload one file."""
        a = ["copyto", local, self.full(path), "--checksum", "--transfers", "1", "--drive-chunk-size", "64M",
             "--drive-stop-on-upload-limit"]
        bw = self._bwlimit()
        if bw:
            a += ["--bwlimit", bw]
        self._run(a)

    def download(self, path: str, local: str) -> None:
        """Download one file."""
        a = ["copyto", self.full(path), local, "--transfers", "1"]
        bw = self._bwlimit()
        if bw:
            a += ["--bwlimit", bw]
        self._run(a)

    def _copy_many(self, src: str, dst: str, rels: list[str], nbytes: int, extra: list[str]) -> None:
        if not rels:
            return
        if any("\n" in r or "\r" in r for r in rels):          # one name per line (B24: the scan refuses these anyway)
            raise RemoteError("a file name with a line break cannot be put in a transfer list")
        # --files-from-raw: plain --files-from trims spaces and skips lines starting with # or ;, which are legal names
        a = ["copy", src, dst, "--files-from-raw", "-", "--transfers", str(self.transfers), "--checkers", str(self.checkers), *extra]
        bw = self._bwlimit()
        if bw:
            a += ["--bwlimit", bw]
        listing = ("\n".join(rels) + "\n").encode("utf-8", "surrogateescape")
        # the time limit grows with the batch; it only guards against a hung rclone
        self._run(a, stdin=listing, timeout=max(self.timeout_s, 120 + 15 * len(rels) + nbytes / (100 * 1024)))

    def upload_many(self, local_root: str, prefix: str, rels: list[str], *, nbytes: int = 0) -> None:
        """Upload several new files in one run; an existing object is never overwritten."""
        # --immutable: a batch can never overwrite an existing object, whatever happened since the listing
        self._copy_many(local_root, self.full(prefix), rels, nbytes,
                        ["--checksum", "--immutable", "--drive-chunk-size", "64M", "--drive-stop-on-upload-limit"])

    def download_many(self, prefix: str, local_root: str, rels: list[str], *, nbytes: int = 0) -> None:
        """Download several files in one run."""
        try:
            self._copy_many(self.full(prefix), local_root, rels, nbytes, [])
        except RemoteError as e:
            if "no space left on device" in str(e).lower():
                raise OSError(errno.ENOSPC, "No space left on device") from e
            raise

    def moveto(self, src: str, dst: str) -> None:
        """Move an object on the remote."""
        self._run(["moveto", self.full(src), self.full(dst)])

    def copyto(self, src: str, dst: str) -> None:
        """Copy an object on the remote."""
        self._run(["copyto", self.full(src), self.full(dst)])

    def trash(self, path: str) -> None:
        """Drive: `deletefile` goes to the Drive trash (use_trash default). Never a permanent delete."""
        self._run(["deletefile", self.full(path), "--drive-use-trash"])

    def read_bytes(self, path: str) -> bytes:
        """The content of a small object."""
        return self._run(["cat", self.full(path)]).stdout

    def write_bytes(self, path: str, data: bytes) -> None:
        """Write a small object."""
        self._run(["rcat", self.full(path)], stdin=data)

    def mkdir(self, path: str) -> None:
        """Create a folder."""
        self._run(["mkdir", self.full(path)])

    def about(self) -> dict | None:
        """Quota figures of the drive, or None."""
        remote_root = self.base.split(":", 1)[0] + ":" if ":" in self.base else None
        if not remote_root:
            return None
        try:
            r = self._run(["about", remote_root, "--json"], timeout=60)
            return json.loads(r.stdout)
        except (RemoteError, Offline, ValueError):
            return None
