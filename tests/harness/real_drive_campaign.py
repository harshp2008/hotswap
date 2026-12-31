"""The data-loss campaign against the REAL Google Drive (work-queue item hotswap-trust-check, 30 December 2026).

The real `hotswapd` and `hotswap` (the code of this checkout) run on a throwaway area inside a sandbox folder, with HOME
and the XDG folders pointed into it, and offload to ONE throwaway Drive folder `<remote>:HotSwap-TEST-YYYYMMDD-HHMMSS`
(any other base is refused, so the real `HotSwap/` folder can never be the target). rclone is the real binary behind
tests/harness/fault_rclone.py, which breaks single calls on request (rate limit, quota, killed transfer, disk full,
corrupt download, stalled transfer). The mount check is faked in the two programs (as in runbook_rehearsal.py), and their
wall clock can be moved with a file (`ctl/clock_offset`, seconds), so a clock jump is seen by the daemon only.

    python3 -m tests.harness.real_drive_campaign --sandbox /tmp/w11c-sandbox.XXXXXX --base gdrive:HotSwap-TEST-20261230-2100 \
        [--only s01,s02] [--big-gib 3] [--out results.jsonl]

The sandbox must be an existing, empty folder named /tmp/w11c-sandbox.*; the caller removes it (and the Drive folder,
with scripts/real_drive_cleanup.py). Every scenario writes what should happen, what happened and pass/fail to --out.

"No loss" is checked the same way after every scenario: for every file the scenario created (its bytes known by MD5), the
local file has those bytes, or the live Drive object at its place has that MD5 (one `rclone lsjson --hash -R` of the
throwaway folder, by the real rclone, not through the daemon). A file whose newest bytes are nowhere is a loss.
"""
from __future__ import annotations

import argparse
import hashlib
import contextlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REAL_RCLONE = "/usr/bin/rclone"
UUID, LABEL = "7e57c0de-0000-4000-8000-000000000030", "Hotswap Scratch"
MiB = 1024 * 1024

LAUNCHER = """#!{py}
import os, sys
AREA, FLAG, OFFSET = {area!r}, {flag!r}, {offset!r}
_ismount = os.path.ismount
os.path.ismount = lambda p: os.path.exists(FLAG) if os.path.realpath(p) == AREA else _ismount(p)
sys.path.insert(0, {root!r})
import hotswap.area as _area
_findmnt = _area._findmnt


def findmnt(column, path):
    if os.path.realpath(path) == AREA or os.path.realpath(path).startswith(AREA + os.sep):
        return {{"UUID": {uuid!r}, "LABEL": {label!r}}}.get(column, "") if os.path.exists(FLAG) else ""
    return _findmnt(column, path)
_area._findmnt = findmnt
import hotswap.util as _util
_now = _util.Clock.now


def now(self):
    try:
        with open(OFFSET) as fh:
            return _now(self) + float(fh.read().strip() or 0)
    except (OSError, ValueError):
        return _now(self)
_util.Clock.now = now
from hotswap.{mod} import main
sys.exit(main())
"""


class NoRoom(Exception):
    """The shared disk has no room for this scenario now: its result would not be a result (INVALID)."""


def md5_bytes_file(path: str) -> str:
    """MD5 of a file."""
    h = hashlib.md5()
    with open(path, "rb") as fh:
        for b in iter(lambda: fh.read(4 * MiB), b""):
            h.update(b)
    return h.hexdigest()


def api_result(resp) -> dict:
    """The `result` of a `hotswap --json` answer ({"ok": .., "result": {..}} or {"ok": false, "error": ..}); {} when
    there is none. (Campaign 2 read the answer without this unwrapping, saw no file counts, and waited 6 h in setup.)"""
    if not isinstance(resp, dict):
        return {}
    r = resp.get("result") if "ok" in resp else resp
    return r if isinstance(r, dict) else {}


