"""`hotswap go-live` (D33): the pre-flight, the go-live record, and the one-line config change.

Live mode needs TWO things (D11, D33): `[mode] mode = "live"` in the config AND a go-live record in the database made
for the same area and Drive folder. go-live writes both; `go-live --revoke` removes both. Either one alone is dry-run,
so editing the config back to "dry-run" is always enough to stop, even with no daemon running.

The record also holds the values of the safety settings (BOUND, D34). If one of them differs, the record is marked
suspended and the daemon runs in dry-run until go-live is run again, even if the old value is put back.

The record is a plain database value: it protects against mistakes, not against an attacker. Anything running as you
can write it.

Nothing here deletes or uploads anything.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import platform
import re
import tomllib
from dataclasses import dataclass
from typing import NamedTuple

from . import __version__
from .config import load_config
from .errors import ConfigError

RECORD_KEY = "go_live"
DRY_RUN_KEY = "last_dry_run"
# D34: settings that decide what may be lost. The last two are the mass-delete guard (scan.py).
BOUND = ("area.require_mountpoint", "history.enabled", "history.keep_days", "sync.delete_grace_hours",
         "sync.max_user_delete_pct", "sync.max_user_delete_files",
         # integrity campaign, Stage 4: what decides that a container is not in use
         "eviction.idle_days", "activity.recent_change_minutes", "activity.in_use_check",
         # D62: which clock jumps are subtracted from idle time, or hold automatic offloads
         "activity.clock_jump_hours")
UNIT_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "packaging", "systemd",
                         "hotswapd.service")

NOT_CHECKED = (
    "the immutable flag (chattr +i) on the empty mount point: it cannot be seen while the partition is mounted",
    "that hotswapd is installed and enabled as a systemd user service (the unit file is only checked in the repo)",
    "your launchers: if a game starts through Heroic, try restore-on-launch with a throwaway game first",
    "the Google sign-in lifetime: with rclone's shared client ID the refresh token can expire",
)


# ---- the record ------------------------------------------------------------------------------------------------------
def identity(cfg) -> dict:
    """What a go-live is FOR. If any of this changes, the record no longer applies."""
    return {"mount": cfg.area.mount, "drive_remote": cfg.area.drive_remote.rstrip("/"), "area_id": cfg.area.area_id,
            "uuid": cfg.area.uuid}


def config_hash(cfg) -> str:
    """Hash of every setting except the mode, so go-live's own change does not alter it."""
    d = cfg.to_dict()
    d.pop("mode", None)
    return hashlib.sha256(json.dumps(d, sort_keys=True, default=str).encode()).hexdigest()


def safety(cfg) -> dict:
    """The bound settings and their values."""
    return {k: getattr(getattr(cfg, k.split(".")[0]), k.split(".")[1]) for k in BOUND}


