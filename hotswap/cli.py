"""hotswap: the command line client. It only talks to the daemon over the socket; it never writes the database,
touches Drive or changes locks. `--json` prints the raw reply; otherwise a short human summary."""
from __future__ import annotations

import argparse
import json
import os
import sys

from .api import Client
from .config import default_config, default_config_path, load_config, resolve_paths
from .errors import ConfigError
from .golive import BOUND
from .util import human


JOB_COMMANDS = ("offload", "restore", "make-room", "verify")          # they queue a job and wait for it
STOPPED = ("you stopped waiting. If the command was still waiting for its turn, it was taken back and nothing is done. If it had "
           "started, it runs to its end: `hotswap log` shows it.")
STOPPED_JOB = ("you stopped waiting. The job stays in the queue and runs: `hotswap jobs` shows it, `hotswap cancel <job>` stops it.")


def socket_path(args) -> str:
    """The daemon's socket: `--socket`, else `HOTSWAP_SOCKET`, else the config."""
    if args.socket:
        return args.socket
    env = os.environ.get("HOTSWAP_SOCKET")
    if env:
        return env
    try:
        cfg = load_config(default_config_path(), live_allowed=True)
    except ConfigError:
        cfg = default_config()
    return resolve_paths(cfg).socket


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="hotswap", description="Control the hotswap daemon (default mode: dry-run).")
    ap.add_argument("--socket", help="daemon socket (default: $HOTSWAP_SOCKET or from config)")
    ap.add_argument("--json", action="store_true", help="print the raw JSON reply")
    ap.add_argument("--who", default="user", choices=["user", "app"], help=argparse.SUPPRESS)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add(name, help_, *opts):
        p = sub.add_parser(name, help=help_)
        for o in opts:
            o(p)
        return p

    def pos(name, **kw):
        return lambda p: p.add_argument(name, **kw)

    def flag(name, **kw):
        return lambda p: p.add_argument(name, **kw)

    st = sub.add_parser("steam", help="move a Steam/Heroic-Steam game into the area and manage it (add|remove|list)")
    sts = st.add_subparsers(dest="steam_op", required=True)
    sa = sts.add_parser("add", help="move <library>/steamapps/common/<game> into Games/, leave a symlink, register, sync, verify")
    sa.add_argument("appid")
    sa.add_argument("--delete-original", action="store_true",
                    help="delete the original copy in Steam's folder once every file was checked and verify passed")
    sr = sts.add_parser("remove", help="the reverse: restore if needed, unregister, move the game back into Steam's folder")
    sr.add_argument("appid")
    sr.add_argument("--delete-area-copy", action="store_true", help="delete the copy in Games/ after the checked move back")
    sl = sts.add_parser("list", help="Steam games and where each one is")
    for p in (sa, sr, sl):
        p.add_argument("--steam-root", help="Steam folder (default ~/.steam/steam)")

    add("status", "daemon, area and notices")
    add("list", "managed containers", flag("--state"), flag("--collection"))
    add("detail", "one container with its signals and journal", pos("container"))
    add("notices", "unread notices", flag("--ack", action="store_true", help="mark the ones shown as read"))
    add("job", "one job", pos("job", type=int), flag("--wait", type=float, default=0))
    add("tree", "collections / the files of a container", pos("container", nargs="?"), flag("--prefix", default=""))
    add("preflight", "check a path before registering", pos("path"), flag("--kind", default="container"), flag("--mode", default="dir"))
    add("register", "register a container (or --collection)", pos("path"), flag("--collection", action="store_true"),
        flag("--mode", default="dir"))
    add("unregister", "stop managing a container (local data stays)", pos("container"))
    add("keep", "pin a container local", pos("container"))
    add("unkeep", "unpin a container", pos("container"))
    add("offload", "free local space for a container", pos("container"), flag("--force", action="store_true"),
        flag("--confirm-large", action="store_true"), flag("--no-wait", action="store_true"),
        flag("--trial", action="store_true", help="skip the quiet window after a change (dry-run, or only the "
             "container named hotswap-trial when live); never skips the in-use check"))
    add("restore", "bring a container back", pos("container"), flag("--queue-if-offline", action="store_true"),
        flag("--no-wait", action="store_true"))
    add("cancel", "cancel a running or queued job", pos("job", nargs="?", type=int), flag("--container"))
    add("log", "operation log", flag("--since"), flag("--container"), flag("--kind"), flag("--limit", type=int, default=50),
        flag("--txns", action="store_true"))
    add("undo", "undo a log entry", pos("id", type=int))
    add("history-list", "old versions kept on Drive", pos("container", nargs="?"), flag("--path"))
    add("history-restore", "restore an older version", pos("container", nargs="?"), flag("--path", required=True),
        flag("--at"), flag("--version"), flag("--replace-local", action="store_true"))
    add("rebuild", "rebuild the database from markers and Drive manifests", flag("--dry", action="store_true"))
    add("touch", "mark a container as used now", pos("container"))
    add("resolve", "resolve an Attention state, or confirm the clock", pos("container", nargs="?"),
        flag("--action", required=True, help="restore, confirm_delete, reupload, clear or rewrite_manifest for a "
             "container; clock-ok (no container) says the date is right after a clock jump"))
    add("make-room", "free at least N GB now", flag("--gb", type=float, required=True))
    add("sync", "sync now", pos("container", nargs="?"))
    add("scan", "rescan the area")
    add("jobs", "queued and running jobs")
    add("doctor", "self-checks")
    vp = add("verify", "re-hash local files and compare with the recorded hash and live Drive (read-only)",
             pos("container", nargs="?"), flag("--all", action="store_true"), flag("--verbose", action="store_true"))
    vp.description = ("Read-only integrity check. Every local file is re-hashed and compared with the hash in the database "
                      "and with the live Drive MD5 and the manifest; offloaded files are checked on Drive. Prints every "
                      "problem (MISMATCH, MISSING, EXTRA, UNREADABLE) and a summary (a PENDING_REPAIR line is no problem: "
                      "hotswap finishes that by itself); --verbose prints every file. Exit "
                      "code 0 when everything is right, 4 when anything is wrong. Writes nothing (a locked container is "
                      "opened for the length of one file at a time, as a restore does, and closed again).")
    add("reload", "reload the config file")
    glp = add("go-live", "leave dry-run: offloads delete local files for real (runs a pre-flight first)")
    glp.description = ("Leave dry-run. The go-live record holds the area identity and these safety settings: "
                       f"{', '.join(BOUND)}. Changing one of them returns hotswap to dry-run until go-live is run again. "
                       "The record is a plain database value: it protects against mistakes, not against an attacker "
                       "(anything running as you can write it).")
    gl = glp.add_mutually_exclusive_group()
    gl.add_argument("--revoke", action="store_true", help="return to dry-run at once")
    gl.add_argument("--check", action="store_true", help="run the pre-flight only and change nothing")
    add("watch", "print the event stream")
    hp = add("hook", "onboarding/offboarding scripts, launchers and links of a container (phase 5b)")
    hs = hp.add_subparsers(dest="hook_op", required=True)

    def hcont(p, optional=False):
        if optional:
            p.add_argument("--container", default=os.environ.get("HOTSWAP_CONTAINER_ID"),
                           help="default: $HOTSWAP_CONTAINER_ID (set inside a hook script)")
        else:
            p.add_argument("container")

    de = hs.add_parser("desktop-entry", help="ensure|remove a launcher in ~/.local/share/applications (idempotent)")
    de.add_argument("action", choices=["ensure", "remove"])
    hcont(de, True)
    de.add_argument("--name", help="entry name (remove: all entries of the container when left out)")
    de.add_argument("--exec", dest="exec_rel", help="executable, relative to the container root")
    de.add_argument("--icon", help="icon file, relative to the container root")
    de.add_argument("--categories")
    de.add_argument("--on-offload", choices=["remove", "park", "restore_on_launch"], default="remove")
    bl = hs.add_parser("bin-link", help="ensure|remove a symlink in ~/.local/bin (idempotent)")
    bl.add_argument("action", choices=["ensure", "remove"])
    hcont(bl, True)
    bl.add_argument("--name")
    bl.add_argument("--target", help="target, relative to the container root")
    for op, h in (("status", "mode, approval and artifacts"), ("show", "the scripts and the form"), ("approve", "approve the scripts as they are now"),
                  ("reset", "regenerate both scripts from form.json (hand edits are lost)"), ("enable", "turn hooks on"),
                  ("disable", "turn hooks off (launchers are removed)"), ("upload", "copy the scripts to Drive .meta now")):
        hcont(hs.add_parser(op, help=h))
    hl = hs.add_parser("log", help="recent script runs")
    hcont(hl)
    hl.add_argument("--limit", type=int, default=20)
    hr = hs.add_parser("run", help="run a script now (previews with HOTSWAP_DRY_RUN=1 unless the daemon is live)")
    hcont(hr)
    hr.add_argument("event", choices=["onboard", "offboard"])
    hr.add_argument("--dry", action="store_true")
    hf = hs.add_parser("form", help="save form.json and generate both scripts from it (approved on save)")
    hcont(hf)
    hf.add_argument("--file", required=True, help="form JSON file, or - for stdin")
    ha = hs.add_parser("adopt", help="adopt a launcher an installer wrote into a container")
    ha.add_argument("file")
    ha.add_argument("--on-offload", choices=["park", "remove"], default="park",
                    help="only park is allowed: an installer's file cannot be regenerated ('remove' is refused)")
    hs.add_parser("dismiss", help="stop offering a launcher").add_argument("file")
    hs.add_parser("offers", help="launchers waiting to be adopted")
    hs.add_parser("watch", help="look for new launchers now")
    add("run", "restore a container if needed, then start a command (the launch wrapper)", pos("container"),
        flag("--wait-minutes", type=float, default=None),
        flag("command", nargs=argparse.REMAINDER, help="-- command [args...]"))
    add("scan-stats", "count and size the files under a path (read-only, no daemon needed)", pos("path"),
        flag("--many-files", type=int, help="default: [scan_stats] many_files (2000)"),
        flag("--small-median-mb", type=float, help="default: [scan_stats] small_median_mb (1.0)"),
        flag("--config", help="config file (default: the usual one)"))
    add("setup-area","create the area identity and the Games/Projects/Files folders (asks first)",
        flag("--config", help="config file (default: the usual one)"))
    return ap


