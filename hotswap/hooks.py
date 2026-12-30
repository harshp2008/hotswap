"""Phase 5b: onboarding / offboarding hooks and desktop entries (DESIGN.md "Desktop entries and onboarding/offboarding
hooks", the December 7 final design).

* The scripts live OUTSIDE the container: `<hooks_dir>/<container-id>/{onboard.sh,offboard.sh,form.json}` on the laptop
  (this copy runs), `.meta/<container-id>/` under the area folder on Drive (a backup that `hotswap rebuild` restores).
  A container never holds a script.
* The daemon only EXECUTES the files. Environment: HOTSWAP_EVENT (onboard|offboard), HOTSWAP_REASON (register|restore|
  offload|unregister|reconcile), HOTSWAP_CONTAINER_ID/NAME/PATH, HOTSWAP_DRY_RUN, plus HOTSWAP_SOCKET so the
  `hotswap hook ...` commands inside the script reach this daemon. Exit 0 = ok, anything else = a notice, never a block.
  A time limit, a minimal environment, run as the user, output logged (table `hook_runs`).
* Approval is by SHA-256: a script the form wrote is approved on save (and a script that equals what `form.json`
  generates counts as approved); a hand-edited script runs only after `hotswap hook approve`.
* `hotswap hook desktop-entry|bin-link ensure|remove` are idempotent and record every file they create in the database
  (`hook_artifacts`), so removal never needs a file inside the (possibly locked) container.
* The reconciler (after crash recovery, at start and on every tick): launcher exists iff the container is local and
  hooks are enabled. `on_offload`: remove (default) | park | restore_on_launch.
* Automatic runs happen only in `live` mode. dry-run and observe only log what would run (D28); `hotswap hook run` can
  preview a script with HOTSWAP_DRY_RUN=1.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import time

from .errors import Offline, Refused, RemoteError
from .safepath import UnsafePath, split_rel
from .util import atomic_write, md5_file

EVENTS = ("onboard", "offboard")
# why a hook runs (its `reason`): register, restore, offload, unregister, reconcile
SCRIPTS = {"onboard": "onboard.sh", "offboard": "offboard.sh"}
FORM = "form.json"
ON_OFFLOAD = ("remove", "park", "restore_on_launch")
KEY = "X-Hotswap-Container"
MAX_OUTPUT = 8192
MAX_ENTRIES = 20


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-") or "entry"


def _rel_ok(rel: str, what: str) -> str:
    if not isinstance(rel, str) or not rel.strip():
        raise Refused(f"{what} is required", code="bad_request")
    try:
        split_rel(rel)
    except UnsafePath:
        raise Refused(f"{what} must be a path inside the container (no '..', not absolute): {rel!r}", code="bad_request")
    return rel


def _text_ok(s: str, what: str, limit: int = 100) -> str:
    if not isinstance(s, str) or not s.strip() or len(s) > limit or any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in s):
        raise Refused(f"{what} must be 1 to {limit} printable characters", code="bad_request")
    return s


# ---- the form -> script generator ----------------------------------------------------------------------------------------
def validate_form(form) -> dict:
    if not isinstance(form, dict):
        raise Refused("the form must be a JSON object", code="bad_request")
    unknown = set(form) - {"version", "desktop_entries", "bin_links"}
    if unknown:
        raise Refused(f"unknown form keys: {sorted(unknown)}", code="bad_request")
    out = {"version": 1, "desktop_entries": [], "bin_links": []}
    for e in form.get("desktop_entries", []) or []:
        if not isinstance(e, dict) or set(e) - {"name", "exec", "icon", "categories", "on_offload"}:
            raise Refused("a desktop entry has name, exec, icon, categories, on_offload", code="bad_request")
        on = e.get("on_offload", "remove")
        if on not in ON_OFFLOAD:
            raise Refused(f"on_offload must be one of {ON_OFFLOAD}", code="bad_request")
        d = {"name": _text_ok(e.get("name", ""), "entry name"), "exec": _rel_ok(e.get("exec", ""), "exec"), "on_offload": on}
        if e.get("icon"):
            d["icon"] = _rel_ok(e["icon"], "icon")
        if e.get("categories"):
            d["categories"] = _text_ok(e["categories"], "categories")
        out["desktop_entries"].append(d)
    for b in form.get("bin_links", []) or []:
        if not isinstance(b, dict) or set(b) - {"name", "target"}:
            raise Refused("a bin link has name and target", code="bad_request")
        name = _text_ok(b.get("name", ""), "link name")
        if "/" in name or name.startswith("."):
            raise Refused("a link name is a plain file name", code="bad_request")
        out["bin_links"].append({"name": name, "target": _rel_ok(b.get("target", ""), "target")})
    if len(out["desktop_entries"]) + len(out["bin_links"]) > MAX_ENTRIES:
        raise Refused(f"at most {MAX_ENTRIES} entries per container", code="bad_request")
    return out


def check_new_form(form: dict) -> None:
    """B43: refused when a form is SAVED. Not part of validate_form: a form.json saved before must stay readable."""
    for e in form["desktop_entries"] + form["bin_links"]:
        if e["name"].startswith("-"):
            raise Refused(f"the name {e['name']!r} starts with '-': the generated command would read it as an option",
                          code="bad_request")
    seen: dict[str, str] = {}
    for e in form["desktop_entries"]:
        s = _slug(e["name"])
        if s in seen:
            raise Refused(f"the entries {seen[s]!r} and {e['name']!r} would share one launcher file (…-{s}.desktop): "
                          "make the names differ in more than capitals, spaces, punctuation and non-ASCII letters",
                          code="bad_request")
        seen[s] = e["name"]
    names = [b["name"] for b in form["bin_links"]]
    for n in names:
        if names.count(n) > 1:
            raise Refused(f"there are two links named {n!r}", code="bad_request")


def generate_scripts(form: dict) -> dict:
    """form -> {'onboard': text, 'offboard': text}. Plain bash, no markers inside."""
    head = "#!/usr/bin/env bash\nset -euo pipefail\n"
    on, off = [], []
    for e in form.get("desktop_entries", []):
        a = ["hotswap hook desktop-entry ensure", "--name", shlex.quote(e["name"]), "--exec", shlex.quote(e["exec"])]
        if e.get("icon"):
            a += ["--icon", shlex.quote(e["icon"])]
        if e.get("categories"):
            a += ["--categories", shlex.quote(e["categories"])]
        a += ["--on-offload", e.get("on_offload", "remove")]
        on.append(" ".join(a))
        off.append(f"hotswap hook desktop-entry remove --name {shlex.quote(e['name'])}")
    for b in form.get("bin_links", []):
        on.append(f"hotswap hook bin-link ensure --name {shlex.quote(b['name'])} --target {shlex.quote(b['target'])}")
        off.append(f"hotswap hook bin-link remove --name {shlex.quote(b['name'])}")
    return {"onboard": head + "".join(x + "\n" for x in on), "offboard": head + "".join(x + "\n" for x in reversed(off))}


# ---- desktop entry text --------------------------------------------------------------------------------------------------
def _exec_quote(path: str) -> str:
    """Desktop Entry spec: a quoted argument with " ` $ \\ escaped, and % doubled."""
    s = path.replace("\\", "\\\\").replace('"', '\\"').replace("`", "\\`").replace("$", "\\$").replace("%", "%%")
    return f'"{s}"'


