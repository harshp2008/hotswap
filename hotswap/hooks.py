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

Here: `HookManager` (state, approval, running, events, reconciler, the Drive backup, the API). The form and script
generator are in `hook_form.py`, desktop entry text in `hook_desktop.py`, and the files created outside a container
(with adoption) in `hook_artifacts.py`.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import stat
import subprocess
import time

from .errors import Offline, Refused, RemoteError
from .hook_artifacts import Artifacts
from .hook_form import EVENTS, SCRIPTS, FORM, sha256_bytes, validate_form, check_new_form, generate_scripts
from .util import atomic_write, md5_file

MAX_OUTPUT = 8192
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


class HookManager(Artifacts):
    """The hooks of every container: their scripts and approval, running them, and keeping launchers in step."""
    def __init__(self, ctx):
        self.ctx = ctx
        self._dry_logged: set[str] = set()
        self._last_watch = 0.0

    # ---- places ----------------------------------------------------------------------------------------------
    @property
    def paths(self):
        """The daemon's install paths."""
        return self.ctx.paths

    def dir_for(self, cid: str) -> str:
        """A container's hook folder."""
        return os.path.join(self.paths.hooks_dir, cid)

    def script_path(self, cid: str, event: str) -> str:
        """The script of one event."""
        return os.path.join(self.dir_for(cid), SCRIPTS[event])

    def form_path(self, cid: str) -> str:
        """The container's `form.json`."""
        return os.path.join(self.dir_for(cid), FORM)

    @property
    def cfg(self):
        """The `[hooks]` section of the config."""
        return self.ctx.cfg.hooks

    @property
    def live(self) -> bool:
        """May hooks run and write by themselves (not observe or dry-run)?"""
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
        """The container's valid form, or None."""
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
        """Hook state of a container as the API reports it."""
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
        """Save a form, generate its scripts and approve them."""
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
        """Regenerate the scripts from the saved form."""
        form = self.read_form(cid)
        if form is None:
            raise Refused("there is no valid form.json to regenerate the scripts from", code="no_form")
        return self.form_save(cid, form, who)

    def approve(self, cid: str, who: str = "user") -> dict:
        """Approve the scripts as they are now."""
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
        """Turn a container's hooks on or off."""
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
        """Run the onboard hook."""
        return self.fire(cid, "onboard", reason)

    def offboard(self, cid: str, reason: str) -> dict:
        """Run the offboard hook."""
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
        """Which hook should last have run for this container, or None while restoring."""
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

    # ---- the Drive copy under .meta/<container-id>/ -----------------------------------------------------------------------
    def upload_meta(self, cid: str) -> dict:
        """Back up the scripts and form under `.meta/` on Drive."""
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
        """Upload every backup that is still pending."""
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
        """The `hook` command of the control socket."""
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
