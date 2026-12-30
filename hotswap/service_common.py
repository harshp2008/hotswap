"""Names the service modules share: job kinds and limits, the `Job` record and small helpers."""

from __future__ import annotations

from dataclasses import dataclass, field

from .events import CancelToken

TRANSFER_KINDS = ("offload", "restore")
USED_MEANWHILE = "used since the offload was planned"                 # B92
TRIAL_CONTAINER = "hotswap-trial"           # the only container `offload --trial` may touch in live mode (runbook 4)
NET_RETRY_S = 30                            # a job that waits for the network asks again after this long
LAST_ACTIVE_WRITE_S = 600                   # D46: at most one last_active write per container per 10 minutes
HOOK_UPLOADS = ("upload", "form", "reset", "approve")        # B87: the `hook` operations that write to Drive
NETWORK_JOBS = ("offload", "restore", "sync")      # probed before they start; cleaner/quota probe in each offload


# D8: commands that write into the area (markers, files, modes) or to Drive by themselves; refused in observe mode.
# offload / restore / make-room stay allowed: in observe (as in dry-run) they only plan and log.
OBSERVE_REFUSED = ("register", "unregister", "keep", "unkeep", "resolve", "undo", "history-restore")


@dataclass
class Job:
    """One unit of work for the worker."""
    id: int
    kind: str                       # offload | restore | sync | cleaner | quota
    container_id: str | None
    who: str
    args: dict = field(default_factory=dict)
    state: str = "queued"           # queued running waiting_network done failed cancelled
    parked: bool = False            # it has waited for the network: conditions are re-checked before it runs
    created: float = 0.0
    started: float | None = None
    finished: float | None = None
    result: dict | None = None
    error: dict | None = None
    cancel: CancelToken = field(default_factory=CancelToken)
    progress: dict = field(default_factory=dict)
    wake_at: float = 0.0

    def to_dict(self) -> dict:
        """The job as an API reply."""
        return {"id": self.id, "kind": self.kind, "container": self.container_id, "who": self.who, "state": self.state,
                "created": self.created, "started": self.started, "finished": self.finished, "result": self.result,
                "error": self.error, "progress": self.progress}


def _used(r) -> tuple:
    """What `hotswap touch` and `hotswap run` write down."""
    return r["last_touch"], r["last_launch"]


class _UnlessUsed:
    """The cancel token of one planned automatic offload (B92): also cancelled once its container was touched or started after
    the plan was made. The values are compared, not the times: the clock may have been set back."""

    def __init__(self, cancel, db, action):
        self._cancel, self._db, self._a = cancel, db, action

    @property
    def used(self) -> bool:
        """Was the container used since the plan was made?"""
        r = self._db.one("SELECT last_touch, last_launch FROM containers WHERE id=?", (self._a.container_id,))
        return self._a.used is not None and r is not None and _used(r) != self._a.used

    @property
    def cancelled(self) -> bool:
        """Cancelled, or used meanwhile?"""
        return self._cancel.cancelled or self.used


class _Null:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _parse_age(s: str) -> float:
    s = s.strip()
    unit = s[-1]
    mult = {"d": 86400, "h": 3600, "m": 60, "s": 1}.get(unit)
    if mult is None:
        return float(s)
    return float(s[:-1]) * mult