def _esc(s: str) -> str:
    """Desktop Entry spec, values of type string: backslash, newline, tab and carriage return are escaped, so a value
    can never end its line and start another key (B37). Applied to Exec AFTER the quoting rule, as the spec says."""
    return s.replace("\\", "\\\\").replace("\n", "\\n").replace("\t", "\\t").replace("\r", "\\r")


def render_desktop(cid: str, name: str, spec: dict, container_path: str, *, lazy: bool = False, hotswap_bin: str = "hotswap") -> str:
    exe = os.path.join(container_path, spec["exec"])
    cmd = _exec_quote(exe)
    if lazy:
        cmd = f"{_exec_quote(hotswap_bin)} run {_exec_quote(cid)} -- {cmd}"
    lines = ["[Desktop Entry]", "Type=Application", "Version=1.0", f"Name={_esc(name)}", f"Exec={_esc(cmd)}",
             f"Path={_esc(container_path)}", "Terminal=false"]
    if spec.get("icon"):
        lines.append("Icon=" + _esc(os.path.join(container_path, spec["icon"])))
    lines.append("Categories=" + (spec.get("categories") or "Game;"))
    lines += [f"{KEY}={cid}", f"X-Hotswap-Name={name}"]
    return "\n".join(lines) + "\n"


def parse_desktop(text: str) -> dict:
    """The [Desktop Entry] group as a dict (first value wins)."""
    out, ingroup = {}, False
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("["):
            ingroup = line == "[Desktop Entry]"
            continue
        if ingroup and "=" in line and not line.startswith("#"):
            k, _, v = line.partition("=")
            out.setdefault(k.strip(), v.strip())
    return out


# ---- adopted launchers: the installer's file, edited only by adding and removing our keys (B40) ----------------------------
def _add_keys(data: bytes, keys: list[str]) -> bytes:
    """`keys` inserted after the [Desktop Entry] header, with its line ending; every other byte stays."""
    out = []
    for ln in data.splitlines(keepends=True):
        out.append(ln)
        if ln.strip() == b"[Desktop Entry]":
            eol = b"\r\n" if ln.endswith(b"\r\n") else b"\n"
            if not ln.endswith((b"\n", b"\r")):
                out[-1] = ln + eol
            out += [k.encode("utf-8") + eol for k in keys]
    return b"".join(out)


def _strip_keys(data: bytes) -> bytes:
    return b"".join(ln for ln in data.splitlines(keepends=True) if not ln.lstrip().startswith(b"X-Hotswap-"))


def _rewrite(path: str, data: bytes, mode: int) -> None:
    atomic_write(path, data, mode=mode)
    os.chmod(path, mode)                                  # the umask does not get to change an installer's permissions


AFTER_EXIT_S = 1.0          # how long output is still read after the script itself exited (B34)