def setup_area(cfg, *, ismount_fn=os.path.ismount, uuid_fn=None, input_fn=input, out=sys.stdout) -> int:
    """Runs locally (no daemon): show exactly what would be created, ask y/n, then create only that."""
    from .area import SetupRefused, fs_uuid, setup_apply, setup_plan
    try:
        plan = setup_plan(cfg, ismount_fn=ismount_fn, uuid_fn=uuid_fn or fs_uuid)
    except SetupRefused as e:
        print(f"hotswap setup-area: refused: {e}", file=sys.stderr)
        return 1
    if not plan:
        print(f"{cfg.area.mount} is already set up (identity {cfg.area.area_id!r}, all folders present). Nothing to do.",
              file=out)
        return 0
    print(f"hotswap setup-area would create in {cfg.area.mount}:", file=out)
    for what, path, note in plan:
        print(f"  {what:<6} {path}   ({note})", file=out)
    print("Nothing else is written. Registering the collections is a separate step (hotswap register --collection).",
          file=out)
    try:
        ans = input_fn("Create these? [y/N] ").strip().lower()
    except EOFError:
        ans = ""
    if ans not in ("y", "yes"):
        print("nothing created", file=out)
        return 1
    try:
        for p in setup_apply(plan, cfg.area.area_id):
            print(f"created {p}", file=out)
    except FileExistsError as e:
        print(f"hotswap setup-area: stopped, {e.filename} appeared meanwhile; nothing was replaced", file=sys.stderr)
        return 1
    return 0


