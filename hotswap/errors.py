"""Exception types. Every error that can reach an API client carries a stable `code`."""
from __future__ import annotations


class HotswapError(Exception):
    code = "error"

    def __init__(self, message: str = "", *, code: str | None = None, data: dict | None = None):
        super().__init__(message)
        self.message = message
        if code:
            self.code = code
        self.data = data or {}

    def to_dict(self) -> dict:
        return {"code": self.code, "message": self.message, "data": self.data}


class ConfigError(HotswapError):
    code = "bad_config"

    def __init__(self, message: str, *, line: int | None = None, key: str | None = None):
        loc = f" (line {line})" if line else ""
        super().__init__(f"{message}{loc}", data={"line": line, "key": key})
        self.line = line
        self.key = key


class Refused(HotswapError):
    """A request that is valid but must not be carried out."""
    code = "refused"


class Offline(HotswapError):
    code = "offline"


class AreaUnmounted(HotswapError):
    code = "area_unmounted"


class RemoteError(HotswapError):
    code = "remote_error"


class RateLimited(RemoteError):
    code = "rate_limited"


class AuthBroken(RemoteError):
    code = "auth_broken"


class DuplicateName(RemoteError):
    code = "duplicate_name"


class VerifyMismatch(HotswapError):
    code = "verify_mismatch"


class Cancelled(HotswapError):
    code = "cancelled"


class DiskFull(HotswapError):
    code = "disk_full"


class IllegalTransition(HotswapError):
    code = "illegal_transition"
