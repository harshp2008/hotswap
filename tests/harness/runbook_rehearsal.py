"""Rehearse docs/PHASE7-RUNBOOK.md with the real CLI and the real daemon, on a throwaway area. Never /mnt/hotswap.

Every ```bash block of the runbook runs in order, as the owner would type it, with three substitutions: `/mnt/hotswap` is a folder
in a sandbox (`/tmp/hotswap-sandbox.*`, made and removed by tests/harness/sandbox.py), `gdrive:HotSwap` a local folder there (the
real `rclone` binary talks to it), and HOME and the XDG folders point into the sandbox. The mount check is faked in the two
commands only (`os.path.ismount` and the UUID/label lookup of hotswap.area), from a flag file that `sudo umount` / `sudo mount`
remove and create. What needs the real partition, sudo, pipx or GNOME is not run and says so. After each command the transcript
shows the runbook's "Expect" paragraph next to the real output; it judges nothing (docs/reports/REPORT-fix-b96-docs.md).

With --owner-state, two small folders named like the owner's (`MetroLastLightRedux`, `Watch Dogs 2`) are put in `Games` and
registered before step 3.1, as on the real partition since 20 December.

usage:  python3 -m tests.harness.runbook_rehearsal [--owner-state] [--out FILE]
"""
from __future__ import annotations

import argparse
import os
import re
import shlex
import signal
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tests.harness import sandbox as _sb  # noqa: E402

RUNBOOK = os.path.join(ROOT, "docs", "PHASE7-RUNBOOK.md")
UUID, LABEL = "4b1a7068-40b8-4f7a-b77e-2f0efaeed538", "Hotswap Storage"
NOT_RUN = (("lsattr", "needs the real partition"), ("chattr", "needs the real partition"), ("sudo touch", "needs the real partition"),
           ("findmnt", "needs the real partition"), ("fuser", "needs the real partition"), ("pipx", "pipx: the commands run "
           "the code of this checkout instead, through a wrapper"))

LAUNCHER = """#!{py}
import os, sys
AREA, FLAG = {area!r}, {flag!r}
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
from hotswap.{mod} import main
sys.exit(main())
"""


def blocks(text: str):
    """(heading, command, expect) for every ```bash block, in order; stops at 'Stop and paste'."""
    lines, out, head, i = text.splitlines(), [], "", 0
    while i < len(lines):
        ln = lines[i]
        if ln.startswith("#"):
            head = ln.lstrip("# ").strip()
            if head.startswith("Stop and paste"):
                break
        if ln.strip() == "```bash":
            j = i + 1
            while lines[j].strip() != "```":
                j += 1
            cmd = "\n".join(lines[i + 1:j])
            k, expect = j + 1, []
            while k < len(lines) and not lines[k].startswith("```") and not lines[k].startswith("#"):
                if lines[k].startswith("**Expect"):
                    while k < len(lines) and lines[k].strip():
                        expect.append(lines[k])
                        k += 1
                    break
                k += 1
            out.append((head, cmd, " ".join(expect)))
            i = j
        i += 1
    return out