def scan_stats(a) -> int:
    """Runs locally (no daemon) and writes nothing."""
    from . import scanstats
    try:
        cfg = load_config(a.config or default_config_path(), live_allowed=True)
    except ConfigError as e:
        if a.config:
            print(f"hotswap scan-stats: config error: {e}", file=sys.stderr)
            return 1
        print(f"hotswap scan-stats: config error: {e}; using the default thresholds", file=sys.stderr)
        cfg = default_config()
    try:
        stats = scanstats.collect(a.path)
    except OSError as e:
        print(f"hotswap scan-stats: cannot read {a.path}: {e.strerror}", file=sys.stderr)
        return 1
    many = a.many_files if a.many_files is not None else cfg.scan_stats.many_files
    median = a.small_median_mb if a.small_median_mb is not None else cfg.scan_stats.small_median_mb
    stats["recommendation"] = scanstats.recommend(stats, many, median)
    print(json.dumps(stats, indent=2) if a.json else scanstats.report(stats))
    return 0


def _args_for(a) -> dict:
    c = a.cmd
    if c == "go-live":
        return {"revoke": a.revoke, "check": a.check}
    if c == "list":
        return {k: v for k, v in (("state", a.state), ("collection", a.collection)) if v}
    if c == "hook":
        return _hook_args(a)
    if c in ("detail",):
        return {"container": a.container}
    if c == "job":
        return {"job": a.job, "wait": a.wait}
    if c == "tree":
        return {"container": a.container, "prefix": a.prefix} if a.container else {}
    if c == "preflight":
        return {"path": os.path.abspath(a.path), "kind": a.kind, "mode": a.mode}
    if c == "register":
        d = {"path": os.path.abspath(a.path), "mode": a.mode}
        if a.collection:
            d["kind"] = "collection"
        return d
    if c in ("unregister", "keep", "unkeep", "touch"):
        return {"container": a.container}
    if c == "offload":
        return {"container": a.container, "force": a.force, "confirm_large": a.confirm_large, "trial": a.trial,
                "wait": 0 if a.no_wait else 3600}
    if c == "restore":
        return {"container": a.container, "queue_if_offline": a.queue_if_offline, "wait": 0 if a.no_wait else 3600}
    if c == "cancel":
        return {"job": a.job, "container": a.container}
    if c == "log":
        return {"since": a.since, "container": a.container, "kind": a.kind, "limit": a.limit, "txns": a.txns}
    if c == "undo":
        return {"id": a.id}
    if c == "history-list":
        return {k: v for k, v in (("container", a.container), ("path", a.path)) if v}
    if c == "history-restore":
        return {"container": a.container, "path": a.path, "at": a.at, "version": a.version, "replace_local": a.replace_local}
    if c == "rebuild":
        return {"dry": a.dry}
    if c == "notices":
        return {"ack": a.ack}
    if c == "resolve":
        return {"container": a.container, "action": a.action}
    if c == "verify":
        return {"all": True} if a.all or not a.container else {"container": a.container}
    if c == "make-room":
        return {"gb": a.gb}
    if c == "sync":
        return {"container": a.container} if a.container else {}
    return {}


