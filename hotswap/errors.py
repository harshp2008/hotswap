"""Exception types. Every error that can reach an API client carries a stable `code`."""
from __future__ import annotations


class HotswapError(Exception):
    """Base of every error that reaches a client: a message, a stable `code` and data."""
    code = "error"

    def __init__(self, message: str = "", *, code: str | None = None, data: dict | None = None):
        super().__init__(message)
        self.message = message
        if code:
            self.code = code
        self.data = data or {}

    def to_dict(self) -> dict:
        """The error as it is sent over the socket."""
        return {"code": self.code, "message": self.message, "data": self.data}


class ConfigError(HotswapError):
    """The config file is wrong; says which line and key."""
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
    """Drive or the network cannot be reached."""
    code = "offline"


class AreaUnmounted(HotswapError):
    """The storage area is not mounted or is not ours."""
    code = "area_unmounted"


class RemoteError(HotswapError):
    """Drive (rclone) refused or failed an operation."""
    code = "remote_error"


class RateLimited(RemoteError):
    """Drive asked us to slow down."""
    code = "rate_limited"


class AuthBroken(RemoteError):
    """The Drive login no longer works."""
    code = "auth_broken"


class DuplicateName(RemoteError):
    """Drive holds two objects with one name."""
    code = "duplicate_name"


class VerifyMismatch(HotswapError):
    """A copy does not have the expected size or checksum."""
    code = "verify_mismatch"


class DiskFull(HotswapError):
    """No space left in the area."""
    code = "disk_full"


class IllegalTransition(HotswapError):
    """A file state change the state machine does not allow."""
    code = "illegal_transition"
