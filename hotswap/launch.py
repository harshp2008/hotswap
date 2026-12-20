"""`hotswap run <container> -- <command>`: the launch wrapper (DESIGN.md "Locking and the launch wrapper").

1. If files are missing, check the network (the daemon answers within 10 s); offline -> say so and exit, never hang
   a launcher.
2. Ask the daemon to restore (it may offload another container first; rule 4 can refuse: then say so and exit).
3. Desktop notification that updates every `poll` seconds with GB done and GB left.
4. Wait up to `restore_wait_minutes`; past that stop waiting (the restore goes on in the background).
5. Record the launch, then start the command with the environment unchanged.

The wrapper only talks to the daemon over the control socket; it never touches the lock itself. A container that is
fully local starts at once, even with no network.

Exit codes: 0/the command's own (it is exec'ed), 2 unknown container, 4 offline, 5 area full, 6 needs attention,
7 timed out waiting (restore continues), 1 anything else, 127 command not found.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time

from .errors import HotswapError
from .util import human

EXIT_NOT_FOUND, EXIT_OFFLINE, EXIT_FULL, EXIT_ATTENTION, EXIT_TIMEOUT, EXIT_OTHER, EXIT_NO_COMMAND = 2, 4, 5, 6, 7, 1, 127


def desktop_notifier():
    """notify-send with a 'synchronous' hint, so each update replaces the previous bubble. None when unavailable."""
    exe = shutil.which("notify-send")
    if not exe or not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        return None

    def notify(summary: str, body: str, key: str) -> None:
        try:
            subprocess.run([exe, "--app-name=hotswap", f"--hint=string:x-canonical-private-synchronous:hotswap-{key}",
                            summary, body], timeout=5, capture_output=True)
        except (OSError, subprocess.SubprocessError):
            pass
    return notify


def _missing(d: dict) -> int:
    f = d.get("files") or {}
    return int(f.get("EVICTED", 0)) + int(f.get("RESTORING", 0)) + int(f.get("LOST", 0))


def _closed(d: dict) -> bool:
    return bool(d.get("locked")) or d["state"] != "LOCAL" or _missing(d) > 0


def _progress_line(d: dict) -> str:
    size, local = int(d.get("size_bytes", 0)), int(d.get("local_bytes", 0))
    return f"{human(local)} of {human(size)} restored, {human(max(0, size - local))} left"


def run_wrapper(client, container: str, argv: list[str], *, wait_minutes: float = 60.0, poll: float = 5.0,
                notify=None, exec_fn=None, out=None, sleep=time.sleep, now=time.monotonic, _again: bool = False) -> int:
    """`client` has `request(cmd, args) -> {"ok", "result"|"error"}` (api.Client). `exec_fn(file, argv)` replaces the
    process in production; tests pass a recorder. Returns an exit code (only returns when nothing was exec'ed)."""
    out = out or sys.stderr
    exec_fn = exec_fn or os.execvp                 # looked up at call time, so a test can replace it

    def say(msg: str) -> None:
        print(f"hotswap run: {msg}", file=out, flush=True)

    def call(cmd: str, args: dict) -> dict:
        r = client.request(cmd, args)
        if not r["ok"]:
            raise HotswapError(r["error"]["message"], code=r["error"]["code"], data=r["error"].get("data"))
        return r["result"]

    if not argv:
        say("no command given (hotswap run <container> -- <command>)")
        return EXIT_OTHER
    try:
        d = call("detail", {"container": container})["container"]
    except HotswapError as e:
        say(f"{e.message} [{e.code}]")
        return EXIT_NOT_FOUND if e.code in ("not_found", "ambiguous") else EXIT_OTHER
    cid, name = d["id"], d["name"]
    if d.get("attention") and d["attention"] not in ("mass_delete", "root_missing", "lost_files", "bad_folder_name"):
        say(f"{name} needs attention ({d['attention']}): open the app or run `hotswap detail`")
        return EXIT_ATTENTION
    need_restore, dry = _closed(d), False
    for attempt in range(3 if need_restore else 0):
            try:
                res = call("restore", {"container": cid, "wait": 0, "queue_if_offline": False})
            except HotswapError as e:
                if e.code == "already_queued":
                    res = {"job": (e.data or {}).get("job")}
                else:
                    say(f"{e.message} [{e.code}]")
                    return {"offline": EXIT_OFFLINE, "area_full": EXIT_FULL, "attention": EXIT_ATTENTION}.get(e.code, EXIT_OTHER)
            job = res.get("job")
            dry = bool(res.get("dry_run"))
            if job is not None:
                deadline = now() + wait_minutes * 60
                last_line = None
                while True:
                    j = call("job", {"job": job, "wait": poll})["job"]
                    if j["state"] == "done":
                        break
                    if j["state"] in ("failed", "cancelled"):
                        err = j.get("error") or {}
                        say(f"the restore of {name} {j['state']}: {err.get('message', '')}")
                        return EXIT_OTHER
                    dd = call("detail", {"container": cid})["container"]
                    line = _progress_line(dd) + (" (waiting for the network)" if j["state"] == "waiting_network" else "")
                    if line != last_line:
                        say(f"{name}: {line}")
                        last_line = line
                    if notify:
                        notify(f"Restoring {name}", line, cid)
                    if now() >= deadline:
                        say(f"still restoring after {wait_minutes:g} minutes; the restore continues in the background. "
                            "Start the game again when it is done.")
                        return EXIT_TIMEOUT
                    if j["state"] == "queued":
                        sleep(0)                      # the daemon's own wait paces the loop
                dry = bool((j.get("result") or {}).get("dry_run"))
                if dry:
                    say(f"dry-run: the restore of {name} was only planned; starting anyway")
            d = call("detail", {"container": cid})["container"]
            if (d["locked"] or d["state"] != "LOCAL" or _missing(d)) and not dry:
                if attempt < 2 and not d.get("attention"):
                    say(f"{name} was {d['state']} when the restore ended (an offload may have been running): asking again")
                    continue
                say(f"{name} is {d['state']} after the restore: not starting {argv[0]}")
                return EXIT_ATTENTION if d.get("attention") else EXIT_OTHER
            if notify:
                notify(f"{name} is ready", "starting", cid)
            break
    try:
        call("launch", {"container": cid})
        if not dry and not _again and _closed(call("detail", {"container": cid})["container"]):
            # B92: an automatic offload had begun in between; the launch just recorded stops it. Wait until it is open again
            say(f"{name} was about to be offloaded: getting it back first")
            return run_wrapper(client, container, argv, wait_minutes=wait_minutes, poll=poll, notify=notify, exec_fn=exec_fn,
                               out=out, sleep=sleep, now=now, _again=True)
    except HotswapError as e:
        say(f"could not record the launch: {e.message}")
    try:
        exec_fn(argv[0], argv)
    except FileNotFoundError:
        say(f"command not found: {argv[0]}")
        return EXIT_NO_COMMAND
    except PermissionError:
        say(f"cannot execute: {argv[0]}")
        return EXIT_NO_COMMAND
    return 0
