"""Config loader for ~/.config/hotswap/config.toml (see DESIGN.md "Config file").

Every key has a default, so an empty file works. Unknown keys are refused (a typo must never silently
change a safety value). Errors name the line. `mode = "live"` is refused unless `live_allowed` (D11).
The snapshot and catalog_git keys are parsed and validated only; those features are not built yet.
"""
from __future__ import annotations

import os
import re
import tomllib
from types import SimpleNamespace
from typing import Any

from .errors import ConfigError

# ---- schema: section -> key -> (type, default, check, message) -----------------------------------------------

def _pos(v):
    return v > 0


def _nonneg(v):
    return v >= 0


def _pct(v):
    return 0 <= v <= 100


def _enum(*vals):
    return lambda v: v in vals


def _hhmm(v):
    return bool(re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", v))


def _quiet(v):
    return v == "" or bool(re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d-([01]\d|2[0-3]):[0-5]\d", v))


STR, INT, FLT, BOOL, LST = "str", "int", "float", "bool", "list"

SCHEMA: dict[str, dict[str, tuple]] = {
    "area": {
        "mount": (STR, "/mnt/hotswap", lambda v: v.startswith("/"), "must be an absolute path"),
        "image": (STR, "", None, ""),  # legacy loop-image key, accepted and ignored (storage is a partition)
        "size_gb": (FLT, 92.0, _pos, "must be > 0"),
        "drive_remote": (STR, "gdrive:HotSwap", lambda v: v != "", "must not be empty"),
        "area_id": (STR, "", None, ""),
        "uuid": (STR, "", None, ""),
        "label": (STR, "", None, ""),          # filesystem label, checked like the UUID when set
        "require_mountpoint": (BOOL, True, None, ""),
    },
    "mode": {"mode": (STR, "dry-run", _enum("observe", "dry-run", "live"), 'must be "observe", "dry-run" or "live"')},
    "eviction": {
        "idle_days": (INT, 30, lambda v: v >= 3, "must be at least 3 (a shorter idle time offloads what you still use)"),
        "low_free_gb": (FLT, 6.0, _pos, "must be > 0"),
        "target_free_gb": (FLT, 12.0, _pos, "must be > 0"),
        "max_txn_gb": (FLT, 25.0, _pos, "must be > 0"),
        "max_container_gb": (FLT, 70.0, _pos, "must be > 0"),
    },
    "activity": {
        "settle_minutes": (FLT, 10.0, _nonneg, "must be >= 0"),
        "scan_interval_min": (FLT, 5.0, _pos, "must be > 0"),
        "process_scan_sec": (FLT, 60.0, _pos, "must be > 0"),
        # Q4: the wall clock running this far ahead of the time that really passed is a clock fault: pause
        "clock_jump_hours": (FLT, 24.0, lambda v: v >= 1, "must be at least 1"),
        # integrity campaign, Stage 4 (D44): a container changed within this window is "active": never offloaded,
        # automatically or by hand (`--trial` aside). settle_minutes stays the sync's wait for writes to settle.
        "recent_change_minutes": (FLT, 360.0, lambda v: v >= 10, "must be at least 10"),
        # the open-file check before any offload, lock or delete cannot be switched off
        "in_use_check": (BOOL, True, lambda v: v is True, "cannot be turned off: an offload of a folder in use would "
                         "pull files from under a running program"),
    },
    "sync": {
        "tpslimit": (FLT, 4.0, _pos, "must be > 0"),
        "transfers": (INT, 4, lambda v: v >= 1, "must be >= 1"),
        "checkers": (INT, 8, lambda v: v >= 1, "must be >= 1"),
        "batch_files": (INT, 1000, lambda v: v >= 1, "must be >= 1"),      # one rclone call moves at most this many files
        "batch_gb": (FLT, 2.0, _pos, "must be > 0"),                      # ... and about this many bytes (D29)
        "probe_timeout_s": (FLT, 10.0, _pos, "must be > 0"),             # total time of one "is Drive there?" check
        "contimeout_s": (FLT, 5.0, _pos, "must be > 0"),                 # rclone --contimeout
        "io_timeout_s": (FLT, 60.0, _pos, "must be > 0"),                # rclone --timeout (idle connection)
        "retries": (INT, 2, lambda v: v >= 1, "must be >= 1"),
        "low_level_retries": (INT, 3, lambda v: v >= 1, "must be >= 1"),
        "watch_after_s": (FLT, 20.0, _pos, "must be > 0"),               # a longer call is checked with the probe
        "bwlimit_while_active": (STR, "5M", None, ""),
        "bwlimit_idle": (STR, "", None, ""),
        "delete_grace_hours": (FLT, 24.0, _nonneg, "must be >= 0"),
        "max_user_delete_pct": (FLT, 20.0, _pct, "must be 0..100"),
        "max_user_delete_files": (INT, 500, lambda v: v >= 1, "must be >= 1"),
        "verify_full_every_days": (FLT, 14.0, _pos, "must be > 0"),
        "daily_upload_cap_gb": (FLT, 600.0, _pos, "must be > 0"),
    },
    "restore": {
        "restore_wait_minutes": (FLT, 60.0, _pos, "must be > 0"),
        "reserve_extra_gb": (FLT, 2.0, _nonneg, "must be >= 0"),
    },
    "power": {"pause_below_battery_pct": (INT, 0, _pct, "must be 0..100")},
    "cache": {"cache_max_gb": (FLT, 5.0, _pos, "must be > 0")},
    "notify": {"quiet_hours": (STR, "", _quiet, 'must be "" or "HH:MM-HH:MM"')},
    "mount": {"browse_mount": (STR, "~/Cloud", None, "")},
    "keep": {
        "keep_paths": (LST, [], lambda v: all(isinstance(x, str) and x.startswith("/") for x in v),
                       "must be a list of absolute paths"),
        "pinned_warn_pct": (FLT, 60.0, _pct, "must be 0..100"),
    },
    "gui": {
        "confirm_manual_offload": (BOOL, True, None, ""),
        "show_dry_run_banner": (BOOL, True, None, ""),
    },
    "log": {"log_keep_days": (INT, 365, lambda v: v >= 1, "must be >= 1")},
    "history": {
        "enabled": (BOOL, True, None, ""),
        "keep_days": (FLT, 30.0, _pos, "must be > 0"),
        "max_gb": (FLT, 200.0, _pos, "must be > 0"),
        "auto_purge": (BOOL, True, None, ""),
    },
    "catalog_git": {"mode": (STR, "off", _enum("off", "daily", "per_change"), 'must be "off", "daily" or "per_change"')},
    "snapshots": {
        "enabled": (BOOL, False, None, ""),
        "mode": (STR, "interval", _enum("interval", "per_change", "both"), 'must be "interval", "per_change" or "both"'),
        "interval": (STR, "daily", _enum("hourly", "daily", "weekly", "manual"), 'must be hourly/daily/weekly/manual'),
        "at": (STR, "03:00", _hhmm, 'must be "HH:MM"'),
        "debounce_minutes": (FLT, 15.0, _nonneg, "must be >= 0"),
        "only_on_ac": (BOOL, True, None, ""),
        "only_when_idle_min": (FLT, 10.0, _nonneg, "must be >= 0"),
        "include_cloud": (BOOL, False, None, ""),
        "remote": (STR, "gdrive:HotSwap-Snapshots", None, ""),
        "compression": (STR, "auto", _enum("auto", "off", "max"), 'must be "auto", "off" or "max"'),
        "bwlimit": (STR, "5M", None, ""),
        "max_gb": (FLT, 300.0, _pos, "must be > 0"),
        "check_every_days": (FLT, 7.0, _pos, "must be > 0"),
        "check_sample_pct": (FLT, 5.0, lambda v: 0 < v <= 100, "must be in (0, 100]"),
        "prune_every_days": (FLT, 7.0, _pos, "must be > 0"),
    },
    "snapshots.retention": {
        "auto_delete": (BOOL, False, None, ""),
        "keep_last": (INT, 10, _nonneg, "must be >= 0"),
        "keep_daily": (INT, 7, _nonneg, "must be >= 0"),
        "keep_weekly": (INT, 4, _nonneg, "must be >= 0"),
        "keep_monthly": (INT, 6, _nonneg, "must be >= 0"),
    },
    "scan_stats": {  # `hotswap scan-stats`: packed mode is suggested above many_files AND below small_median_mb
        "many_files": (INT, 2000, lambda v: v >= 1, "must be >= 1"),
        "small_median_mb": (FLT, 1.0, _pos, "must be > 0"),
    },
    "hooks": {  # phase 5b: onboarding/offboarding scripts (outside the containers); see hotswap/hooks.py
        "enabled": (BOOL, True, None, ""),
        "timeout_s": (FLT, 60.0, _pos, "must be > 0"),
        "extra_path": (STR, "", None, ""),
        "reconcile_max_per_tick": (INT, 20, lambda v: v >= 1, "must be >= 1"),
    },
    "paths": {  # install locations are config values (D21); empty = XDG default resolved by resolve_paths()
        "db": (STR, "", None, ""),
        "state_dir": (STR, "", None, ""),
        "cache_dir": (STR, "", None, ""),
        "socket": (STR, "", None, ""),
        "lock_file": (STR, "", None, ""),
        "rclone_binary": (STR, "rclone", None, ""),
        "rclone_config": (STR, "", None, ""),
        "hooks_dir": (STR, "", None, ""),          # default $XDG_DATA_HOME/hotswap/hooks
        "parked_dir": (STR, "", None, ""),         # default $XDG_DATA_HOME/hotswap/parked
        "applications_dir": (STR, "", None, ""),   # default $XDG_DATA_HOME/applications (.desktop launchers)
        "bin_dir": (STR, "", None, ""),            # default ~/.local/bin
    },
}
# free-form tables: [quotas] collection -> GB
FREEFORM = {"quotas"}


class Config(SimpleNamespace):
    """Attribute access: cfg.eviction.idle_days. `quotas` is a dict name -> GB."""

    def to_dict(self) -> dict:
        """The whole config as plain dicts and lists."""
        def conv(v):
            if isinstance(v, SimpleNamespace):
                return {k: conv(x) for k, x in v.__dict__.items()}
            if isinstance(v, dict):
                return {k: conv(x) for k, x in v.items()}
            return list(v) if isinstance(v, list) else v
        return {k: conv(v) for k, v in self.__dict__.items()}

    def with_changes(self, **sections) -> "Config":
        """Copy with section overrides, e.g. cfg.with_changes(eviction={"low_free_gb": 1}); re-validated."""
        d = self.to_dict()
        for sec, vals in sections.items():
            d.setdefault(sec, {}).update(vals)
        return build(d, live_allowed=True)


def _coerce(kind: str, v: Any) -> Any:
    if kind == STR:
        if not isinstance(v, str):
            raise TypeError("expected a string")
        return v
    if kind == BOOL:
        if not isinstance(v, bool):
            raise TypeError("expected true or false")
        return v
    if kind == INT:
        if isinstance(v, bool) or not isinstance(v, int):
            raise TypeError("expected an integer")
        return v
    if kind == FLT:
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise TypeError("expected a number")
        return float(v)
    if kind == LST:
        if not isinstance(v, list):
            raise TypeError("expected a list")
        return list(v)
    raise AssertionError(kind)


def _find_line(text: str | None, section: str, key: str | None) -> int | None:
    if not text:
        return None
    cur = ""
    for i, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        m = re.match(r"^\[\s*([^\]]+?)\s*\]\s*(#.*)?$", line)
        if m:
            cur = m.group(1).replace(" ", "")
            if key is None and cur == section:
                return i
            continue
        if cur == section and key and re.match(rf"^{re.escape(key)}\s*=", line):
            return i
        if cur == section and key and re.match(rf'^"{re.escape(key)}"\s*=', line):
            return i
    return None


def build(raw: dict, *, live_allowed: bool = False, text: str | None = None) -> Config:
    """A validated `Config` from parsed TOML; unknown sections, keys and bad values are refused."""
    cfg = Config()
    for sec in raw:
        if sec not in SCHEMA and sec not in FREEFORM and not (sec == "snapshots"):
            raise ConfigError(f"unknown section [{sec}]", line=_find_line(text, sec, None), key=sec)

    def flat(sec: str) -> dict:
        if "." in sec:
            a, b = sec.split(".", 1)
            return raw.get(a, {}).get(b, {}) if isinstance(raw.get(a, {}), dict) else {}
        return raw.get(sec, {})

    for sec, keys in SCHEMA.items():
        given = flat(sec)
        if not isinstance(given, dict):
            raise ConfigError(f"[{sec}] must be a table", line=_find_line(text, sec, None), key=sec)
        for k in given:
            if k not in keys:
                if sec == "snapshots" and k == "retention":
                    continue
                raise ConfigError(f"unknown key '{k}' in [{sec}]", line=_find_line(text, sec, k), key=k)
        ns = SimpleNamespace()
        for k, (kind, default, check, msg) in keys.items():
            v = given.get(k, default)
            try:
                v = _coerce(kind, v)
            except TypeError as e:
                raise ConfigError(f"[{sec}] {k}: {e}", line=_find_line(text, sec, k), key=k)
            if check is not None and not check(v):
                raise ConfigError(f"[{sec}] {k} = {v!r}: {msg}", line=_find_line(text, sec, k), key=k)
            setattr(ns, k, v)
        if "." in sec:
            parent, child = sec.split(".", 1)
            setattr(getattr(cfg, parent), child, ns) if hasattr(cfg, parent) else None
            continue
        setattr(cfg, sec, ns)
    # snapshots.retention attaches to snapshots (built in order: snapshots before snapshots.retention)
    quotas = raw.get("quotas", {})
    if not isinstance(quotas, dict):
        raise ConfigError("[quotas] must be a table", line=_find_line(text, "quotas", None), key="quotas")
    q: dict[str, float] = {}
    for name, val in quotas.items():
        if isinstance(val, bool) or not isinstance(val, (int, float)) or val <= 0:
            raise ConfigError(f"[quotas] {name}: must be a number of GB > 0", line=_find_line(text, "quotas", name), key=name)
        if "/" in name or name.startswith("."):
            raise ConfigError(f"[quotas] {name}: not a valid collection name", line=_find_line(text, "quotas", name), key=name)
        q[name] = float(val)
    cfg.quotas = q
    _cross_validate(cfg, text)
    if cfg.mode.mode == "live" and not live_allowed:
        raise ConfigError('mode = "live" can only be enabled by `hotswap go-live` (no go-live record found)',
                          line=_find_line(text, "mode", "mode"), key="mode")
    return cfg


def _cross_validate(cfg: Config, text: str | None) -> None:
    e, a = cfg.eviction, cfg.area
    if not e.low_free_gb < e.target_free_gb:
        raise ConfigError("[eviction] low_free_gb must be < target_free_gb",
                          line=_find_line(text, "eviction", "low_free_gb"), key="low_free_gb")
    if not e.target_free_gb < a.size_gb:
        raise ConfigError("[eviction] target_free_gb must be < [area] size_gb",
                          line=_find_line(text, "eviction", "target_free_gb"), key="target_free_gb")
    if not e.max_container_gb < a.size_gb - e.target_free_gb:
        raise ConfigError("[eviction] max_container_gb must be < size_gb - target_free_gb "
                          f"({e.max_container_gb} >= {a.size_gb - e.target_free_gb})",
                          line=_find_line(text, "eviction", "max_container_gb"), key="max_container_gb")
    for name, gbv in cfg.quotas.items():
        if gbv > a.size_gb:
            raise ConfigError(f"[quotas] {name} = {gbv} is larger than the area ({a.size_gb} GB)",
                              line=_find_line(text, "quotas", name), key=name)


def default_config() -> Config:
    """The config with every default."""
    return build({}, live_allowed=False)


def load_config(path: str | None, *, live_allowed: bool = False) -> Config:
    """Read and validate the config file; a missing file gives the defaults."""
    if path is None or not os.path.exists(path):
        return default_config()
    with open(path, "rb") as fh:
        data = fh.read()
    text = data.decode("utf-8", "replace")
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        m = re.search(r"line (\d+)", str(e))
        raise ConfigError(f"TOML syntax error: {e}", line=int(m.group(1)) if m else None)
    return build(raw, live_allowed=live_allowed, text=text)


# ---- install paths --------------------------------------------------------------------------------------------

def _x(p: str) -> str:
    return os.path.expanduser(os.path.expandvars(p))


def resolve_paths(cfg: Config) -> SimpleNamespace:
    """Where the database, socket, state folders and rclone files are (XDG defaults unless set)."""
    p = cfg.paths
    home = os.path.expanduser("~")
    data = os.environ.get("XDG_DATA_HOME") or os.path.join(home, ".local", "share")
    state = os.environ.get("XDG_STATE_HOME") or os.path.join(home, ".local", "state")
    cache = os.environ.get("XDG_CACHE_HOME") or os.path.join(home, ".cache")
    run = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    state_dir = _x(p.state_dir) if p.state_dir else os.path.join(state, "hotswap")
    return SimpleNamespace(
        db=_x(p.db) if p.db else os.path.join(data, "hotswap", "state.db"),
        state_dir=state_dir,
        plans_dir=os.path.join(state_dir, "plans"),
        log_file=os.path.join(state_dir, "hotswap.log"),
        cache_dir=_x(p.cache_dir) if p.cache_dir else os.path.join(cache, "hotswap"),
        socket=_x(p.socket) if p.socket else os.path.join(run, "hotswap.sock"),
        lock_file=_x(p.lock_file) if p.lock_file else os.path.join(run, "hotswapd.lock"),
        rclone_binary=_x(p.rclone_binary),
        rclone_config=_x(p.rclone_config) if p.rclone_config else "",
        hooks_dir=_x(p.hooks_dir) if p.hooks_dir else os.path.join(data, "hotswap", "hooks"),
        parked_dir=_x(p.parked_dir) if p.parked_dir else os.path.join(data, "hotswap", "parked"),
        applications_dir=_x(p.applications_dir) if p.applications_dir else os.path.join(data, "applications"),
        bin_dir=_x(p.bin_dir) if p.bin_dir else os.path.join(home, ".local", "bin"),
    )


def default_config_path() -> str:
    """The config file used when none is named."""
    env = os.environ.get("HOTSWAP_CONFIG")
    if env:
        return _x(env)
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "hotswap", "config.toml")