def _hook_args(a) -> dict:
    op = a.hook_op
    if op in ("desktop-entry", "bin-link"):
        if not a.container:
            return {"op": op, "action": a.action}                      # the daemon reports the missing container
        d = {"op": op, "action": a.action, "container": a.container, "name": a.name, "reason": os.environ.get("HOTSWAP_REASON", "offload")}
        if op == "desktop-entry":
            d.update({"exec": a.exec_rel, "icon": a.icon, "categories": a.categories, "on_offload": a.on_offload})
        else:
            d["target"] = a.target
        return d
    if op in ("adopt", "dismiss"):
        d = {"op": op, "file": os.path.abspath(a.file)}
        if op == "adopt":
            d["on_offload"] = a.on_offload
        return d
    if op in ("offers", "watch"):
        return {"op": op}
    d = {"op": op, "container": a.container}
    if op == "log":
        d["limit"] = a.limit
    if op == "run":
        d.update({"event": a.event, "dry": a.dry})
    if op == "form":
        raw = sys.stdin.read() if a.file == "-" else open(a.file, encoding="utf-8").read()
        d["form"] = json.loads(raw)
    return d


def _human(cmd: str, r: dict) -> str:
    if cmd == "status":
        a = r["area"]
        lines = [f"daemon {r['daemon_state']}  mode {r['mode']}{' (dry-run)' if r['dry_run'] else ''}",
                 f"area {a['mount']}: {human(a['free_bytes'])} free of {human(a['size_bytes'])} "
                 f"(low {human(a['low_bytes'])}, target {human(a['target_bytes'])})  {a.get('state', '')}",
                 "containers: " + ", ".join(f"{k} {v}" for k, v in sorted(r["containers"].items()))]
        for w in r["warnings"]:
            lines.append("warning: " + w["message"])
        for n in r["notices"]:
            lines.append(f"[{n['severity']}] {n['message']}")
        for j in r["jobs"]:
            lines.append(f"job {j['id']} {j['kind']} {j.get('container') or ''} {j['state']}")
        return "\n".join(lines)
    if cmd == "list":
        rows = r.get("containers", [])
        return "\n".join(f"{c['state']:<10} {human(c.get('local_bytes', 0)):>10}  {c['collection']}/{c['name']}"
                         f"{'  [pinned]' if c.get('pinned') else ''}" for c in rows) or "(none)"
    if cmd == "go-live":
        return _human_go_live(r)
    if cmd == "verify":
        return _human_verify(r)
    if cmd == "log":
        return "\n".join(f"{e['id']:>5} {e['who']:<4} {e['kind']:<12} {e.get('summary', '')}" for e in r["entries"]) or "(empty)"
    return json.dumps(r, indent=2, default=str)