class World:
    """One throwaway installation: sandbox HOME, area, config, launchers, fault control, daemon."""

    def __init__(self, sb: str, base: str, out: str):
        if not re.fullmatch(r"/tmp/w11c-sandbox\.[A-Za-z0-9]+", sb) or not os.path.isdir(sb):
            raise SystemExit(f"refused: the sandbox must be an existing /tmp/w11c-sandbox.* folder, not {sb!r}")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+:HotSwap-TEST-\d{8}-\d{6}", base):
            raise SystemExit(f"refused: the Drive base must be <remote>:HotSwap-TEST-YYYYMMDD-HHMMSS, not {base!r}")
        self.sb, self.base, self.out = sb, base, out
        self.remote = base + "/HotSwap"
        j = lambda *p: os.path.join(sb, *p)  # noqa: E731
        self.home, self.area, self.bin, self.ctl, self.flag = j("home"), j("area"), j("bin"), j("ctl"), j("mounted")
        self.offset = j("ctl", "clock_offset")
        self.daemon: subprocess.Popen | None = None
        self.min_free_gb, self.big_gib = 7.0, 1.0
        self.env = dict(os.environ)
        for var, sub in (("HOME", "home"), ("XDG_DATA_HOME", "home/.local/share"), ("XDG_CONFIG_HOME", "home/.config"),
                         ("XDG_STATE_HOME", "home/.local/state"), ("XDG_CACHE_HOME", "home/.cache"), ("XDG_RUNTIME_DIR", "run")):
            os.makedirs(j(sub), mode=0o700, exist_ok=True)
            self.env[var] = j(sub)
        for k in ("HOTSWAP_CONFIG", "HOTSWAP_SOCKET", "HOTSWAP_REMOTE_BASE", "NOTIFY_SOCKET"):
            self.env.pop(k, None)
        real_home = os.path.expanduser("~")
        self.env["RCLONE_CONFIG"] = os.path.join(real_home, ".config", "rclone", "rclone.conf")
        self.env["HOTSWAP_FAULT_DIR"] = self.ctl
        self.env["HOTSWAP_REAL_RCLONE"] = REAL_RCLONE
        self.env["PATH"] = self.bin + os.pathsep + self.env["PATH"]
        for d in (self.area, self.bin, self.ctl):
            os.makedirs(d, exist_ok=True)
        open(self.flag, "w").close()
        for mod, name in (("cli", "hotswap"), ("daemon", "hotswapd")):
            p = os.path.join(self.bin, name)
            with open(p, "w") as fh:
                fh.write(LAUNCHER.format(py=sys.executable, area=os.path.realpath(self.area), flag=self.flag,
                                         offset=self.offset, root=ROOT, uuid=UUID, label=LABEL, mod=mod))
            os.chmod(p, 0o755)
        self.rclone = os.path.join(ROOT, "tests", "harness", "fault_rclone.py")
        if not os.path.exists(os.path.join(self.home, ".config", "hotswap", "config.toml")):
            self.write_config()                       # --resume keeps the config go-live wrote

    # ---- setup ---------------------------------------------------------------------------------------------------------
    def write_config(self, **over):
        """The scratch config (dry-run until go-live writes the mode line)."""
        sync = {"bwlimit_while_active": '""', "delete_grace_hours": "24.0"}
        sync.update(over.get("sync", {}))
        restore = {"reserve_extra_gb": "0.5"}
        restore.update(over.get("restore", {}))
        text = f"""[area]
mount = "{os.path.realpath(self.area)}"
area_id = "trustcheck1"
uuid = "{UUID}"
label = "{LABEL}"
drive_remote = "{self.remote}"
size_gb = 20.0

[mode]
mode = "{over.get('mode', 'dry-run')}"

[eviction]
idle_days = 3
low_free_gb = 0.5
target_free_gb = 1.0
max_txn_gb = 25.0
max_container_gb = 10.0

[activity]
settle_minutes = 0.0
scan_interval_min = 0.5
process_scan_sec = 10.0
recent_change_minutes = 10.0

[sync]
{chr(10).join(f'{k} = {v}' for k, v in sync.items())}

[restore]
{chr(10).join(f'{k} = {v}' for k, v in restore.items())}

[paths]
rclone_binary = "{self.rclone}"
"""
        d = os.path.join(self.home, ".config", "hotswap")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "config.toml"), "w") as fh:
            fh.write(text)

    def config_text(self) -> str:
        """The scratch config as it is now."""
        with open(os.path.join(self.home, ".config", "hotswap", "config.toml")) as fh:
            return fh.read()

    def set_config_value(self, section: str, key: str, value: str):
        """Change one value of the config file in place (go-live wrote the mode line; keep it)."""
        path = os.path.join(self.home, ".config", "hotswap", "config.toml")
        lines, out, cur, done = self.config_text().splitlines(), [], "", False
        for ln in lines:
            m = re.match(r"\[(.+)\]", ln)
            if m:
                if cur == section and not done:
                    out.append(f"{key} = {value}")
                    done = True
                cur = m.group(1)
            elif cur == section and re.match(rf"{re.escape(key)}\s*=", ln):
                ln, done = f"{key} = {value}", True
            out.append(ln)
        if not done:
            out += [f"[{section}]", f"{key} = {value}"] if cur != section else [f"{key} = {value}"]
        with open(path, "w") as fh:
            fh.write("\n".join(out) + "\n")

    # ---- programs ------------------------------------------------------------------------------------------------------
    def cli(self, *args, stdin: str | None = None, timeout: float = 3600, js: bool = False):
        """Run `hotswap ARGS`; returns (rc, output) or (rc, parsed JSON)."""
        cmd = [os.path.join(self.bin, "hotswap")] + (["--json"] if js else []) + [str(a) for a in args]
        r = subprocess.run(cmd, cwd=self.home, env=self.env, input=stdin, capture_output=True, text=True, timeout=timeout)
        out = (r.stdout + r.stderr).strip()
        if js:
            try:
                return r.returncode, json.loads(r.stdout)
            except ValueError:
                return r.returncode, {"_raw": out}
        return r.returncode, out

    def cli_bg(self, *args) -> subprocess.Popen:
        """Start `hotswap ARGS` without waiting."""
        return subprocess.Popen([os.path.join(self.bin, "hotswap"), *map(str, args)], cwd=self.home, env=self.env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    def start(self, wait: float = 60.0):
        """Start the daemon and wait until it answers."""
        assert self.daemon is None or self.daemon.poll() is not None, "a daemon still runs"
        logf = open(os.path.join(self.sb, "hotswapd.log"), "a")
        self.daemon = subprocess.Popen([os.path.join(self.bin, "hotswapd")], cwd=self.home, env=self.env, stdout=logf,
                                       stderr=subprocess.STDOUT, start_new_session=True)
        end = time.time() + wait
        while time.time() < end:
            rc, _ = self.cli("status", timeout=30)
            if rc == 0:
                return
            if self.daemon.poll() is not None:
                raise RuntimeError(f"hotswapd exited {self.daemon.returncode} at start (see hotswapd.log)")
            time.sleep(0.5)
        raise RuntimeError("hotswapd did not answer")

    def stop(self):
        """Stop the daemon as systemd would (SIGTERM, then wait)."""
        if self.daemon and self.daemon.poll() is None:
            self.daemon.send_signal(signal.SIGTERM)
            try:
                self.daemon.wait(120)
            except subprocess.TimeoutExpired:
                self.daemon.kill()
                self.daemon.wait()
        self.daemon = None
        self.kill_rclones()

    def kill9(self, with_children: bool):
        """kill -9 the daemon; with_children also kills its rclone (a power cut), else rclone is orphaned (a crash)."""
        assert self.daemon and self.daemon.poll() is None
        kids = self.rclone_pids()
        os.kill(self.daemon.pid, signal.SIGKILL)
        self.daemon.wait()
        if with_children:
            for pid in kids:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        self.daemon = None
        return kids

    def rclone_pids(self) -> list[int]:
        """rclone processes started for this sandbox (by its fault dir in their environment)."""
        pids = []
        for d in os.listdir("/proc"):
            if not d.isdigit():
                continue
            try:
                with open(f"/proc/{d}/environ", "rb") as fh:
                    env = fh.read()
                with open(f"/proc/{d}/cmdline", "rb") as fh:
                    cmd = fh.read()
            except OSError:
                continue
            if f"HOTSWAP_FAULT_DIR={self.ctl}".encode() in env and b"rclone" in cmd and int(d) != os.getpid():
                pids.append(int(d))
        return pids

    def kill_rclones(self):
        """Orphaned rclone calls of this sandbox, ended."""
        for pid in self.rclone_pids():
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    # ---- faults --------------------------------------------------------------------------------------------------------
    def fault(self, op: str, action: str, *, d: str = "any", times: int = 1, secs: float = 5.0):
        """Ask fault_rclone.py to break the next `times` matching calls."""
        with open(os.path.join(self.ctl, "fault.json"), "w") as fh:
            json.dump({"op": op, "dir": d, "action": action, "times": times, "secs": secs}, fh)

    def clear_fault(self):
        """No fault for the next calls."""
        for n in os.listdir(self.ctl):
            if n == "fault.json" or n.startswith("started-"):
                os.unlink(os.path.join(self.ctl, n))

    def wait_started(self, op: str, d: str, timeout: float = 600) -> bool:
        """Wait until a matching rclone call has started."""
        m = os.path.join(self.ctl, f"started-{op}-{d}")
        end = time.time() + timeout
        while time.time() < end:
            if os.path.exists(m):
                return True
            time.sleep(0.2)
        return False

    def set_clock(self, offset_s: float):
        """Move the daemon's and the CLI's wall clock by offset_s seconds."""
        with open(self.offset, "w") as fh:
            fh.write(str(offset_s))

    # ---- data ----------------------------------------------------------------------------------------------------------
    def room_for(self, nbytes: int, what: str, max_wait_s: float = 1200) -> None:
        """Wait until the root filesystem keeps at least `min_free_gb` free after `nbytes` more (the laptop's disk is
        shared with other runs: a test must never be the one that fills it). Raises NoRoom after max_wait_s."""
        end, said = time.time() + max_wait_s, False
        while True:
            free = shutil.disk_usage(self.sb).free
            if free - nbytes >= self.min_free_gb * 1024 ** 3:
                return
            if time.time() > end:
                raise NoRoom(f"{what}: {free / 1024**3:.1f} GiB free, {nbytes / 1024**3:.2f} GiB needed above the "
                             f"{self.min_free_gb:g} GiB floor")
            if not said:
                print(f"[campaign] waiting for room for {what} ({free / 1024**3:.1f} GiB free)", flush=True)
                said = True
            time.sleep(30)

    def make(self, name: str, files: dict[str, int], *, seed: int = 0) -> dict[str, str]:
        """Create Games/<name> with files {rel: size}; returns {rel: md5}."""
        self.room_for(sum(files.values()) + 4096 * len(files), f"container {name}")
        root = os.path.join(self.area, "Games", name)
        truth = {}
        for i, (rel, size) in enumerate(sorted(files.items())):
            p = os.path.join(root, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            h = hashlib.md5()
            with open(p, "wb") as fh:
                left = size
                while left > 0:
                    b = os.urandom(min(left, 8 * MiB))
                    fh.write(b)
                    h.update(b)
                    left -= len(b)
            truth[rel] = h.hexdigest()
        return truth

    def path(self, name: str, rel: str = "") -> str:
        """A path in the area."""
        return os.path.join(self.area, "Games", name, rel) if rel else os.path.join(self.area, "Games", name)

    def detail(self, name: str) -> dict:
        """`hotswap detail` as JSON."""
        _rc, d = self.cli("detail", name, js=True, timeout=120)
        return api_result(d)

    def drive_md5s(self) -> dict[str, str]:
        """Every live object of the throwaway HotSwap folder: {path: md5}, listed by the real rclone."""
        r = subprocess.run([REAL_RCLONE, "lsjson", "-R", "--hash", "--files-only", self.remote], capture_output=True,
                           text=True, env=self.env, timeout=900)
        if r.returncode == 3:                        # the folder does not exist (yet)
            return {}
        if r.returncode != 0:
            raise RuntimeError(f"listing failed: {r.stderr[-300:]}")
        return {j["Path"]: (j.get("Hashes") or {}).get("md5") for j in json.loads(r.stdout or "[]")}

    @contextlib.contextmanager
    def opened(self, name: str):
        """Give the owner read access to a locked container root for a moment (campaign 4 counted a file kept in a locked
        container as lost), then put its mode back. Only inside this sandbox."""
        root = self.path(name, "")
        assert os.path.realpath(root).startswith(os.path.realpath(self.sb) + os.sep), root
        try:
            mode = os.stat(root).st_mode & 0o7777
        except OSError:
            yield
            return
        changed = not os.access(root, os.R_OK | os.X_OK)
        if changed:
            os.chmod(root, 0o700)
        try:
            yield
        finally:
            if changed:
                os.chmod(root, mode)

    def no_loss(self, name: str, truth: dict[str, str]) -> tuple[bool, list[str], dict]:
        """Is every file's newest content still somewhere: locally or as the live Drive object at its place?"""
        d = self.detail(name)
        c = d.get("container") or d
        dp = c.get("drive_path") or ""
        listing = self.drive_md5s()
        lost, where = [], {"local": 0, "drive": 0, "both": 0}
        with self.opened(name):                       # a locked container (chmod 000) is looked into, as `verify` does
            local_ok = {}
            for rel, md5 in truth.items():
                p = self.path(name, rel)
                local_ok[rel] = os.path.isfile(p) and not os.path.islink(p) and os.access(p, os.R_OK) and md5_bytes_file(p) == md5
        for rel, md5 in truth.items():
            local = local_ok[rel]
            drive = listing.get(f"trustcheck1/{dp}/{rel}") == md5
            if local and drive:
                where["both"] += 1
            elif local:
                where["local"] += 1
            elif drive:
                where["drive"] += 1
            else:
                lost.append(rel)
        return not lost, lost, where

    def all_local(self, name: str, truth: dict[str, str]) -> list[str]:
        """Files that are not back locally with their exact bytes."""
        bad = []
        for rel, md5 in truth.items():
            p = self.path(name, rel)
            if not (os.path.isfile(p) and md5_bytes_file(p) == md5):
                bad.append(rel)
        return bad

    def state(self, name: str) -> str:
        """The container's state."""
        c = self.detail(name)
        c = c.get("container") or c
        return f"{c.get('state')}{' attention=' + c['attention'] if c.get('attention') else ''}"

    def wait_state(self, name: str, want: tuple, timeout: float = 1800) -> str:
        """Wait until the container is in one of `want` (with no job running)."""
        end, s = time.time() + timeout, ""
        while time.time() < end:
            s = self.state(name)
            _rc, jobs = self.cli("jobs", js=True, timeout=60)
            jobs = api_result(jobs)
            busy = isinstance(jobs, dict) and any(j.get("state") in ("queued", "running", "waiting_network")
                                                   for j in jobs.get("jobs", []))
            if s.split()[0] in want and not busy:
                return s
            time.sleep(2)
        return s

    def record(self, row: dict):
        """Append one result row. A result that met a real full disk is no result: INVALID, to be run again (s07 makes its
        "no space left" on purpose, through fault_rclone.py)."""
        row["at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        row["free_gib"] = round(shutil.disk_usage(self.sb).free / 1024 ** 3, 2)
        if row.get("result") and row.get("scenario") != "s07_disk_full" and "no space left" in json.dumps(row).lower():
            row["result"], row["invalid_because"] = "INVALID", "the shared disk was full during the scenario"
        with open(self.out, "a") as fh:
            fh.write(json.dumps(row) + "\n")
        print(json.dumps(row), flush=True)

    def notices(self) -> str:
        """Unread notices, as text."""
        return self.cli("notices", timeout=60)[1]


def main(argv=None) -> int:
    """Set up the world and run the scenarios asked for."""
    from tests.harness import real_drive_scenarios as S
    ap = argparse.ArgumentParser()
    ap.add_argument("--sandbox", required=True)
    ap.add_argument("--base", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--only", default="")
    ap.add_argument("--big-gib", type=float, default=1.0)
    ap.add_argument("--min-free-gb", type=float, default=7.0, help="never let the root filesystem go below this")
    ap.add_argument("--resume", action="store_true", help="the sandbox is already set up: start the daemon only")
    a = ap.parse_args(argv)
    w = World(a.sandbox, a.base, a.out)
    w.big_gib, w.min_free_gb = a.big_gib, a.min_free_gb
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))   # stop its daemon on kill
    try:
        if a.resume:
            w.start()
        else:
            S.setup(w)
        names = [n for n in S.ORDER if not a.only or n in a.only.split(",")]
        for n in names:
            t = time.time()
            try:
                getattr(S, n)(w)
            except Exception as e:                    # a broken scenario is a result too; the world goes on
                import traceback
                w.record({"scenario": n, "result": "INVALID" if isinstance(e, NoRoom) else "ERROR", "error": f"{type(e).__name__}: {e}",
                          "trace": traceback.format_exc()[-1500:], "seconds": round(time.time() - t, 1)})
                if w.daemon is None or w.daemon.poll() is not None:
                    w.daemon = None
                    w.kill_rclones()
                    w.start()
    finally:
        w.stop()
    return 0


if __name__ == "__main__":
    if ROOT not in sys.path:
        sys.path.insert(0, ROOT)
    sys.exit(main())
