"""`hotswap steam add|remove|list`: put a game that Steam (or Heroic's Steam support) installed under hotswap.

Steam and Heroic 3.0 (its `aurelia` Steam client) install into the Steam library, `<library>/steamapps/common/<installdir>`.
`add` moves that one folder into the area's `Games/` and leaves a symlink in its place, so Steam and Heroic keep the
path they know; the game's Proton prefix and saves (`steamapps/compatdata/<appid>`), the shader cache and the app
manifest stay where they are and are never offloaded. Then the folder is registered, synced and verified.

The move is a copy, a check of every file (type, size, mode, SHA-256, symlink target), two renames and a symlink. The
original is kept as `steamapps/common/.hotswap-old-<installdir>` unless `--delete-original` is given; it is only deleted
after the check passed. `remove` is the reverse: restore if needed, unregister, copy back, check, swap the symlink for
the folder; the area copy is kept as `Games/.hotswap-old-<installdir>` unless `--delete-area-copy`.

Each step can be run again after a crash: `add` and `remove` look at what is there and go on from it.

This module never edits Steam's or Heroic's files (libraryfolders.vdf, appmanifest, localconfig.vdf, Heroic's JSON).
`api(cmd, args) -> result` talks to the daemon (raises HotswapError); tests pass the service directly.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import subprocess

from .errors import HotswapError

OLD = ".hotswap-old-"
INCOMING = ".hotswap-incoming-"
INSTALLED = 4                      # StateFlags: fully installed, nothing pending


# ---- Steam files (read only) --------------------------------------------------------------------------------------
def parse_vdf(text: str) -> dict:
    """Valve's KeyValues text format: "key" "value" and "key" { ... }. Enough for appmanifest and libraryfolders."""
    tokens = re.findall(r'"((?:[^"\\]|\\.)*)"|([{}])', re.sub(r"//[^\n]*", "", text))
    root: dict = {}
    stack = [root]
    key = None
    for s, brace in tokens:
        if brace == "{":
            if key is None:
                raise ValueError("vdf: '{' without a key")
            d: dict = {}
            stack[-1][key] = d
            stack.append(d)
            key = None
        elif brace == "}":
            if len(stack) == 1:
                raise ValueError("vdf: unbalanced '}'")
            stack.pop()
        elif key is None:
            key = s.replace('\\"', '"').replace("\\\\", "\\")
        else:
            stack[-1][key] = s.replace('\\"', '"').replace("\\\\", "\\")
            key = None
    if len(stack) != 1:
        raise ValueError("vdf: unbalanced '{'")
    return root


def default_steam_root() -> str:
    home = os.path.expanduser("~")
    for p in (os.path.join(home, ".steam", "steam"), os.path.join(home, ".local", "share", "Steam")):
        if os.path.isdir(os.path.join(p, "steamapps")):
            return os.path.realpath(p)
    return os.path.join(home, ".local", "share", "Steam")


def libraries(steam_root: str) -> list[str]:
    """Every library folder Steam knows (libraryfolders.vdf), the root first."""
    out = [os.path.realpath(steam_root)]
    vdf = os.path.join(steam_root, "steamapps", "libraryfolders.vdf")
    try:
        with open(vdf, encoding="utf-8", errors="replace") as fh:
            data = parse_vdf(fh.read())
    except FileNotFoundError:
        return out
    for v in (data.get("libraryfolders") or {}).values():
        if isinstance(v, dict) and v.get("path"):
            p = os.path.realpath(v["path"])
            if p not in out:
                out.append(p)
    return out


def find_app(appid: str, steam_root: str) -> dict:
    if not re.fullmatch(r"\d{1,10}", str(appid)):
        raise HotswapError(f"not a Steam app id: {appid!r} (a number, e.g. 967050)", code="bad_args")
    for lib in libraries(steam_root):
        acf = os.path.join(lib, "steamapps", f"appmanifest_{appid}.acf")
        if not os.path.isfile(acf):
            continue
        with open(acf, encoding="utf-8", errors="replace") as fh:
            st = parse_vdf(fh.read()).get("AppState") or {}
        inst = st.get("installdir") or ""
        if not inst or "/" in inst or inst in (".", "..") or inst.startswith("."):
            raise HotswapError(f"{acf}: odd installdir {inst!r}", code="bad_manifest")
        return {"appid": str(appid), "name": st.get("name") or inst, "installdir": inst, "library": lib, "acf": acf,
                "state_flags": int(st.get("StateFlags") or 0),
                "common": os.path.join(lib, "steamapps", "common", inst),
                "old": os.path.join(lib, "steamapps", "common", OLD + inst),
                "incoming": os.path.join(lib, "steamapps", "common", INCOMING + inst),
                "downloading": os.path.join(lib, "steamapps", "downloading", str(appid)),
                "compatdata": os.path.join(lib, "steamapps", "compatdata", str(appid))}
    raise HotswapError(f"Steam app {appid} is not installed in any library ({', '.join(libraries(steam_root))})",
                       code="not_found")