def _human_verify(r: dict, verbose: bool = False) -> str:
    res = r.get("result") or {}
    if r.get("error"):
        return f"verify failed: {r['error'].get('message')}"
    lines = []
    for c in res.get("containers", []):
        for f in c["files"]:
            if verbose or f["status"] not in ("OK", "PENDING", "DELETED"):
                lines.append(f"{f['status']:<10} {f['where']:<11} {c['container']}/{f['path']}"
                             + (f"  ({f['detail']})" if f["detail"] else ""))
        cnt = ", ".join(f"{k} {v}" for k, v in sorted(c["counts"].items()))
        lines.append(f"{'ok  ' if c['ok'] else 'FAIL'} {c['container']}: {cnt or 'no files'}")
    lines.append(("all verified: " if res.get("ok") else f"PROBLEMS: {res.get('problems', 0)}; ")
                 + ", ".join(f"{k} {v}" for k, v in sorted(res.get("counts", {}).items())))
    return "\n".join(lines)


def _human_go_live(r: dict) -> str:
    if "revoked" in r:
        lines = [f"mode is now {r['mode']}" if r["revoked"] else f"hotswap was not live (mode {r['mode']})"]
        if r["stopped_jobs"]:
            lines.append(f"stopped job(s) {', '.join(map(str, r['stopped_jobs']))}: nothing more is deleted. If an offload "
                         "was interrupted, check that container's launcher: hooks do not run in dry-run.")
        if r["config_changed"]:
            lines.append('config: [mode] mode = "dry-run"')
        if r["problem"]:
            lines.append("WARNING: " + r["problem"])
        return "\n".join(lines)
    if r.get("already"):
        return "hotswap is already live (`hotswap go-live --revoke` returns to dry-run)"
    if "ready" in r:
        lines = [f"  {'ok  ' if c['ok'] else 'FAIL'} {c['name']}: {c['detail']}" for c in r["checks"]]
        lines.append("ready: `hotswap go-live` would switch to live" if r["ready"] else "not ready; nothing was changed")
        return "\n".join(lines)
    lines = ["hotswap is now LIVE.", "What changes:"] + [f"  - {x}" for x in r["changes"]]
    lines.append(f"Changing any of these returns hotswap to dry-run until go-live is run again: {', '.join(BOUND)}")
    lines += ["Not checked by this command:"] + [f"  - {x}" for x in r["not_checked"]]
    lines.append("To go back at once: hotswap go-live --revoke")
    return "\n".join(lines)


