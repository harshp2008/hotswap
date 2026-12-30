"""The config loader: defaults, the full document from the design, validation errors and install paths."""
import pytest

from hotswap.config import build, default_config, load_config, resolve_paths
from hotswap.errors import ConfigError


def write(tmp_path, text):
    p = tmp_path / "config.toml"
    p.write_text(text)
    return str(p)


def test_empty_file_gives_all_defaults(tmp_path):
    cfg = load_config(write(tmp_path, ""))
    assert cfg.eviction.idle_days == 30
    assert cfg.eviction.low_free_gb == 6 and cfg.eviction.target_free_gb == 12
    assert cfg.mode.mode == "dry-run"
    assert cfg.area.mount == "/mnt/hotswap"  # a config value, not hard-coded in code paths
    assert cfg.keep.pinned_warn_pct == 60
    assert cfg.history.keep_days == 30 and cfg.history.auto_purge is True
    assert cfg.snapshots.enabled is False and cfg.snapshots.retention.keep_last == 10
    assert cfg.catalog_git.mode == "off"
    assert cfg.log.log_keep_days == 365 and cfg.gui.confirm_manual_offload is True
    assert cfg.quotas == {}


def test_missing_file_is_defaults(tmp_path):
    assert load_config(str(tmp_path / "nope.toml")).eviction.idle_days == 30


def test_full_document_from_the_spec_parses(tmp_path):
    text = """
[area]
mount = "/mnt/hotswap"
image = "/var/lib/hotswap/area.img"
size_gb = 92
drive_remote = "gdrive:HotSwap"
[mode]
mode = "dry-run"
[eviction]
idle_days = 30
low_free_gb = 6
target_free_gb = 12
max_txn_gb = 25
max_container_gb = 70
[activity]
settle_minutes = 10
scan_interval_min = 5
process_scan_sec = 60
[sync]
tpslimit = 4
transfers = 4
bwlimit_while_active = "5M"
bwlimit_idle = ""
delete_grace_hours = 24
max_user_delete_pct = 20
max_user_delete_files = 500
verify_full_every_days = 14
[restore]
restore_wait_minutes = 60
reserve_extra_gb = 2
[power]
pause_below_battery_pct = 0
[cache]
cache_max_gb = 5
[notify]
quiet_hours = "23:00-07:00"
[mount]
browse_mount = "~/Cloud"
[keep]
keep_paths = ["/mnt/hotswap/Projects/launcher"]
pinned_warn_pct = 60
[gui]
confirm_manual_offload = true
show_dry_run_banner = true
[log]
log_keep_days = 365
[history]
enabled = true
keep_days = 30
max_gb = 200
auto_purge = true
[catalog_git]
mode = "off"
[snapshots]
enabled = false
mode = "interval"
interval = "daily"
at = "03:00"
debounce_minutes = 15
only_on_ac = true
only_when_idle_min = 10
include_cloud = false
remote = "gdrive:HotSwap-Snapshots"
compression = "auto"
bwlimit = "5M"
max_gb = 300
check_every_days = 7
check_sample_pct = 5
prune_every_days = 7
[snapshots.retention]
auto_delete = false
keep_last = 10
keep_daily = 7
keep_weekly = 4
keep_monthly = 6
[quotas]
Games = 50
"""
    cfg = load_config(write(tmp_path, text))
    assert cfg.keep.keep_paths == ["/mnt/hotswap/Projects/launcher"]
    assert cfg.snapshots.retention.keep_monthly == 6
    assert cfg.quotas == {"Games": 50.0}
    assert cfg.notify.quiet_hours == "23:00-07:00"


@pytest.mark.parametrize("text,needle", [
    ("[eviction]\nlow_free_gb = 12\ntarget_free_gb = 6\n", "low_free_gb must be < target_free_gb"),
    ("[eviction]\nlow_free_gb = 6\ntarget_free_gb = 12\n[area]\nsize_gb = 12\n", "target_free_gb must be < "),
    ("[eviction]\nmax_container_gb = 85\n", "max_container_gb must be < size_gb - target_free_gb"),
    ("[eviction]\nidle_days = 0\n", "at least 3"),
    ("[eviction]\nidle_days = 2\n", "at least 3"),
    ("[activity]\nin_use_check = false\n", "cannot be turned off"),
    ("[activity]\nrecent_change_minutes = 5\n", "at least 10"),
    ("[eviction]\nidle_days = 3.5\n", "integer"),
    ("[mode]\nmode = \"yolo\"\n", "dry-run"),
    ("[mode]\nmode = \"live\"\n", "go-live"),
    ("[bogus]\nx = 1\n", "unknown section"),
    ("[eviction]\nidle_day = 30\n", "unknown key 'idle_day'"),
    ("[history]\nkeep_days = -1\n", "must be > 0"),
    ("[history]\nenabled = \"yes\"\n", "true or false"),
    ("[keep]\nkeep_paths = [\"relative\"]\n", "absolute"),
    ("[keep]\npinned_warn_pct = 150\n", "0..100"),
    ("[notify]\nquiet_hours = \"11pm-7am\"\n", "HH:MM"),
    ("[snapshots]\nmode = \"hourly\"\n", "interval"),
    ("[snapshots]\nat = \"3am\"\n", "HH:MM"),
    ("[snapshots.retention]\nkeep_last = -2\n", "must be >= 0"),
    ("[catalog_git]\nmode = \"weekly\"\n", "off"),
    ("[quotas]\nGames = 0\n", "GB > 0"),
    ("[quotas]\nGames = 500\n", "larger than the area"),
    ("[quotas]\n\"a/b\" = 5\n", "not a valid collection"),
    ("[eviction\nx=1\n", "syntax"),
])
def test_validation_rules_refuse_bad_values(tmp_path, text, needle):
    with pytest.raises(ConfigError) as ei:
        load_config(write(tmp_path, text))
    assert needle in str(ei.value)


def test_error_names_the_line(tmp_path):
    text = "[area]\nmount = \"/mnt/x\"\n\n[eviction]\nidle_days = 30\nlow_free_gb = 20\ntarget_free_gb = 12\n"
    with pytest.raises(ConfigError) as ei:
        load_config(write(tmp_path, text))
    assert ei.value.line == 6  # low_free_gb line
    assert "line 6" in str(ei.value)


def test_live_needs_go_live_record(tmp_path):
    p = write(tmp_path, "[mode]\nmode = \"live\"\n")
    with pytest.raises(ConfigError):
        load_config(p)
    assert load_config(p, live_allowed=True).mode.mode == "live"


def test_spec_default_80gb_would_violate_its_own_rule():
    """DECISIONS D1: with size_gb=80 the doc's own defaults fail the max_container rule."""
    with pytest.raises(ConfigError):
        build({"area": {"size_gb": 80}})


def test_with_changes_revalidates():
    cfg = default_config()
    c2 = cfg.with_changes(eviction={"low_free_gb": 1.0, "target_free_gb": 2.0, "max_container_gb": 5}, area={"size_gb": 10, "mount": "/tmp/x"})
    assert c2.eviction.low_free_gb == 1.0
    with pytest.raises(ConfigError):
        cfg.with_changes(eviction={"idle_days": 0})


def test_install_paths_are_configurable(tmp_path):
    cfg = build({"paths": {"db": "~/x/state.db", "socket": "/tmp/s.sock", "rclone_binary": "/opt/rclone"}})
    p = resolve_paths(cfg)
    assert p.db.endswith("/x/state.db") and p.socket == "/tmp/s.sock" and p.rclone_binary == "/opt/rclone"
    assert p.db.startswith("/")