def list_apps(steam_root: str, games_dir: str) -> list[dict]:
    rows = []
    for lib in libraries(steam_root):
        sa = os.path.join(lib, "steamapps")
        try:
            names = sorted(os.listdir(sa))
        except OSError:
            continue
        for n in names:
            m = re.fullmatch(r"appmanifest_(\d+)\.acf", n)
            if not m:
                continue
            try:
                a = find_app(m.group(1), steam_root)
            except HotswapError:
                continue
            a["where"] = where(a, games_dir)
            rows.append(a)
    return rows


def where(app: dict, games_dir: str) -> str:
    p = app["common"]
    if os.path.islink(p):
        t = os.path.realpath(p)
        return "hotswap" if t == os.path.realpath(os.path.join(games_dir, app["installdir"])) else f"symlink to {t}"
    if os.path.isdir(p):
        return "steam"
    return "missing"


# ---- safety checks ------------------------------------------------------------------------------------------------
def users_of(root: str) -> list[str]:
    """Processes whose cwd, exe, root or an open file is inside `root` (this user's processes; others are unreadable)."""
    root = os.path.realpath(root)
    found = []
    for pid in os.listdir("/proc"):
        if not pid.isdigit() or int(pid) == os.getpid():
            continue
        links = [f"/proc/{pid}/cwd", f"/proc/{pid}/exe", f"/proc/{pid}/root"]
        try:
            links += [f"/proc/{pid}/fd/{fd}" for fd in os.listdir(f"/proc/{pid}/fd")]
        except OSError:
            pass
        for ln in links:
            try:
                t = os.readlink(ln)
            except OSError:
                continue
            if t == root or t.startswith(root + "/"):
                try:
                    with open(f"/proc/{pid}/comm") as fh:
                        name = fh.read().strip()
                except OSError:
                    name = "?"
                found.append(f"{name} (pid {pid})")
                break
    return found


def _check_free(api, size: int) -> None:
    area = (api("status", {}) or {}).get("area") or {}
    free, low = int(area.get("effective_free_bytes", area.get("free_bytes", 0))), int(area.get("low_bytes", 0))
    if free - size < low:
        gib = 1 << 30
        raise HotswapError(
            f"not enough room in the area: the game needs {size / gib:.2f} GiB, {free / gib:.2f} GiB is free and hotswap "
            f"keeps {low / gib:.2f} GiB free. Offload a game you are not playing first (hotswap offload <name>).",
            code="area_full")


def tree_size(root: str) -> int:
    total = 0
    for dp, dns, fns in os.walk(root):
        for n in fns:
            try:
                total += os.lstat(os.path.join(dp, n)).st_size
            except OSError:
                pass
    return total


