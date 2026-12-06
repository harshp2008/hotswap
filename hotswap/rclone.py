"""The transfer layer: the Remote interface and the real rclone implementation.

rclone is only ever a subprocess that moves or checks single objects (`copyto`, `moveto`, `lsjson`, `cat`...).
Never `bisync`. All paths given to a Remote are relative to its base (for example `gdrive:HotSwap`).
`RcloneRemote` also works with a LOCAL FOLDER as its base, which is how the adapter is tested without any network.
The test harness fake Drive implements the same interface (tests/harness/fakedrive.py).
"""
from __future__ import annotations

import json
import os
import subprocess
from abc import ABC, abstractmethod
from dataclasses import dataclass

from .errors import AuthBroken, DuplicateName, Offline, RateLimited, RemoteError

SCRATCH_SUFFIX = ".hotswap-tmp"      # our own scratch objects on Drive; exempt from the history rule


@dataclass
class RemoteEntry:
    path: str
    size: int = 0
    md5: str | None = None
    mtime: float = 0.0
    is_dir: bool = False


class Remote(ABC):
    @abstractmethod
    def reachable(self) -> bool: ...
    @abstractmethod
    def lsjson(self, path: str = "", recursive: bool = False) -> list[RemoteEntry]: ...
    @abstractmethod
    def stat(self, path: str) -> RemoteEntry | None: ...
    @abstractmethod
    def upload(self, local: str, path: str) -> None: ...
    @abstractmethod
    def download(self, path: str, local: str) -> None: ...
    @abstractmethod
    def moveto(self, src: str, dst: str) -> None: ...
    @abstractmethod
    def copyto(self, src: str, dst: str) -> None: ...
    @abstractmethod
    def trash(self, path: str) -> None: ...
    @abstractmethod
    def read_bytes(self, path: str) -> bytes: ...
    @abstractmethod
    def write_bytes(self, path: str, data: bytes) -> None: ...
    @abstractmethod
    def mkdir(self, path: str) -> None: ...
    @abstractmethod
    def about(self) -> dict | None: ...


def _classify(stderr: str, rc: int) -> RemoteError | Offline:
    s = stderr.lower()
    if any(k in s for k in ("invalid_grant", "couldn't fetch token", "token expired", "oauth2: cannot fetch")):
        return AuthBroken(stderr.strip()[-400:])
    if any(k in s for k in ("ratelimitexceeded", "rate limit", "userratelimit", "429")):
        return RateLimited(stderr.strip()[-400:])
    if any(k in s for k in ("no such host", "dial tcp", "i/o timeout", "network is unreachable",
                            "connection refused", "context deadline exceeded", "tls handshake")):
        return Offline(stderr.strip()[-400:])
    if "duplicate" in s:
        return DuplicateName(stderr.strip()[-400:])
    return RemoteError(f"rclone exited {rc}: {stderr.strip()[-400:]}")


class RcloneRemote(Remote):
    def __init__(self, base: str, *, binary: str = "rclone", config: str = "", tpslimit: float = 4,
                 transfers: int = 1, bwlimit: str = "", timeout_s: float = 3600, probe_timeout_s: float = 10,
                 extra: list[str] | None = None):
        self.base = base.rstrip("/")
        self.binary = binary
        self.config = config
        self.tpslimit = tpslimit
        self.transfers = transfers
        self.bwlimit = bwlimit
        self.timeout_s = timeout_s
        self.probe_timeout_s = probe_timeout_s
        self.extra = extra or []

    # ---- plumbing --------------------------------------------------------------------------------------------
    def full(self, path: str) -> str:
        path = path.strip("/")
        return self.base if not path else f"{self.base}/{path}"

    def _common(self) -> list[str]:
        a = ["--retries", "3", "--low-level-retries", "10", "--tpslimit", str(self.tpslimit)]
        if self.config:
            a += ["--config", self.config]
        return a + self.extra

    def _run(self, args: list[str], *, stdin: bytes | None = None, timeout: float | None = None,
             ok_codes=(0,)) -> subprocess.CompletedProcess:
        cmd = [self.binary, *args, *self._common()]
        try:
            r = subprocess.run(cmd, input=stdin, capture_output=True, timeout=timeout or self.timeout_s)
        except subprocess.TimeoutExpired as e:
            raise Offline(f"rclone timed out: {' '.join(args[:2])}") from e
        except FileNotFoundError as e:
            raise RemoteError(f"rclone binary not found: {self.binary}") from e
        if r.returncode not in ok_codes:
            raise _classify(r.stderr.decode("utf-8", "replace"), r.returncode)
        return r

    # ---- interface -------------------------------------------------------------------------------------------
    def reachable(self) -> bool:
        remote_root = self.base.split(":", 1)[0] + ":" if ":" in self.base else self.base
        try:
            self._run(["lsf", remote_root, "--max-depth", "1", "--dirs-only", "--timeout", f"{int(self.probe_timeout_s)}s",
                       "--contimeout", f"{int(self.probe_timeout_s)}s", "--retries", "1", "--low-level-retries", "1"],
                      timeout=self.probe_timeout_s + 5, ok_codes=(0, 3))   # 3 = folder missing: the service still answered
            return True
        except (Offline, RemoteError):
            return False

    @staticmethod
    def _entry(j: dict) -> RemoteEntry:
        import calendar
        import time
        mt = 0.0
        try:
            mt = calendar.timegm(time.strptime(j["ModTime"][:19], "%Y-%m-%dT%H:%M:%S"))
        except Exception:
            pass
        h = j.get("Hashes") or {}
        return RemoteEntry(path=j["Path"], size=max(int(j.get("Size", 0)), 0), md5=(h.get("md5") or h.get("MD5")),
                           mtime=float(mt), is_dir=bool(j.get("IsDir")))

    def lsjson(self, path: str = "", recursive: bool = False) -> list[RemoteEntry]:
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

    def upload(self, local: str, path: str) -> None:
        a = ["copyto", local, self.full(path), "--checksum", "--transfers", "1", "--drive-chunk-size", "64M",
             "--drive-stop-on-upload-limit"]
        if self.bwlimit:
            a += ["--bwlimit", self.bwlimit]
        self._run(a)

    def download(self, path: str, local: str) -> None:
        a = ["copyto", self.full(path), local, "--transfers", "1"]
        if self.bwlimit:
            a += ["--bwlimit", self.bwlimit]
        self._run(a)

    def moveto(self, src: str, dst: str) -> None:
        self._run(["moveto", self.full(src), self.full(dst)])

    def copyto(self, src: str, dst: str) -> None:
        self._run(["copyto", self.full(src), self.full(dst)])

    def trash(self, path: str) -> None:
        """Drive: `deletefile` goes to the Drive trash (use_trash default). Never a permanent delete."""
        self._run(["deletefile", self.full(path), "--drive-use-trash"])

    def read_bytes(self, path: str) -> bytes:
        return self._run(["cat", self.full(path)]).stdout

    def write_bytes(self, path: str, data: bytes) -> None:
        self._run(["rcat", self.full(path)], stdin=data)

    def mkdir(self, path: str) -> None:
        self._run(["mkdir", self.full(path)])

    def about(self) -> dict | None:
        remote_root = self.base.split(":", 1)[0] + ":" if ":" in self.base else None
        if not remote_root:
            return None
        try:
            r = self._run(["about", remote_root, "--json"], timeout=60)
            return json.loads(r.stdout)
        except (RemoteError, Offline, ValueError):
            return None