def _exited(p: subprocess.Popen) -> bool:
    """Has the script exited? Checked WITHOUT reaping it: while it is an unreaped zombie its pid, which is also its
    process group id, cannot be given to another process, so the group kill below can never hit a stranger."""
    try:
        return os.waitid(os.P_PID, p.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
    except ChildProcessError:
        return True


def _collect(p: subprocess.Popen, limit: float) -> tuple[bytes, bool]:
    """Read a hook's output under a hard time limit, keeping only the last MAX_OUTPUT bytes (B34).

    Returns (tail of the output, timed_out). It never waits beyond `limit` (+ a moment to reap): not for a child that
    left the process group (setsid, a daemon) and keeps the pipe open, and not for output that never ends. When the
    script exits, its process group is killed after a short grace, so nothing it started in the background stays.
    A child in its own session cannot be reached by the group kill; it is left running, but no longer waited for."""
    import selectors
    fd = p.stdout.fileno()
    keep = bytearray()
    end = time.monotonic() + limit
    exited_at = None
    timed_out = False
    reading = True
    sel = selectors.DefaultSelector()
    sel.register(fd, selectors.EVENT_READ)
    try:
        while True:
            now = time.monotonic()
            if _exited(p):
                exited_at = exited_at if exited_at is not None else now
                if not reading or now - exited_at >= AFTER_EXIT_S:
                    break                                   # only children may still hold the pipe: stop reading
            if now >= end:
                timed_out = not _exited(p)
                break
            wait = min(end - now, 0.2)
            if not reading:
                time.sleep(min(wait, 0.05))
                continue
            if not sel.select(timeout=wait):
                continue
            chunk = os.read(fd, 65536)
            if not chunk:                                   # EOF: everything that held the pipe has closed it
                reading = False
                sel.unregister(fd)
                continue
            keep += chunk
            if len(keep) > 2 * MAX_OUTPUT:
                del keep[:-MAX_OUTPUT]
    finally:
        sel.close()
        try:
            os.killpg(p.pid, signal.SIGKILL)                # the time limit, or leftovers of a finished script
        except OSError:
            pass
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        p.stdout.close()
    return bytes(keep[-MAX_OUTPUT:]), timed_out


def _first_word(cmdline: str) -> str:
    try:
        parts = shlex.split(cmdline)
    except ValueError:
        parts = cmdline.split()
    return parts[0] if parts else ""


class HookManager:
    def __init__(self, ctx):
        self.ctx = ctx
        self._dry_logged: set[str] = set()
        self._last_watch = 0.0

    # ---- places ----------------------------------------------------------------------------------------------
    @property
    def paths(self):
        return self.ctx.paths

    def dir_for(self, cid: str) -> str:
        return os.path.join(self.paths.hooks_dir, cid)

    def script_path(self, cid: str, event: str) -> str:
        return os.path.join(self.dir_for(cid), SCRIPTS[event])

    def form_path(self, cid: str) -> str:
        return os.path.join(self.dir_for(cid), FORM)

    @property
    def cfg(self):
        return self.ctx.cfg.hooks

    @property
    def live(self) -> bool:
        return not self.ctx.dry_run

    def _row(self, cid: str):
        r = self.ctx.db.one("SELECT * FROM hooks WHERE container_id=?", (cid,))
        if r is None:
            self.ctx.db.exec("INSERT OR IGNORE INTO hooks(container_id) VALUES(?)", (cid,))
            r = self.ctx.db.one("SELECT * FROM hooks WHERE container_id=?", (cid,))
        return r

    def _set(self, cid: str, **cols) -> None:
        self._row(cid)
        self.ctx.db.update("hooks", "container_id", cid, **cols)

    def _read(self, path: str) -> bytes | None:
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(st.st_mode):
            raise Refused(f"{path} is not a regular file", code="bad_hook")
        with open(path, "rb") as fh:
            return fh.read()

    # ---- state of one container's hooks ---------------------------------------------------------------------------
    def read_form(self, cid: str) -> dict | None:
        raw = self._read(self.form_path(cid))
        if raw is None:
            return None
        try:
            return validate_form(json.loads(raw.decode("utf-8")))
        except (ValueError, UnicodeDecodeError):
            return None

    def mode(self, cid: str) -> str:
        """none | form | custom. Form mode = both scripts exist and equal what form.json generates."""
        on, off = self._read(self.script_path(cid, "onboard")), self._read(self.script_path(cid, "offboard"))
        if on is None and off is None:
            return "none"
        form = self.read_form(cid)
        if form is not None and on is not None and off is not None:
            gen = generate_scripts(form)
            if on.decode("utf-8", "replace") == gen["onboard"] and off.decode("utf-8", "replace") == gen["offboard"]:
                return "form"
        return "custom"

    def _approved(self, cid: str, event: str, data: bytes) -> bool:
        form = self.read_form(cid)
        if form is not None and data.decode("utf-8", "replace") == generate_scripts(form)[event]:
            return True                                             # exactly what the form writes: no hand-written code
        return sha256_bytes(data) == self._row(cid)[f"approved_{event}"]

    def summary(self, cid: str) -> dict:
        r = self._row(cid) if os.path.isdir(self.dir_for(cid)) else self.ctx.db.one("SELECT * FROM hooks WHERE container_id=?", (cid,))
        out = {"mode": self.mode(cid), "enabled": bool(r["enabled"]) if r else True, "applied": r["applied"] if r else None,
               "scripts": {}, "dir": self.dir_for(cid), "last_error": r["last_error"] if r else None,
               "artifacts": [dict(a) for a in self.ctx.db.q(
                   "SELECT kind,name,path,state,on_offload,source FROM hook_artifacts WHERE container_id=? ORDER BY id", (cid,))]}
        for ev in EVENTS:
            data = self._read(self.script_path(cid, ev))
            out["scripts"][ev] = None if data is None else {"sha256": sha256_bytes(data), "approved": self._approved(cid, ev, data)}
        return out

    # ---- writing scripts ------------------------------------------------------------------------------------------
    def _write_script(self, cid: str, event: str, text: str) -> None:
        d = self.dir_for(cid)
        os.makedirs(d, mode=0o700, exist_ok=True)
        atomic_write(self.script_path(cid, event), text.encode("utf-8"), mode=0o700)
        os.chmod(self.script_path(cid, event), 0o700)

    def form_save(self, cid: str, form, who: str = "user") -> dict:
        form = validate_form(form)
        check_new_form(form)
        scripts = generate_scripts(form)
        d = self.dir_for(cid)
        os.makedirs(d, mode=0o700, exist_ok=True)
        atomic_write(self.form_path(cid), (json.dumps(form, indent=1, sort_keys=True) + "\n").encode(), mode=0o600)
        approved = {}
        for ev in EVENTS:
            self._write_script(cid, ev, scripts[ev])
            approved[f"approved_{ev}"] = sha256_bytes(scripts[ev].encode())
        self._set(cid, meta_dirty=1, next_retry_at=None, fail_count=0, **approved)          # the form is the user's own: approved
        self.ctx.oplog.record(who, "hook", f"hook scripts written from the form for {self._name(cid)}", container_id=cid)
        self.upload_meta(cid)
        return self.summary(cid)

    def form_reset(self, cid: str, who: str = "user") -> dict:
        form = self.read_form(cid)
        if form is None:
            raise Refused("there is no valid form.json to regenerate the scripts from", code="no_form")
        return self.form_save(cid, form, who)

    def approve(self, cid: str, who: str = "user") -> dict:
        got = {}
        for ev in EVENTS:
            data = self._read(self.script_path(cid, ev))
            if data is not None:
                got[f"approved_{ev}"] = sha256_bytes(data)
        if not got:
            raise Refused("there is no script to approve", code="no_script")
        self._set(cid, meta_dirty=1, next_retry_at=None, fail_count=0, **got)
        self.ctx.clear_notice("hook_unapproved", cid)
        self.ctx.oplog.record(who, "hook", f"approved the current hook scripts of {self._name(cid)} "
                              f"({', '.join(k[9:] for k in got)})", container_id=cid, after=got)
        self.upload_meta(cid)
        return self.summary(cid)

    def set_enabled(self, cid: str, on: bool, who: str = "user") -> dict:
        self._set(cid, enabled=int(on), next_retry_at=None, fail_count=0)
        self.ctx.oplog.record(who, "hook", f"hooks {'enabled' if on else 'disabled'} for {self._name(cid)}", container_id=cid)
        return self.summary(cid)

    def _name(self, cid: str) -> str:
        r = self.ctx.db.one("SELECT name FROM containers WHERE id=?", (cid,))
        return r["name"] if r else cid

    # ---- running a script ------------------------------------------------------------------------------------------
    def _env(self, c, event: str, reason: str, dry: bool) -> dict:
        extra = self.cfg.extra_path
        exe = shutil.which("hotswap")
        path = [p for p in (extra, os.path.dirname(exe) if exe else "", "/usr/local/bin", "/usr/bin", "/bin") if p]
        env = {"PATH": os.pathsep.join(path), "LANG": "C.UTF-8", "HOME": os.environ.get("HOME", ""),
               "USER": os.environ.get("USER", ""), "LOGNAME": os.environ.get("LOGNAME", os.environ.get("USER", "")),
               "HOTSWAP_EVENT": event, "HOTSWAP_REASON": reason, "HOTSWAP_CONTAINER_ID": c["id"],
               "HOTSWAP_CONTAINER_NAME": c["name"], "HOTSWAP_CONTAINER_PATH": c["path"],
               "HOTSWAP_DRY_RUN": "1" if dry else "0", "HOTSWAP_SOCKET": self.paths.socket}
        for k in ("XDG_DATA_HOME", "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME",
                  "DBUS_SESSION_BUS_ADDRESS", "DISPLAY", "WAYLAND_DISPLAY", "PYTHONPATH"):
            if os.environ.get(k):
                env[k] = os.environ[k]
        return {k: v for k, v in env.items() if v != ""}

    def _log_run(self, cid: str, event: str, reason: str, *, rc=None, seconds=0.0, timed_out=False, skipped=None, output="") -> None:
        self.ctx.db.exec("INSERT INTO hook_runs(ts,container_id,event,reason,rc,seconds,timed_out,skipped,output) "
                         "VALUES(?,?,?,?,?,?,?,?,?)",
                         (self.ctx.clock.now(), cid, event, reason, rc, round(seconds, 3), int(timed_out), skipped, output[-MAX_OUTPUT:]))
        self.ctx.db.exec("DELETE FROM hook_runs WHERE id NOT IN (SELECT id FROM hook_runs ORDER BY id DESC LIMIT 2000)")
        try:
            os.makedirs(self.paths.state_dir, exist_ok=True)
            with open(os.path.join(self.paths.state_dir, "hooks.log"), "a") as fh:
                fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(self.ctx.clock.now()))} {cid} {event}/{reason} "
                         f"rc={rc} {seconds:.2f}s{' TIMEOUT' if timed_out else ''}{' skipped=' + skipped if skipped else ''}\n")
                if output:
                    fh.write("".join("    " + ln + "\n" for ln in output[-2000:].splitlines()))
        except OSError:
            pass

    def run(self, c, event: str, reason: str, *, dry: bool = False) -> dict:
        """Execute one script. Returns {'ran': bool, 'rc', 'skipped': why, ...}. Never raises for a script problem."""
        cid = c["id"]
        data = None
        try:
            data = self._read(self.script_path(cid, event))
        except Refused as e:
            self._log_run(cid, event, reason, skipped="not_a_file")
            return {"ran": False, "skipped": "not_a_file", "error": e.message}
        if data is None:
            self._log_run(cid, event, reason, skipped="no_script")
            return {"ran": False, "skipped": "no_script"}
        if not data.strip():
            self._log_run(cid, event, reason, skipped="empty")
            return {"ran": False, "skipped": "empty"}
        if not self._approved(cid, event, data):
            self._log_run(cid, event, reason, skipped="unapproved")
            self.ctx.notice("hook_unapproved", "info", f"{c['name']}: the {SCRIPTS[event]} script was changed by hand and is "
                            f"not run until you approve it (hotswap hook approve {c['name']})", container_id=cid,
                            data={"event": event, "sha256": sha256_bytes(data)})
            return {"ran": False, "skipped": "unapproved", "sha256": sha256_bytes(data)}
        # run a private copy of exactly the bytes that were hashed (no swap between the check and the exec)
        rundir = os.path.join(self.paths.state_dir, "hook-run")
        os.makedirs(rundir, mode=0o700, exist_ok=True)
        # B38: one copy per run, created exclusively (never a shared, truncated name: bash reads its script while it
        # runs, so a second run of the same hook would otherwise rewrite the bytes the first one is executing)
        import tempfile
        fd, tmp = tempfile.mkstemp(prefix=f"{cid}-{event}.", dir=rundir)
        os.fchmod(fd, 0o700)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        t0 = time.time()
        out = ""
        rc: int | None = None
        timed_out = False
        try:
            p = subprocess.Popen([tmp], cwd=self.dir_for(cid), env=self._env(c, event, reason, dry), stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
            raw, timed_out = _collect(p, self.cfg.timeout_s)
            rc = -9 if timed_out else p.returncode
            out = raw.decode("utf-8", "replace")
        except OSError as e:
            out = f"could not start the script: {e}"
            rc = 126
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        secs = time.time() - t0
        self._log_run(cid, event, reason, rc=rc, seconds=secs, timed_out=timed_out, output=out)
        self.ctx.oplog.record("auto", "hook", f"{SCRIPTS[event]} for {c['name']} ({reason}): "
                              f"{'timed out' if timed_out else 'exit ' + str(rc)} in {secs:.1f}s", container_id=cid,
                              after={"rc": rc, "event": event, "reason": reason, "dry_run": dry})
        return {"ran": True, "rc": rc, "timed_out": timed_out, "seconds": secs, "output": out[-2000:]}

    # ---- the events ------------------------------------------------------------------------------------------------
    def _has_anything(self, cid: str) -> bool:
        return os.path.isdir(self.dir_for(cid)) or bool(
            self.ctx.db.scalar("SELECT COUNT(*) FROM hook_artifacts WHERE container_id=? AND state<>'removed'", (cid,), 0))

    def _plan_only(self, c, event: str, reason: str) -> bool:
        """dry-run / observe (D28): log what would run, once per daemon run and container, and run nothing."""
        if self.live:
            return False
        key = f"{c['id']}:{event}"
        if key not in self._dry_logged:
            self._dry_logged.add(key)
            self.ctx.oplog.record("auto", "hook", f"{self.ctx.cfg.mode.mode}: would run {SCRIPTS[event]} for {c['name']} ({reason})",
                                  container_id=c["id"], after={"dry_run": True})
        return True

    def _fail(self, c, event: str, res: dict) -> None:
        cid = c["id"]
        r = self._row(cid)
        n = r["fail_count"] + 1
        delay = min(60 * 2 ** (n - 1), 6 * 3600)
        msg = "timed out" if res.get("timed_out") else f"exit {res.get('rc')}"
        self._set(cid, fail_count=n, next_retry_at=self.ctx.clock.now() + delay, last_error=f"{SCRIPTS[event]} {msg}")
        self.ctx.notice("hook_failed", "info", f"{c['name']}: {SCRIPTS[event]} {msg}; the container is not affected "
                        f"(see `hotswap hook log {c['name']}`)", container_id=cid, data={"output": res.get("output", "")[-500:]})

    def fire(self, cid: str, event: str, reason: str) -> dict:
        """Run `event` for container `cid` if it has hooks, and record the state reached. Safe to call anywhere (never
        raises, never blocks an offload or restore)."""
        ctx = self.ctx
        try:
            c = ctx.db.one("SELECT * FROM containers WHERE id=?", (cid,))
            if c is None or not self._has_anything(cid):
                return {"ran": False, "skipped": "no_hooks"}
            if not self.cfg.enabled or not self._row(cid)["enabled"]:
                if event == "offboard":                      # disabled hooks still must not leave a launcher behind
                    self.enforce_by_record(c, reason)
                return {"ran": False, "skipped": "disabled"}
            if self._plan_only(c, event, reason):
                return {"ran": False, "skipped": "plan_only"}
            if event == "onboard":
                self.unpark_adopted(c)
            res = self.run(c, event, reason)
            if res.get("ran") and res["rc"] != 0:
                self._fail(c, event, res)
            elif res.get("ran") or res.get("skipped") in ("no_script", "empty"):
                self._set(cid, applied=event, fail_count=0, next_retry_at=None, last_error=None, last_run_at=ctx.clock.now())
                ctx.clear_notice("hook_failed", cid)
            elif res.get("skipped") == "unapproved":
                self._set(cid, next_retry_at=ctx.clock.now() + 600)
            if event == "offboard":
                self.enforce_by_record(ctx.db.one("SELECT * FROM containers WHERE id=?", (cid,)), reason)
            return res
        except Exception as e:                               # a hook problem must never break the transaction around it
            ctx.notice("hook_failed", "info", f"hook error for {cid}: {e!r}", container_id=cid)
            return {"ran": False, "skipped": "error", "error": repr(e)}

    def migrate_adopted_policies(self) -> None:
        """D38: adoptions stored with `remove` (or anything else) become `park`."""
        ctx = self.ctx
        rows = ctx.db.q("SELECT * FROM hook_artifacts WHERE kind='desktop_entry' AND source='adopted' AND on_offload!='park'")
        said: dict[str, list] = {}
        for a in rows:
            ctx.db.update("hook_artifacts", "id", a["id"], on_offload="park")
            here = any(p and os.path.lexists(p) for p in (a["path"], a["parked_path"]))
            file = os.path.basename(a["path"])
            said.setdefault(a["container_id"], []).append(
                f"{file} is now parked at offload instead of removed" if here else
                f"{file} was already deleted by an earlier offload and cannot be recreated; reinstall to get it back")
        for cid, lines in said.items():
            ctx.notice("adopt_policy_migrated", "info", "adopted launchers can only be parked: " + "; ".join(lines),
                       container_id=cid)

    def unpark_adopted(self, c) -> None:
        """A launcher the user adopted (written by an installer, not by a script) has no script that recreates it, so
        on the way back to local it is moved back exactly as it was (B27)."""
        if not self.live or c["state"] != "LOCAL" or c["locked"]:
            return
        for a in self.ctx.db.q("SELECT * FROM hook_artifacts WHERE container_id=? AND kind='desktop_entry' AND source='adopted' "
                               "AND state IN ('parked','removed')", (c["id"],)):
            pp = a["parked_path"]
            if pp and os.path.lexists(pp) and not os.path.lexists(a["path"]):
                os.makedirs(os.path.dirname(a["path"]), exist_ok=True)
                shutil.move(pp, a["path"])
                self.ctx.db.update("hook_artifacts", "id", a["id"], state="present", parked_path=None)

    def onboard(self, cid: str, reason: str) -> dict:
        return self.fire(cid, "onboard", reason)

    def offboard(self, cid: str, reason: str) -> dict:
        return self.fire(cid, "offboard", reason)

    def on_unregister(self, c) -> dict:
        """Offboard, then remove everything the primitives made for this container (parked copies included). A launcher
        that was adopted is not ours: it is given back instead (D35)."""
        res = self.fire(c["id"], "offboard", "unregister")
        self.remove_all_artifacts(c["id"])
        self._set(c["id"], applied=None)
        return res

    # ---- the reconciler ------------------------------------------------------------------------------------------------
    def want_state(self, c) -> str | None:
        if c["state"] == "RESTORING":
            return None
        return "onboard" if (c["state"] == "LOCAL" and not c["locked"]) else "offboard"

    def _drifted(self, c, want: str, enabled: bool) -> bool:
        cid = c["id"]
        arts = self.ctx.db.q("SELECT * FROM hook_artifacts WHERE container_id=?", (cid,))
        if not enabled:
            return any(a["state"] == "present" for a in arts)
        if want == "onboard":
            if self._row(cid)["applied"] != "onboard":
                return True
            for a in arts:
                if a["state"] != "present" or not os.path.lexists(a["path"]):
                    return True
            return False
        if self._row(cid)["applied"] != "offboard":
            return True
        return any(a["state"] == "present" for a in arts)

    def reconcile(self, skip: set | None = None) -> dict:
        """local -> ensure onboard state; offloaded -> ensure offboard state. Called after crash recovery and on ticks."""
        ctx = self.ctx
        out = {"onboard": [], "offboard": [], "skipped": []}
        if not self.cfg.enabled:
            return out
        now = ctx.clock.now()
        n = 0
        for c in ctx.db.q("SELECT * FROM containers WHERE managed=1"):
            cid = c["id"]
            if skip and cid in skip or cid in ctx.busy:
                continue
            if not self._has_anything(cid):
                continue
            want = self.want_state(c)
            if want is None:
                continue
            row = self._row(cid)
            enabled = bool(row["enabled"])
            if not self._drifted(c, want, enabled):
                continue
            if row["next_retry_at"] and now < row["next_retry_at"]:
                continue
            if n >= self.cfg.reconcile_max_per_tick:
                break
            n += 1
            if not enabled:
                if self.live:
                    self.enforce_by_record(c, "reconcile")
                continue
            res = self.fire(cid, want, "reconcile")
            (out[want] if res.get("ran") else out["skipped"]).append(c["name"])
        return out

    # ---- artifacts: what the primitives create, and how they are taken away --------------------------------------------
    def _artifact(self, cid: str, kind: str, name: str):
        return self.ctx.db.one("SELECT * FROM hook_artifacts WHERE container_id=? AND kind=? AND name=?", (cid, kind, name))

    def _container(self, ref: str):
        return self.ctx.resolve(ref, managed=False)

    def _check_write_allowed(self, what: str) -> dict | None:
        if self.ctx.observe:
            raise Refused(f"observe mode is read-only: {what} writes outside the database", code="observe_mode")
        if not self.live:
            return {"dry_run": True, "message": f"{self.ctx.cfg.mode.mode}: {what} was only planned, nothing was written"}
        return None

    def desktop_entry_ensure(self, ref: str, name: str, exec_rel: str, *, icon: str | None = None, categories: str | None = None,
                             on_offload: str = "remove") -> dict:
        ctx = self.ctx
        c = self._container(ref)
        _text_ok(name, "name")
        _rel_ok(exec_rel, "exec")
        if icon:
            _rel_ok(icon, "icon")
        if on_offload not in ON_OFFLOAD:
            raise Refused(f"on_offload must be one of {ON_OFFLOAD}", code="bad_request")
        planned = self._check_write_allowed(f"desktop entry '{name}'")
        if planned:
            return planned
        if c["state"] != "LOCAL" or c["locked"]:
            raise Refused(f"{c['name']} is not local: a launcher only exists while the container is local", code="not_local")
        cid = c["id"]
        spec = {"exec": exec_rel, "icon": icon, "categories": categories}
        path = os.path.join(self.paths.applications_dir, f"hotswap-{cid[:8]}-{_slug(name)}.desktop")
        art = self._artifact(cid, "desktop_entry", name)
        if art is not None and art["source"] == "adopted" and art["path"] != path:
            if any(x and os.path.lexists(x) for x in (art["path"], art["parked_path"])):
                # B41: one launcher per name, and the adopted one is it (it follows the container by itself, B27);
                # its record must not move to a generated file
                return {"path": art["path"], "state": art["state"], "adopted_kept": True}
        existing = None
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                existing = fh.read()
        except FileNotFoundError:
            pass
        if existing is not None and parse_desktop(existing).get(KEY) != cid:
            ctx.notice("desktop_entry_conflict", "info", f"{c['name']}: {path} exists and is not ours; it was left alone",
                       container_id=cid)
            raise Refused(f"{path} exists and was not made by hotswap; not overwritten", code="exists")
        edited = existing is not None and parse_desktop(existing).get("X-Hotswap-Edited", "").lower() == "true"
        if not edited:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            hs = shutil.which("hotswap") or "hotswap"
            atomic_write(path, render_desktop(cid, name, spec, c["path"], hotswap_bin=hs).encode("utf-8"))
            if art is not None and art["parked_path"] and os.path.lexists(art["parked_path"]):
                os.unlink(art["parked_path"])                           # the parked copy is stale now (B26)
        ctx.db.exec("INSERT INTO hook_artifacts(container_id,kind,name,path,spec_json,on_offload,source,state,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(container_id,kind,name) DO UPDATE SET path=excluded.path, "
                    "spec_json=excluded.spec_json, on_offload=excluded.on_offload, source=excluded.source, "
                    "state='present', parked_path=NULL",
                    (cid, "desktop_entry", name, path, json.dumps(spec), on_offload, "script", "present", ctx.clock.now()))
        return {"path": path, "state": "present", "edited_kept": edited}

    def desktop_entry_remove(self, ref: str, name: str | None = None, *, reason: str = "offload", final: bool = False) -> dict:
        c = self._container(ref)
        planned = self._check_write_allowed("removing a desktop entry")
        if planned:
            return planned
        arts = self.ctx.db.q("SELECT * FROM hook_artifacts WHERE container_id=? AND kind='desktop_entry'"
                             + (" AND name=?" if name else ""), (c["id"], name) if name else (c["id"],))
        done = []
        for a in arts:
            done.append(self._leave(c, a, final=final or reason == "unregister"))
        return {"entries": done}

    def _leave(self, c, a, *, final: bool) -> dict:
        """The container is going away (or hooks are off): act on the entry by its on_offload policy."""
        ctx = self.ctx
        if final and a["source"] == "adopted":
            return self._unadopt(c, a)
        path = a["path"]
        text = None
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except FileNotFoundError:
            pass
        ours = text is not None and parse_desktop(text).get(KEY) == c["id"]
        policy = a["on_offload"]
        if a["source"] == "adopted":
            policy = "park"                                  # D38: whatever is stored, an installer's file is never deleted
        if final:
            for p in (path, a["parked_path"]):
                if p and (p != path or ours) and os.path.lexists(p):
                    os.unlink(p)
            ctx.db.exec("DELETE FROM hook_artifacts WHERE id=?", (a["id"],))
            return {"name": a["name"], "state": "deleted"}
        if text is not None and not ours:
            ctx.db.update("hook_artifacts", "id", a["id"], state="removed")          # someone replaced it: not ours to touch
            return {"name": a["name"], "state": "left_alone"}
        edited = text is not None and parse_desktop(text).get("X-Hotswap-Edited", "").lower() == "true"
        if edited and policy == "remove":
            policy = "park"                                                           # never silently delete a hand edit
        if policy == "park":
            if text is not None:
                pdir = os.path.join(self.paths.parked_dir, c["id"])
                os.makedirs(pdir, mode=0o700, exist_ok=True)
                dest = os.path.join(pdir, os.path.basename(path))
                shutil.move(path, dest)
                ctx.db.update("hook_artifacts", "id", a["id"], state="parked", parked_path=dest)
            return {"name": a["name"], "state": "parked"}
        if policy == "restore_on_launch":
            if text is not None:
                spec = json.loads(a["spec_json"] or "{}")
                if a["source"] == "adopted":
                    ctx.db.update("hook_artifacts", "id", a["id"], state="removed")   # cannot rewrite a foreign Exec: park instead
                    pdir = os.path.join(self.paths.parked_dir, c["id"])
                    os.makedirs(pdir, mode=0o700, exist_ok=True)
                    dest = os.path.join(pdir, os.path.basename(path))
                    shutil.move(path, dest)
                    ctx.db.update("hook_artifacts", "id", a["id"], state="parked", parked_path=dest)
                    return {"name": a["name"], "state": "parked"}
                hs = shutil.which("hotswap") or "hotswap"
                atomic_write(path, render_desktop(c["id"], a["name"], spec, c["path"], lazy=True, hotswap_bin=hs).encode())
            ctx.db.update("hook_artifacts", "id", a["id"], state="lazy")
            return {"name": a["name"], "state": "lazy"}
        if text is not None:
            os.unlink(path)
        ctx.db.update("hook_artifacts", "id", a["id"], state="removed")
        return {"name": a["name"], "state": "removed"}

    def _unadopt(self, c, a) -> dict:
        """D35: the container is unregistered. Give the adopted launcher back: where it was, as it was, without the
        hotswap keys. Nothing is removed; if another file has taken its place, the parked copy stays where it is."""
        ctx = self.ctx
        path, parked = a["path"], a["parked_path"]
        if parked and os.path.lexists(parked) and not os.path.lexists(path):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            shutil.move(parked, path)
        for p in (path, parked):
            try:
                if not p or not stat.S_ISREG(os.lstat(p).st_mode):
                    continue
                with open(p, "rb") as fh:
                    data = fh.read()
                if parse_desktop(data.decode("utf-8", "replace")).get(KEY) == c["id"]:
                    _rewrite(p, _strip_keys(data), stat.S_IMODE(os.lstat(p).st_mode))
            except FileNotFoundError:
                continue
        if parked and os.path.lexists(parked):
            ctx.notice("launcher_left_parked", "info", f"{c['name']}: {path} is taken by another file, so the launcher "
                       f"you had adopted stays at {parked}", container_id=c["id"])
        ctx.db.exec("DELETE FROM hook_artifacts WHERE id=?", (a["id"],))
        ctx.db.exec("DELETE FROM hook_offers WHERE path=?", (path,))          # it may be offered again later
        return {"name": a["name"], "state": "unadopted"}

    def bin_link_ensure(self, ref: str, name: str, target_rel: str) -> dict:
        ctx = self.ctx
        c = self._container(ref)
        _text_ok(name, "name")
        if "/" in name or name.startswith("."):
            raise Refused("a link name is a plain file name", code="bad_request")
        _rel_ok(target_rel, "target")
        planned = self._check_write_allowed(f"bin link '{name}'")
        if planned:
            return planned
        if c["state"] != "LOCAL" or c["locked"]:
            raise Refused(f"{c['name']} is not local: a link only exists while the container is local", code="not_local")
        target = os.path.join(c["path"], target_rel)
        link = os.path.join(self.paths.bin_dir, name)
        os.makedirs(self.paths.bin_dir, exist_ok=True)
        if os.path.islink(link) and os.readlink(link) == target:
            pass
        elif os.path.lexists(link):
            ctx.notice("bin_link_conflict", "info", f"{c['name']}: {link} exists and is not ours; it was left alone", container_id=c["id"])
            raise Refused(f"{link} exists; hotswap never replaces a file it did not create", code="exists")
        else:
            os.symlink(target, link)
        ctx.db.exec("INSERT INTO hook_artifacts(container_id,kind,name,path,spec_json,on_offload,source,state,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(container_id,kind,name) DO UPDATE SET path=excluded.path, "
                    "spec_json=excluded.spec_json, state='present'",
                    (c["id"], "bin_link", name, link, json.dumps({"target": target}), "remove", "script", "present", ctx.clock.now()))
        return {"path": link, "target": target, "state": "present"}

    def bin_link_remove(self, ref: str, name: str | None = None, *, reason: str = "offload") -> dict:
        c = self._container(ref)
        planned = self._check_write_allowed("removing a bin link")
        if planned:
            return planned
        arts = self.ctx.db.q("SELECT * FROM hook_artifacts WHERE container_id=? AND kind='bin_link'"
                             + (" AND name=?" if name else ""), (c["id"], name) if name else (c["id"],))
        done = []
        for a in arts:
            target = json.loads(a["spec_json"] or "{}").get("target")
            gone = "absent"
            if os.path.islink(a["path"]):
                if os.readlink(a["path"]) == target:
                    os.unlink(a["path"])
                    gone = "removed"
                else:
                    gone = "left_alone"                         # a link that is no longer ours is never touched
            if reason == "unregister":
                self.ctx.db.exec("DELETE FROM hook_artifacts WHERE id=?", (a["id"],))
            else:
                self.ctx.db.update("hook_artifacts", "id", a["id"], state="removed")
            done.append({"name": a["name"], "state": gone})
        return {"links": done}

    def enforce_by_record(self, c, reason: str) -> None:
        """Safety net after an offboard (or when hooks are disabled): whatever the script did or forgot, no recorded
        launcher or link may point at a container that is not local. Uses only the database record."""
        if c is None or not self.live:
            return
        for a in self.ctx.db.q("SELECT * FROM hook_artifacts WHERE container_id=?", (c["id"],)):
            try:
                if a["kind"] == "desktop_entry" and a["state"] == "present":
                    if reason == "unregister" and a["source"] == "adopted":
                        continue                              # D35: not parked or removed on the way out
                    self._leave(c, a, final=False)
                elif a["kind"] == "bin_link" and a["state"] == "present":
                    self.bin_link_remove(c["id"], a["name"], reason=reason)
            except OSError as e:
                self.ctx.notice("hook_failed", "info", f"{c['name']}: could not remove {a['path']}: {e}", container_id=c["id"])

    def remove_all_artifacts(self, cid: str) -> None:
        c = self.ctx.db.one("SELECT * FROM containers WHERE id=?", (cid,))
        if c is None or not self.live:
            return
        for a in self.ctx.db.q("SELECT * FROM hook_artifacts WHERE container_id=?", (cid,)):
            try:
                if a["kind"] == "desktop_entry":
                    self._leave(c, a, final=True)
                else:
                    self.bin_link_remove(cid, a["name"], reason="unregister")
            except OSError:
                pass

    # ---- adoption of launchers an installer wrote ------------------------------------------------------------------------
    def _points_into(self, entry: dict, root: str) -> bool:
        for key in ("Exec", "TryExec", "Path", "Icon"):
            v = entry.get(key, "")
            w = _first_word(v) if key in ("Exec", "TryExec") else v
            if w and (w == root or w.startswith(root + os.sep)):
                return True
        return False

    def watch(self, *, force: bool = False) -> dict:
        """Poll the applications folder: queue an offer for a NEW launcher that points into a container (never auto-
        registered), and warn about launchers that point into a container that is not local."""
        ctx = self.ctx
        out = {"offered": [], "dangling": []}
        now = time.time()
        if not force and now - self._last_watch < 20:
            return out
        self._last_watch = now
        d = self.paths.applications_dir
        try:
            names = sorted(n for n in os.listdir(d) if n.endswith(".desktop"))
        except OSError:
            return out
        conts = [(c["id"], c["name"], c["path"], c["state"], c["locked"]) for c in ctx.db.q("SELECT * FROM containers WHERE managed=1")]
        for n in names:
            p = os.path.join(d, n)
            try:
                st = os.lstat(p)
                if not stat.S_ISREG(st.st_mode):
                    continue
                with open(p, "r", encoding="utf-8", errors="replace") as fh:
                    entry = parse_desktop(fh.read(65536))
            except OSError:
                continue
            if KEY in entry:
                continue
            for cid, cname, cpath, state, locked in conts:
                if not self._points_into(entry, cpath):
                    continue
                if state != "LOCAL" or locked:
                    ctx.notice("dangling_desktop_entry", "info", f"{n} starts something inside {cname}, which is not local; "
                               "launching it will fail", container_id=cid, data={"file": p})
                    out["dangling"].append(p)
                off = ctx.db.one("SELECT * FROM hook_offers WHERE path=?", (p,))
                if off is None or (off["state"] == "offered" and off["mtime"] != st.st_mtime):
                    ctx.db.exec("INSERT INTO hook_offers(path,container_id,state,first_seen,mtime) VALUES(?,?,'offered',?,?) "
                                "ON CONFLICT(path) DO UPDATE SET mtime=excluded.mtime", (p, cid, ctx.clock.now(), st.st_mtime))
                    ctx.notice("desktop_adopt_offer", "info", f"new launcher {n} starts something inside {cname}. Adopt it so it "
                               f"follows the container: hotswap hook adopt {p}", container_id=cid,
                               data={"file": p, "name": entry.get("Name", n)})
                    out["offered"].append(p)
                break
        return out

    def offers(self) -> list:
        return [dict(r) for r in self.ctx.db.q("SELECT path,container_id,state,first_seen FROM hook_offers ORDER BY first_seen")]

    def adopt(self, file: str, *, on_offload: str = "park", who: str = "user") -> dict:
        ctx = self.ctx
        planned = self._check_write_allowed("adopting a launcher")
        if planned:
            return planned
        if on_offload != "park":                             # D38
            raise Refused("an adopted launcher can only be parked: only park is allowed because an installer's file "
                          "cannot be regenerated once it is deleted", code="bad_request")
        p = os.path.abspath(file)
        if os.path.dirname(p) != os.path.abspath(self.paths.applications_dir) or not p.endswith(".desktop"):
            raise Refused("only a .desktop file in the applications folder can be adopted", code="bad_request")
        st = os.lstat(p)
        if not stat.S_ISREG(st.st_mode):
            raise Refused("only a regular file can be adopted (not a symlink)", code="bad_request")
        with open(p, "rb") as fh:
            data = fh.read()
        entry = parse_desktop(data.decode("utf-8", "replace"))
        if KEY in entry:
            raise Refused("that launcher is already managed", code="already_adopted")
        cont = next((c for c in ctx.db.q("SELECT * FROM containers WHERE managed=1") if self._points_into(entry, c["path"])), None)
        if cont is None:
            raise Refused("that launcher does not point into a registered container", code="not_found")
        _rewrite(p, _add_keys(data, [f"{KEY}={cont['id']}", "X-Hotswap-Adopted=true"]), stat.S_IMODE(st.st_mode))
        name = entry.get("Name", os.path.basename(p))
        other = self._artifact(cont["id"], "desktop_entry", name)
        if other is not None and other["path"] != p:
            name = f"{name} ({os.path.basename(p)})"          # B41: its own record; the other one keeps its file
        ctx.db.exec("INSERT INTO hook_artifacts(container_id,kind,name,path,spec_json,on_offload,source,state,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(container_id,kind,name) DO UPDATE SET path=excluded.path, "
                    "on_offload=excluded.on_offload, source='adopted', state='present'",
                    (cont["id"], "desktop_entry", name, p, "{}", on_offload, "adopted", "present", ctx.clock.now()))
        ctx.db.exec("UPDATE hook_offers SET state='adopted' WHERE path=?", (p,))
        ctx.clear_notice("desktop_adopt_offer", cont["id"])
        ctx.oplog.record(who, "hook", f"adopted launcher {os.path.basename(p)} into {cont['name']} ({on_offload} on offload)",
                         container_id=cont["id"])
        if cont["state"] != "LOCAL" or cont["locked"]:
            self._leave(cont, ctx.db.one("SELECT * FROM hook_artifacts WHERE container_id=? AND name=?", (cont["id"], name)),
                        final=False)
        return {"container": cont["name"], "name": name, "on_offload": on_offload}

    def dismiss(self, file: str) -> dict:
        self.ctx.db.exec("UPDATE hook_offers SET state='dismissed' WHERE path=?", (os.path.abspath(file),))
        return {"dismissed": os.path.abspath(file)}

    # ---- the Drive copy under .meta/<container-id>/ -----------------------------------------------------------------------
    def upload_meta(self, cid: str) -> dict:
        ctx = self.ctx
        if ctx.observe or not ctx.area_id:
            return {"uploaded": [], "skipped": "observe"}
        done = []
        try:
            for name in (*SCRIPTS.values(), FORM):
                p = os.path.join(self.dir_for(cid), name)
                if not os.path.isfile(p):
                    continue
                ctx.store.put_file(p, f".meta/{cid}/{name}", md5=md5_file(p), size=os.path.getsize(p))
                done.append(name)
            self._set(cid, meta_dirty=0)
        except (Offline, RemoteError, Refused, OSError) as e:      # offline, or dry-run refusing an overwrite: retried later
            self._set(cid, meta_dirty=1)
            return {"uploaded": done, "pending": str(e)}
        return {"uploaded": done}

    def upload_dirty(self) -> int:
        n = 0
        for r in self.ctx.db.q("SELECT container_id FROM hooks WHERE meta_dirty=1"):
            if os.path.isdir(self.dir_for(r["container_id"])):
                if "pending" not in self.upload_meta(r["container_id"]):
                    n += 1
        return n

    def restore_meta(self, cid: str, *, apply: bool = True) -> dict:
        """rebuild: bring back onboard.sh / offboard.sh / form.json from Drive for files missing on this laptop. A script
        that is not exactly what form.json generates needs `hotswap hook approve` (the database approvals are gone)."""
        ctx = self.ctx
        out = {"restored": [], "needs_approval": []}
        try:
            listing = {e.path: e for e in ctx.store.lsjson(f".meta/{cid}", recursive=False) if not e.is_dir}
        except (Offline, RemoteError):
            return out
        d = self.dir_for(cid)
        for name in (FORM, *SCRIPTS.values()):
            e = listing.get(name)
            if e is None or os.path.lexists(os.path.join(d, name)):
                continue                                              # never overwrite what is already here
            out["restored"].append(name)
            if not apply:
                continue
            os.makedirs(d, mode=0o700, exist_ok=True)
            tmp = os.path.join(d, f".{name}.dl")
            ctx.store.download(f".meta/{cid}/{name}", tmp)
            if md5_file(tmp) != e.md5:
                os.unlink(tmp)
                out["restored"].remove(name)
                continue
            os.chmod(tmp, 0o600 if name == FORM else 0o700)
            os.replace(tmp, os.path.join(d, name))
        if apply and out["restored"]:
            for ev in EVENTS:
                data = self._read(self.script_path(cid, ev))
                if data is not None and not self._approved(cid, ev, data):
                    out["needs_approval"].append(SCRIPTS[ev])
            if out["needs_approval"]:
                ctx.notice("hook_unapproved", "info", f"{self._name(cid)}: hook scripts were restored from Drive; review them and "
                           f"run `hotswap hook approve {self._name(cid)}` before they can run", container_id=cid)
        return out

    # ---- API ----------------------------------------------------------------------------------------------------------------
    READ_OPS = ("status", "log", "offers", "show")

    def api(self, args: dict, who: str) -> dict:
        op = args.get("op")
        if self.ctx.observe and op not in self.READ_OPS:
            raise Refused(f"observe mode is read-only: 'hook {op}' would write outside the database", code="observe_mode")
        ref = args.get("container")
        if op in ("offers",):
            return {"offers": self.offers()}
        if op == "adopt":
            return self.adopt(args["file"], on_offload=args.get("on_offload", "park"), who=who)
        if op == "dismiss":
            return self.dismiss(args["file"])
        if op == "watch":
            return self.watch(force=True)
        c = self._container(ref) if ref else None
        if c is None:
            raise Refused("a container is required (--container, or HOTSWAP_CONTAINER_ID inside a hook script)", code="bad_request")
        cid = c["id"]
        if op == "desktop-entry":
            if args.get("action") == "ensure":
                return self.desktop_entry_ensure(cid, args.get("name", ""), args.get("exec", ""), icon=args.get("icon"),
                                                 categories=args.get("categories"), on_offload=args.get("on_offload", "remove"))
            if args.get("action") == "remove":
                return self.desktop_entry_remove(cid, args.get("name"), reason=args.get("reason", "offload"))
        if op == "bin-link":
            if args.get("action") == "ensure":
                return self.bin_link_ensure(cid, args.get("name", ""), args.get("target", ""))
            if args.get("action") == "remove":
                return self.bin_link_remove(cid, args.get("name"), reason=args.get("reason", "offload"))
        if op == "status":
            return self.summary(cid)
        if op == "show":
            return {"onboard": (self._read(self.script_path(cid, "onboard")) or b"").decode("utf-8", "replace"),
                    "offboard": (self._read(self.script_path(cid, "offboard")) or b"").decode("utf-8", "replace"),
                    "form": self.read_form(cid)}
        if op == "form":
            return self.form_save(cid, args.get("form"), who)
        if op == "reset":
            return self.form_reset(cid, who)
        if op == "approve":
            return self.approve(cid, who)
        if op == "enable":
            return self.set_enabled(cid, True, who)
        if op == "disable":
            res = self.set_enabled(cid, False, who)
            if self.live:
                self.enforce_by_record(c, "reconcile")
            return res
        if op == "run":
            event = args.get("event")
            if event not in EVENTS:
                raise Refused("event must be onboard or offboard", code="bad_request")
            dry = bool(args.get("dry")) or not self.live
            res = self.run(c, event, "reconcile", dry=dry)
            return {**res, "dry_run": dry}
        if op == "log":
            rows = self.ctx.db.q("SELECT * FROM hook_runs WHERE container_id=? ORDER BY id DESC LIMIT ?", (cid, int(args.get("limit", 20))))
            return {"runs": [dict(r) for r in rows]}
        if op == "upload":
            return self.upload_meta(cid)
        raise Refused(f"unknown hook operation '{op}'", code="bad_request")