# ---- copy and compare ---------------------------------------------------------------------------------------------
def _sha(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def tree_listing(root: str, skip: tuple = ()) -> dict:
    """rel -> (kind, size, mode, sha256 | link target). Hard-linked files are compared as plain files."""
    out = {}
    for dp, dns, fns in os.walk(root):
        dns.sort()
        for n in sorted(dns + fns):
            p = os.path.join(dp, n)
            rel = os.path.relpath(p, root)
            if rel in skip:
                continue
            st = os.lstat(p)
            mode = stat.S_IMODE(st.st_mode)
            if stat.S_ISLNK(st.st_mode):
                out[rel] = ("link", 0, 0, os.readlink(p))
            elif stat.S_ISDIR(st.st_mode):
                out[rel] = ("dir", 0, mode, "")
            elif stat.S_ISREG(st.st_mode):
                out[rel] = ("file", st.st_size, mode, _sha(p))
            else:
                raise HotswapError(f"{p} is not a file, folder or symlink: refusing to move it", code="odd_file")
    return out


def copy_checked(src: str, dst: str, skip: tuple = ()) -> int:
    """cp -a src -> dst (dst must not exist), fsync, then compare every entry. Returns the file count. On a mismatch
    dst is left in place for inspection and an error is raised; src is never touched."""
    if os.path.lexists(dst):
        raise HotswapError(f"{dst} already exists: a copy from an earlier attempt? Look at it and remove it first",
                           code="exists")
    r = subprocess.run(["cp", "-a", "--no-target-directory", src, dst], capture_output=True, text=True)
    if r.returncode != 0:
        raise HotswapError(f"copying {src} to {dst} failed: {r.stderr.strip()[:400]}", code="copy_failed")
    subprocess.run(["sync", "-f", dst], capture_output=True)
    for rel in skip:
        p = os.path.join(dst, rel)
        if os.path.lexists(p) and not os.path.isdir(p):
            os.unlink(p)
    a, b = tree_listing(src, skip), tree_listing(dst)
    if a != b:
        diff = sorted(set(a.items()) ^ set(b.items()))[:5]
        raise HotswapError(f"the copy in {dst} differs from {src} (first differences: {diff}); nothing was moved",
                           code="copy_mismatch")
    return sum(1 for v in a.values() if v[0] == "file")


def _remove_tree(path: str, must_end_with: str) -> None:
    base = os.path.basename(path)
    if not base.startswith(must_end_with) or os.path.islink(path) or not os.path.isdir(path):
        raise HotswapError(f"refusing to delete {path}", code="refused")
    r = subprocess.run(["findmnt", "-rn", "-o", "TARGET", "-T", path], capture_output=True, text=True)
    if r.stdout.strip() == os.path.realpath(path):
        raise HotswapError(f"{path} is a mount point: refusing to delete it", code="refused")
    for dp, dns, fns in os.walk(path):          # a container lock (chmod 000) or a read-only game file
        for n in dns:
            q = os.path.join(dp, n)
            if not os.path.islink(q):
                os.chmod(q, 0o755)
    shutil.rmtree(path)


# ---- add ----------------------------------------------------------------------------------------------------------
def _registered(api, path: str):
    for c in (api("list", {}) or {}).get("containers") or []:
        if os.path.realpath(c.get("path", "")) == os.path.realpath(path):
            return c
    return None


def add(api, appid: str, *, games_dir: str, steam_root: str | None = None, delete_original: bool = False,
        max_bytes: int | None = None, say=print) -> dict:
    app = find_app(appid, steam_root or default_steam_root())
    target = os.path.join(games_dir, app["installdir"])
    staging = os.path.join(games_dir, INCOMING + app["installdir"])
    src, old = app["common"], app["old"]
    if not os.path.isdir(games_dir) or os.path.islink(games_dir):
        raise HotswapError(f"{games_dir} is not a folder", code="no_games_dir")
    if os.path.islink(target):
        raise HotswapError(f"{target} is a symlink: refusing", code="refused")
    if os.path.isdir(app["downloading"]) and os.listdir(app["downloading"]):
        raise HotswapError(f"{app['name']} is still downloading or updating ({app['downloading']}): wait until it is done",
                           code="busy")
    if app["state_flags"] != INSTALLED:
        raise HotswapError(f"{app['name']} is not fully installed (StateFlags {app['state_flags']}, want 4): finish "
                           "the install or update first", code="busy")
    moved = 0
    if os.path.islink(src):
        if os.path.realpath(src) != os.path.realpath(target):
            raise HotswapError(f"{src} is already a symlink to {os.path.realpath(src)}: leaving it alone", code="refused")
        say(f"{app['name']} is already in the area ({target})")
    elif not os.path.lexists(src) and os.path.isdir(target) and os.path.isdir(old):
        os.symlink(target, src)                     # a crash between the rename and the symlink
        say(f"finished an interrupted move: {src} -> {target}")
    elif os.path.isdir(src):
        if os.path.lexists(target):
            raise HotswapError(f"{target} already exists: refusing to mix two copies", code="exists")
        if os.path.lexists(old):
            raise HotswapError(f"{old} exists from an earlier move: look at it and remove it first", code="exists")
        busy = users_of(src)
        if busy:
            raise HotswapError(f"{app['name']} is in use by {', '.join(busy[:5])}: quit the game first", code="in_use")
        size = tree_size(src)
        if max_bytes and size > max_bytes:
            raise HotswapError(f"{app['name']} is {size / (1 << 30):.2f} GiB, more than hotswap takes in one container "
                               f"({max_bytes / (1 << 30):.0f} GiB, eviction.max_container_gb): left where it is",
                               code="too_large")
        _check_free(api, size)
        if os.path.lexists(staging):
            say(f"removing the unfinished copy {staging} of an earlier attempt")
            _remove_tree(staging, INCOMING)
        say(f"copying {app['name']} ({size / (1 << 30):.2f} GiB) to {target} and checking every file ...")
        moved = copy_checked(src, staging)
        if users_of(src):
            raise HotswapError(f"{app['name']} was started during the copy: quit it and run the command again "
                               f"(the copy {staging} is removed next time)", code="in_use")
        os.rename(staging, target)
        os.rename(src, old)
        os.symlink(target, src)
        say(f"moved: {src} -> {target} ({moved} files checked)")
    else:
        raise HotswapError(f"{src} is missing", code="not_found")
    c = _registered(api, target)
    if c is None:
        pf = api("preflight", {"path": target, "kind": "container", "mode": "dir"})
        if not pf.get("ok"):
            raise HotswapError(f"hotswap preflight refuses {target}: {'; '.join(pf.get('errors') or [])}. The game "
                               f"runs as before (through the symlink); `hotswap steam remove {appid}` moves it back",
                               code="preflight", data=pf)
        c = api("register", {"path": target, "mode": "dir"})["container"]
        say(f"registered {c['name']}")
    sync = api("sync", {"container": c["id"]})
    ver = api("verify", {"container": c["id"], "wait": 3600})
    ok = bool((ver.get("result") or {}).get("ok"))
    if delete_original and os.path.isdir(old):
        if not ok:
            say(f"not deleting {old}: verify did not pass")
        else:
            _remove_tree(old, OLD)
            say(f"deleted the original copy {old}")
    elif os.path.isdir(old):
        say(f"the original copy is still at {old}; once the game starts fine, delete it with "
            f"`hotswap steam add {appid} --delete-original`")
    return {"appid": app["appid"], "name": app["name"], "container": c["name"], "path": target, "link": src,
            "files_checked": moved, "sync": sync, "verified": ok, "original_kept": os.path.isdir(old),
            "saves": app["compatdata"]}


# ---- remove -------------------------------------------------------------------------------------------------------
def remove(api, appid: str, *, games_dir: str, steam_root: str | None = None, delete_area_copy: bool = False,
           say=print) -> dict:
    app = find_app(appid, steam_root or default_steam_root())
    target = os.path.join(games_dir, app["installdir"])
    src, incoming = app["common"], app["incoming"]
    area_old = os.path.join(games_dir, OLD + app["installdir"])
    if os.path.isdir(src) and not os.path.islink(src):
        say(f"{app['name']} is already a plain folder in Steam's library ({src})")
        return {"appid": app["appid"], "name": app["name"], "path": src, "already": True}
    if not os.path.islink(src) or os.path.realpath(src) != os.path.realpath(target):
        raise HotswapError(f"{src} is not a hotswap symlink to {target}: leaving it alone", code="refused")
    c = _registered(api, target)
    if c is not None:
        if c.get("state") != "LOCAL" or c.get("locked"):
            say(f"{c['name']} is {c.get('state')}: restoring it first ...")
            api("restore", {"container": c["id"], "wait": 7200})
            c = _registered(api, target)
            if c is None or c.get("state") != "LOCAL" or c.get("locked"):
                raise HotswapError(f"{app['name']} is not fully local after the restore: nothing moved", code="not_local")
        busy = users_of(target)
        if busy:
            raise HotswapError(f"{app['name']} is in use by {', '.join(busy[:5])}: quit the game first", code="in_use")
        api("unregister", {"container": c["id"]})
        say(f"unregistered {c['name']} (its Drive copy stays)")
    if os.path.lexists(incoming):
        _remove_tree(incoming, INCOMING)
    size = tree_size(target)
    free = shutil.disk_usage(os.path.dirname(src)).free
    if size > free - (1 << 30):
        raise HotswapError(f"not enough room in {os.path.dirname(src)} for {size / (1 << 30):.2f} GiB", code="no_space")
    say(f"copying {app['name']} back to {src} and checking every file ...")
    n = copy_checked(target, incoming, skip=(".hotswap-id", ".hotswap-keep"))
    os.unlink(src)
    os.rename(incoming, src)
    os.rename(target, area_old)
    if delete_area_copy:
        _remove_tree(area_old, OLD)
        say(f"deleted the area copy {area_old}")
    else:
        say(f"the area copy is kept at {area_old}; delete it by hand once the game starts fine")
    return {"appid": app["appid"], "name": app["name"], "path": src, "files_checked": n,
            "area_copy_kept": os.path.isdir(area_old)}