class Rehearsal:
    """Runs the runbook's commands against a throwaway installation."""
    def __init__(self, sb: str, log, owner_state: bool = False):
        self.sb, self.log, self.owner_state = sb, log, owner_state
        self.home, self.area, self.drive = (os.path.join(sb, n) for n in ("home", "area", "drive"))
        self.flag, self.bin = os.path.join(sb, "mounted"), os.path.join(sb, "bin")
        self.daemon = None
        self.last = ""
        self.env = dict(os.environ)
        for var, sub in (("HOME", "home"), ("XDG_DATA_HOME", "home/.local/share"), ("XDG_CONFIG_HOME", "home/.config"),
                         ("XDG_STATE_HOME", "home/.local/state"), ("XDG_CACHE_HOME", "home/.cache"), ("XDG_RUNTIME_DIR", "run")):
            d = os.path.join(sb, sub)
            os.makedirs(d, mode=0o700, exist_ok=True)
            self.env[var] = d
        self.env.pop("HOTSWAP_CONFIG", None)
        self.env.pop("HOTSWAP_SOCKET", None)
        self.env["PATH"] = self.bin + os.pathsep + self.env["PATH"]
        for d in (self.area, self.drive, self.bin, os.path.join(self.area, "_unmanaged", "Wine")):
            os.makedirs(d, exist_ok=True)
        os.makedirs(os.path.join(self.area, "lost+found"), mode=0o700, exist_ok=True)
        with open(os.path.join(self.area, "_unmanaged", "Wine", "game.exe"), "wb") as fh:
            fh.write(b"MZ" + b"\0" * 1000)
        open(self.flag, "w").close()
        for mod, name in (("cli", "hotswap"), ("daemon", "hotswapd")):
            p = os.path.join(self.bin, name)
            with open(p, "w") as fh:
                fh.write(LAUNCHER.format(py=sys.executable, area=os.path.realpath(self.area), flag=self.flag, root=ROOT,
                                         uuid=UUID, label=LABEL, mod=mod))
            os.chmod(p, 0o755)
        self._candidates()

    def _candidates(self):
        """The two folders of step 1: a game-like one, and one with many small files."""
        a = os.path.join(self.home, "Games", "METRO_LAST_LIGHT_REDUX_FOLDER")
        os.makedirs(os.path.join(a, "content"), exist_ok=True)
        for n in range(12):
            with open(os.path.join(a, "content", f"pak{n}.bin"), "wb") as fh:
                fh.truncate(2_000_000 + n * 1000)
        b = os.path.join(self.home, "Games", "ANOTHER_CANDIDATE_FOLDER")
        for n in range(2100):
            d = os.path.join(b, f"d{n // 100}")
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, f"s{n}.lua"), "w") as fh:
                fh.write("x" * (n % 500))

    def sub(self, cmd: str) -> str:
        """A runbook command with real paths and remotes replaced by sandbox ones."""
        cmd = cmd.replace('~/"Documents/GITHUB PROJECTS/hotswap"', shlex.quote(ROOT))
        cmd = cmd.replace("gdrive:HotSwap", os.path.join(self.drive, "HotSwap"))
        return cmd.replace("/mnt/hotswap", os.path.realpath(self.area))

    def say(self, text=""):
        """Write a line to the transcript."""
        print(text, file=self.log, flush=True)

    def run(self, cmd: str, *, stdin: str | None = None, timeout: int = 180) -> str:
        """Run one shell command in the sandbox and return its output."""
        r = subprocess.run(["bash", "-c", cmd], cwd=self.home, env=self.env, input=stdin, capture_output=True, text=True,
                           timeout=timeout)
        out = (r.stdout + r.stderr).rstrip()
        self.say(out)
        self.say(f"   [rc {r.returncode}]")
        self.last = out
        return out

    # ---- the daemon in "terminal A" ---------------------------------------------------------------------------------------------
    def start_daemon(self, cmd: str):
        """Start the daemon of "terminal A"."""
        if self.daemon and self.daemon.poll() is None:      # never two: the one before would be left behind
            self.say("   [a daemon still ran in terminal A: Ctrl+C first]")
            self.ctrl_c()
        self.daemon = subprocess.Popen(["bash", "-c", cmd], cwd=self.home, env=self.env, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL, start_new_session=True)
        for _ in range(100):
            r = subprocess.run(["bash", "-c", "hotswap status"], cwd=self.home, env=self.env, capture_output=True, text=True)
            if r.returncode == 0:
                break
            time.sleep(0.2)
        self.say(f"   [started in terminal A, pid {self.daemon.pid}]")

    def ctrl_c(self):
        """Stop it as Ctrl+C would."""
        if self.daemon and self.daemon.poll() is None:
            os.killpg(self.daemon.pid, signal.SIGINT)
            try:
                self.daemon.wait(30)
            except subprocess.TimeoutExpired:
                os.killpg(self.daemon.pid, signal.SIGKILL)
                self.daemon.wait()
            self.say(f"   [Ctrl+C in terminal A: the daemon ended with {self.daemon.returncode}]")
        self.daemon = None

    # ---- one runbook block ------------------------------------------------------------------------------------------------------
    def block(self, head: str, cmd: str, expect: str):
        """Run one runbook step and record what was expected and seen."""
        self.say(f"$ {cmd}")
        why = next((w for k, w in NOT_RUN if k in cmd), None)
        if cmd.startswith("sudo umount"):
            os.unlink(self.flag)
            self.say("   [faked: the mount check now says not mounted]")
            if self.daemon:
                self.ctrl_c()
        elif cmd.startswith("sudo mount"):
            if head.startswith("2.6"):                   # the prose before it: Ctrl+C in terminal A
                self.ctrl_c()
            open(self.flag, "w").close()
            self.say("   [faked: mounted again]")
            if head.startswith("2.6"):                   # the prose: start the daemon again, then `hotswap status`
                self.say("$ hotswapd 2>&1 | tee -ai ~/hotswapd-trial.log      (terminal A, again)")
                self.start_daemon(self.sub("hotswapd 2>&1 | tee -ai ~/hotswapd-trial.log"))
                self.say("$ hotswap status")
                self.run("hotswap status")
        elif why:
            self.say(f"   [not run: {why}]")
        elif cmd.startswith("hotswapd"):
            self.start_daemon(self.sub(cmd))
        elif "hotswap undo NUMBER" in cmd:
            m = re.search(r"^\s*#?(\d+)\b[^\n]*\bpin", self.last, re.M)
            n = m.group(1) if m else "NUMBER"
            self.say(f"   [NUMBER is {n}, from the `pin` line above]")
            self.run(self.sub(cmd.replace("NUMBER", n)))
        elif cmd.startswith("rm -r "):
            for p in (self.home + q[1:] if q.startswith("~/") else q for q in shlex.split(self.sub(cmd))[2:]):
                self.say(f"   [findmnt -T {p}: {subprocess.run(['findmnt', '-n', '-o', 'TARGET', '-T', p], capture_output=True, text=True).stdout.strip()}]")
            self.run(self.sub(cmd))
        else:
            self.run(self.sub(cmd), stdin="y\n" if cmd.strip() == "hotswap setup-area" else None)
        self.say(f"   --- runbook says: {expect}")
        self.say()

    def extra_b96(self):
        """Not in the runbook: B96 (D85), a program that keeps file1.txt open during `history-restore --replace-local`."""
        f = os.path.join(os.path.realpath(self.area), "Games", "hotswap-trial", "file1.txt")
        ready = os.path.join(self.sb, "holder-ready")
        self.say("## extra (not in the runbook): B96, a program keeps file1.txt open during history-restore")
        holder = subprocess.Popen([sys.executable, "-c", f"import sys,time\nfh=open({f!r},'r+b')\nopen({ready!r},'w').close()\n"
                                   "sys.stdin.readline()\n"], stdin=subprocess.PIPE, env=self.env)
        for _ in range(200):
            if os.path.exists(ready):
                break
            time.sleep(0.02)
        self.say(f"   [a python3 process, pid {holder.pid}, holds {f} open]")
        self.say("$ hotswap history-restore hotswap-trial --path file1.txt --replace-local")
        self.run("hotswap history-restore hotswap-trial --path file1.txt --replace-local")
        holder.communicate(b"\n", timeout=10)
        self.say("   [the program closed the file]")
        self.say("$ hotswap history-restore hotswap-trial --path file1.txt --replace-local")
        self.run("hotswap history-restore hotswap-trial --path file1.txt --replace-local")
        self.say("   --- expected (D85): first `... is open in python3 (pid N, fd): nothing was restored ... [in_use]`, then restored")
        self.say()

    def owner_containers(self):
        """As on the real partition since 20 December: two game folders in Games, registered (small stand-ins here)."""
        self.say("## owner state (not in the runbook): MetroLastLightRedux and Watch Dogs 2 in Games, registered")
        for name in ("MetroLastLightRedux", "Watch Dogs 2"):
            d = os.path.join(os.path.realpath(self.area), "Games", name)
            os.makedirs(os.path.join(d, "bin"), exist_ok=True)
            for n in range(3):
                with open(os.path.join(d, "bin", f"part{n}.dat"), "wb") as fh:
                    fh.write(os.urandom(2000))
            cmd = f"hotswap register {shlex.quote(d)} >/dev/null && echo registered {shlex.quote(name)}"
            self.say(f"$ {cmd}")
            self.run(cmd)
        self.say()

    def go(self):
        """Rehearse the whole runbook."""
        text = open(RUNBOOK, encoding="utf-8").read()
        try:
            for head, cmd, expect in blocks(text):
                if self.owner_state and head.startswith("3.1") and not getattr(self, "_owner", False):
                    self._owner = True
                    self.owner_containers()
                if head.startswith("4.8") and not getattr(self, "_b96", False):
                    self._b96 = True
                    self.extra_b96()
                self.block(head, cmd, expect)
        finally:
            self.ctrl_c()


def main() -> int:
    """Command line: rehearse and write the transcript."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="-")
    ap.add_argument("--owner-state", action="store_true")
    a = ap.parse_args()
    sb = _sb.create()
    log = sys.stdout if a.out == "-" else open(a.out, "w")
    try:
        r = Rehearsal(sb, log, a.owner_state)
        r.say(f"# runbook rehearsal, {time.strftime('%Y-%m-%d %H:%M %Z')}, code of {ROOT}")
        r.say(f"# variant: {'owner state (two more containers registered before 3.1)' if a.owner_state else 'fresh area'}")
        r.say(f"# area {os.path.realpath(r.area)} (stands for /mnt/hotswap), Drive {r.drive}/HotSwap (stands for gdrive:HotSwap)")
        r.say()
        r.go()
    finally:
        ok, why = _sb.remove(sb)
        if not ok:
            print(f"sandbox left: {sb}: {why}", file=sys.stderr)
        if log is not sys.stdout:
            log.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