def steam_cmd(cl, a) -> int:
    from . import steam
    from .errors import HotswapError

    def api(cmd, args):
        r = cl.request(cmd, args, a.who)
        if not r["ok"]:
            e = r["error"]
            raise HotswapError(e["message"], code=e["code"], data=e.get("data"))
        return r["result"]

    def say(msg):
        print(f"hotswap steam: {msg}", file=sys.stderr, flush=True)

    root = a.steam_root or steam.default_steam_root()
    try:
        mount = ((api("status", {}) or {}).get("area") or {}).get("mount") or "/mnt/hotswap"
        games = os.path.join(mount, "Games")
        if a.steam_op == "list":
            rows = steam.list_apps(root, games)
            if a.json:
                print(json.dumps(rows, indent=2))
            for r in rows:
                print(f"{r['appid']:>9}  {r['where']:<8}  {r['name']}  ({r['common']})")
            return 0
        if a.steam_op == "add":
            try:
                max_gb = load_config(default_config_path(), live_allowed=True).eviction.max_container_gb
            except ConfigError:
                max_gb = default_config().eviction.max_container_gb
            res = steam.add(api, a.appid, games_dir=games, steam_root=root, delete_original=a.delete_original,
                            max_bytes=int(max_gb * (1 << 30)), say=say)
        else:
            res = steam.remove(api, a.appid, games_dir=games, steam_root=root, delete_area_copy=a.delete_area_copy, say=say)
    except HotswapError as e:
        print(f"hotswap steam: {e.message}  [{e.code}]", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nhotswap steam: stopped. Run the same command again: it goes on from where it was.", file=sys.stderr)
        return 130
    print(json.dumps(res, indent=2, default=str))
    if a.steam_op == "add" and not res.get("verified"):
        return 4
    return 0


def main(argv: list[str] | None = None) -> int:
    """Entry point of the `hotswap` command."""
    ap = _parser()
    a = ap.parse_args(argv)
    if a.cmd == "scan-stats":
        return scan_stats(a)
    if a.cmd == "setup-area":
        try:
            cfg = load_config(a.config or default_config_path(), live_allowed=True)
        except ConfigError as e:
            print(f"hotswap setup-area: config error: {e}", file=sys.stderr)
            return 1
        return setup_area(cfg)
    path = socket_path(a)
    try:
        cl = Client(path, timeout=7200)
    except (FileNotFoundError, ConnectionRefusedError):
        print(f"hotswap: the daemon is not running (no socket at {path}). Start it with `hotswapd`.", file=sys.stderr)
        if a.cmd == "go-live" and a.revoke:
            print('hotswap: to make sure it starts in dry-run, set mode = "dry-run" under [mode] in the config.', file=sys.stderr)
        return 3
    with cl:
        if a.cmd == "steam":
            return steam_cmd(cl, a)
        if a.cmd == "run":
            from .launch import desktop_notifier, run_wrapper
            argv = [x for x in a.command]
            if argv and argv[0] == "--":
                argv = argv[1:]
            wait = a.wait_minutes
            if wait is None:
                try:
                    wait = load_config(default_config_path(), live_allowed=True).restore.restore_wait_minutes
                except ConfigError:
                    wait = default_config().restore.restore_wait_minutes
            return run_wrapper(cl, a.container, argv, wait_minutes=wait, notify=desktop_notifier())
        if a.cmd == "watch":
            cl.call("subscribe")
            try:
                while True:
                    ev = cl.next_event()
                    if ev is None:
                        return 0
                    print(json.dumps(ev, default=str), flush=True)
            except KeyboardInterrupt:
                return 0
        try:
            resp = cl.request(a.cmd, _args_for(a), a.who)
        except KeyboardInterrupt:                              # B94
            print(f"\nhotswap: {STOPPED_JOB if a.cmd in JOB_COMMANDS else STOPPED}", file=sys.stderr)
            return 130
    bad_verify = a.cmd == "verify" and resp["ok"] and not ((resp["result"] or {}).get("result") or {}).get("ok")
    if a.json:
        print(json.dumps(resp, indent=2, default=str))
        return (4 if bad_verify else 0) if resp["ok"] else 1
    if not resp["ok"]:
        e = resp["error"]
        print(f"hotswap: {e['message']}  [{e['code']}]", file=sys.stderr)
        return 1
    if a.cmd == "verify":
        print(_human_verify(resp["result"], verbose=a.verbose))
        return 4 if bad_verify else 0
    print(_human(a.cmd, resp["result"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