def _shown(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return "(not recorded)" if v is None else str(v)


def versions(db, remote) -> dict:
    """Versions of hotswap, Python and rclone, recorded with a go-live."""
    try:
        rclone = remote.version()
    except Exception:
        rclone = "unknown"
    return {"hotswap": __version__, "python": platform.python_version(), "rclone": rclone,
            "db_schema": db.get_meta("schema_version")}


def make_record(cfg, at: float, vers: dict | None = None, **extra) -> dict:
    """The go-live record: what was checked and the settings it is bound to."""
    return {"at": at, "config_hash": config_hash(cfg), "identity": identity(cfg), "safety": safety(cfg),
            "versions": vers or {}, **extra}


class Verdict(NamedTuple):
    """Whether a go-live record still allows live mode, and why not."""
    ok: bool
    why: str = ""
    safety: bool = False          # refused because of the bound settings: only a new go-live lifts it


def judge(raw: str | None, cfg, remote=None) -> Verdict:
    """May `cfg` run in live mode, given the stored record and the remote the daemon actually talks to?"""
    if raw is None:
        return Verdict(False, "there is no go-live record")
    try:
        rec = json.loads(raw)
        made_for = rec["identity"]
        now = identity(cfg)
        changed = [k for k in now if made_for.get(k) != now[k]]
        suspended, bound = rec.get("suspended"), rec.get("safety")
    except (ValueError, TypeError, KeyError, AttributeError):
        return Verdict(False, "the go-live record is unreadable")
    if changed:
        return Verdict(False, f"go-live was done for a different {', '.join(changed)}")
    base = getattr(remote, "base", None)
    if base is not None and base != now["drive_remote"]:
        return Verdict(False, f"the daemon talks to {base!r}, not to the configured {now['drive_remote']!r}")
    if suspended:
        return Verdict(False, str(suspended), True)
    if not isinstance(bound, dict):
        return Verdict(False, "the go-live record does not hold the safety settings (it was made by an older hotswap)", True)
    diff = [f"{k} changed from {_shown(bound.get(k))} to {_shown(v)}" for k, v in safety(cfg).items() if bound.get(k) != v]
    if diff:
        return Verdict(False, f"{'; '.join(diff)} since go-live", True)
    return Verdict(True)


def record_allows(raw: str | None, cfg, remote=None) -> tuple[bool, str]:
    """(allowed, reason) for a stored go-live record."""
    v = judge(raw, cfg, remote)
    return v.ok, v.why


def suspend(db, why: str) -> None:
    """Keep the record, but mark it unusable: putting the old value back is not enough, go-live must be run again."""
    rec = db.get_json(RECORD_KEY)
    if rec and not rec.get("suspended"):
        db.set_json(RECORD_KEY, {**rec, "suspended": why})


# ---- the config line -------------------------------------------------------------------------------------------------
_HEADER = re.compile(r"^\s*\[\s*([^\[\]]+?)\s*\]\s*(#.*)?$")


def set_mode_in_text(text: str, mode: str) -> str:
    """The config text with only [mode] mode changed; comments and layout stay. Raises ValueError if that cannot be
    done safely (the result is parsed and compared with the original)."""
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    section, header_at, done = None, None, False
    for i, line in enumerate(lines):
        m = _HEADER.match(line.rstrip("\r\n"))
        if m:
            section = m.group(1)
            if section == "mode":
                header_at = i
            continue
        if section == "mode" and not done:
            mm = re.match(r"""^(\s*mode\s*=\s*)(?:"[^"]*"|'[^']*')(.*)$""", line, re.DOTALL)
            if mm:
                lines[i] = f'{mm.group(1)}"{mode}"{mm.group(2)}'
                done = True
    if not done:
        if header_at is not None:
            lines.insert(header_at + 1, f'mode = "{mode}"\n')
        else:
            lines.append(f'\n[mode]\nmode = "{mode}"\n')
    new = "".join(lines)
    try:
        before, after = tomllib.loads(text), tomllib.loads(new)
        want = copy.deepcopy(before)
        want.setdefault("mode", {})["mode"] = mode
    except (tomllib.TOMLDecodeError, TypeError, AttributeError) as e:
        raise ValueError(f"cannot change the mode line: {e}")
    if after != want:
        raise ValueError('cannot change the mode line safely: write it as `mode = "..."` under a [mode] header')
    return new


def rewrite_mode(path: str, mode: str) -> bool:
    """Set the mode in the config file (through a symlink, keeping its permissions). True if the file changed."""
    from .util import atomic_write
    real = os.path.realpath(path)
    with open(real, "rb") as fh:
        old = fh.read().decode("utf-8")
    if tomllib.loads(old).get("mode", {}).get("mode", "dry-run") == mode:
        return False
    atomic_write(real, set_mode_in_text(old, mode).encode("utf-8"), mode=os.stat(real).st_mode & 0o777)
    return True


# ---- the pre-flight --------------------------------------------------------------------------------------------------
@dataclass
class Check:
    """One line of the go-live checklist."""
    name: str
    ok: bool
    detail: str

    def to_dict(self) -> dict:
        """The line as an API reply."""
        return dict(self.__dict__)


def preflight(svc, *, drive_up: bool, unit_file: str) -> list[Check]:
    """Every check runs, so a refusal lists everything that is wrong at once. Reads only."""
    out: list[Check] = []

    def add(name: str, problems: list, good: str) -> None:
        out.append(Check(name, not problems, "; ".join(problems) if problems else good))

    ctx, db = svc.ctx, svc.db
    cfg = ctx.cfg

    # config
    problems = []
    path = svc.config_path
    if not path or not os.path.isfile(path):
        problems.append(f"no config file at {path or '(none)'}: write one first")
    else:
        try:
            on_disk = load_config(path, live_allowed=True)
            if config_hash(on_disk) != config_hash(cfg):
                problems.append("the file differs from what the daemon is using: run `hotswap reload`, then a new dry-run")
            with open(path, "rb") as fh:
                set_mode_in_text(fh.read().decode("utf-8"), "live")
            if not os.access(os.path.realpath(path), os.W_OK):
                problems.append(f"{path} is not writable")
        except ConfigError as e:
            problems.append(f"invalid: {e}")
        except (ValueError, OSError) as e:
            problems.append(str(e))
    add("config", problems, f"{path} is valid and in use")
    add("mode", [] if cfg.mode.mode == "dry-run" else [f"the daemon is in {cfg.mode.mode} mode; go-live starts from dry-run"],
        "dry-run")

    # the area
    a, guard, problems = cfg.area, ctx.area, []
    if not a.area_id:
        problems.append("[area] area_id is not set")
    if not a.uuid and not a.label:
        problems.append("set [area] uuid (or label), so that only this filesystem is ever accepted")
    st = guard.check()
    if not st.ok:
        problems.append(st.detail)
    if a.uuid:
        got = guard.uuid_fn(a.mount)
        if got != a.uuid:
            problems.append(f"filesystem UUID is {got or 'unknown'}, the config expects {a.uuid}")
    if a.label:
        got = guard.label_fn(a.mount)
        if got != a.label:
            problems.append(f"filesystem label is {got or 'unknown'!r}, the config expects {a.label!r}")
    add("area", problems, f"{a.mount} is area {a.area_id!r} on the expected filesystem")

    problems = []
    if not a.require_mountpoint:
        problems.append("[area] require_mountpoint is false: the guard against an unmounted area is off")
    if os.path.islink(a.mount):
        problems.append(f"{a.mount} is a symlink")
    if not guard.ismount(a.mount):
        problems.append(f"{a.mount} is not a mount point")
    add("mountpoint guard", problems, "on, and the area is mounted")

    # Drive
    problems = []
    base = getattr(ctx.remote, "base", None)
    if base is not None and base != a.drive_remote.rstrip("/"):
        problems.append(f"the daemon talks to {base!r} but the config says {a.drive_remote!r}: restart hotswapd")
    if not drive_up:
        problems.append("Drive does not answer")
    add("remote", problems, f"{a.drive_remote} answers")

    # database and journal
    problems = []
    res = [r[0] for r in db.q("PRAGMA integrity_check")]
    if res != ["ok"]:
        problems.append("integrity check: " + "; ".join(res[:3]))
    if db.q("PRAGMA foreign_key_check"):
        problems.append("foreign key check failed")
    add("database", problems, "integrity check ok")

    problems = []
    open_txns = [t for t in ctx.journal.unfinished() if t["kind"] != "REMOTE_DELETE"]
    if open_txns:
        problems.append(f"{len(open_txns)} unfinished transaction(s): " +
                        ", ".join(f"#{t['id']} {t['kind']}" for t in open_txns[:5]))
    n = db.scalar("SELECT COUNT(*) FROM remote_ops WHERE status IN ('PLANNED','MOVED')", (), 0)
    if n:
        problems.append(f"{n} unfinished Drive operation(s)")
    n = db.scalar("SELECT COUNT(*) FROM files WHERE state IN ('EVICTING','RESTORING')", (), 0)
    if n:
        problems.append(f"{n} file(s) in the middle of an offload or restore")
    busy = [j for j in svc.jobs if j.state in ("queued", "running", "waiting_network")]
    if busy:
        problems.append(f"{len(busy)} job(s) queued or running: wait for them or `hotswap cancel`")
    if svc.clock_hold:
        problems.append("the system clock jumped (cleaner paused)"
                        + (": check the date, then `hotswap resolve --action clock-ok`"
                           if svc.ctx.clock_guard.pending() else ""))
    add("journal", problems, "nothing unfinished")

    rows = db.q("SELECT name,attention FROM containers WHERE attention IS NOT NULL ORDER BY name")
    add("attention", [f"{r['name']}: {r['attention']} (see `hotswap detail`, `hotswap resolve`)" for r in rows],
        "no container needs attention")

    # the last dry-run
    problems = []
    last = db.get_json(DRY_RUN_KEY)
    if not last:
        problems.append("no dry-run on record: run `hotswap offload <container>` in dry-run mode and read the plan")
    else:
        if not last.get("ok"):
            problems.append("the last dry-run had errors: " + "; ".join(last.get("errors", [])[:3]))
        if last.get("config_hash") != config_hash(cfg):
            problems.append("the config changed since the last dry-run: run it again")
    add("dry-run", problems, f"{last.get('files', 0)} file(s) planned, no errors" if last else "")

    # a normal (not editable) install has no repo beside the package: the installed copy of the unit counts then
    config_home = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    places = (unit_file, os.path.join(config_home, "systemd", "user", "hotswapd.service"))
    found = next((p for p in places if os.path.isfile(p)), "")
    add("unit file", [] if found else [f"missing: neither {places[0]} nor {places[1]} exists"], found)
    return out
