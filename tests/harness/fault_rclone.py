#!/usr/bin/env python3
"""A stand-in `rclone` for the real-Drive campaign (tests/harness/real_drive_campaign.py): it runs the REAL rclone,
and on request breaks one kind of call in a way the real world does.

The daemon under test finds it through `paths.rclone_binary`. It reads the fault to inject from `$HOTSWAP_FAULT_DIR/fault.json`
(written by the campaign) and logs every call to `$HOTSWAP_FAULT_DIR/calls.log`. Without a fault file it simply runs rclone.

fault.json: {"op": "copy" | "copyto" | "...", "dir": "up" | "down" | "any", "action": ..., "times": N, "secs": S}

actions:
  ratelimit     print Drive's 403 rateLimitExceeded text and exit 1 (nothing transferred)
  quota         print Drive's 403 storageQuotaExceeded text and exit 1 (nothing transferred)
  kill_after    run rclone, SIGKILL it after `secs` (a dropped connection or a killed transfer), exit 137
  enospc        run rclone, SIGKILL it after `secs`, then report "no space left on device" (a disk that filled mid-download)
  corrupt       run rclone to the end, then flip one byte in the middle of the first downloaded file (a bad download that
                rclone did not notice)
  stall         run rclone, SIGSTOP it for `secs`, then SIGCONT it (a laptop asleep in the middle of a transfer)

`times` counts down in the file; at 0 the fault file is removed. A marker `started-<op>-<dir>` is written when a matching
call starts (fault or not), so the campaign can time a daemon kill to the middle of a transfer.
"""
import json
import os
import signal
import subprocess
import sys
import time

REAL = os.environ.get("HOTSWAP_REAL_RCLONE", "/usr/bin/rclone")
CTL = os.environ.get("HOTSWAP_FAULT_DIR", "")

RATE = ("ERROR : googleapi: Error 403: Rate Limit Exceeded, rateLimitExceeded\n"
        "Failed to copy: googleapi: Error 403: Rate Limit Exceeded, rateLimitExceeded\n")
QUOTA = ("ERROR : googleapi: Error 403: The user's Drive storage quota has been exceeded., storageQuotaExceeded\n"
         "Failed to copy: googleapi: Error 403: The user's Drive storage quota has been exceeded., storageQuotaExceeded\n")


def direction(args: list[str]) -> str:
    """'up' when the source is a local path, 'down' when the destination is, '' otherwise."""
    pos = [a for a in args[1:3] if not a.startswith("-")]
    if len(pos) < 2:
        return ""
    src, dst = pos
    if src.startswith("/") and not dst.startswith("/"):
        return "up"
    if dst.startswith("/") and not src.startswith("/"):
        return "down"
    return ""


def log(line: str) -> None:
    """One line to calls.log."""
    if CTL:
        with open(os.path.join(CTL, "calls.log"), "a") as fh:
            fh.write(f"{time.time():.3f} {os.getpid()} {line}\n")


def take_fault(op: str, d: str):
    """The fault to apply to this call, or None; counts it down."""
    if not CTL:
        return None
    path = os.path.join(CTL, "fault.json")
    try:
        with open(path) as fh:
            f = json.load(fh)
    except (OSError, ValueError):
        return None
    if f.get("op") != op or f.get("dir", "any") not in ("any", d):
        return None
    f["times"] = int(f.get("times", 1)) - 1
    if f["times"] <= 0:
        os.unlink(path)
    else:
        with open(path + ".tmp", "w") as fh:
            json.dump(f, fh)
        os.replace(path + ".tmp", path)
    return f


def flip_first(args: list[str], listing: bytes) -> str:
    """Flip one byte in the middle of the first file of the listing at the destination."""
    dst = [a for a in args[1:3] if not a.startswith("-")][1]
    rels = [r for r in listing.decode("utf-8", "surrogateescape").splitlines() if r]
    target = os.path.join(dst, rels[0]) if rels and args[0] == "copy" else dst
    size = os.path.getsize(target)
    with open(target, "r+b") as fh:
        fh.seek(size // 2)
        b = fh.read(1) or b"\0"
        fh.seek(size // 2)
        fh.write(bytes([b[0] ^ 0xFF]))
    return target


def main() -> int:
    """Run the real rclone, with the fault the campaign asked for."""
    args = sys.argv[1:]
    op = args[0] if args else ""
    d = direction(args) if op in ("copy", "copyto") else ""
    if CTL and op in ("copy", "copyto"):
        open(os.path.join(CTL, f"started-{op}-{d}"), "w").close()
    f = take_fault(op, d)
    bw = args[args.index("--bwlimit") + 1] if "--bwlimit" in args[:-1] else ""
    log(f"{op} {d} {'FAULT ' + f['action'] if f else ''} {' '.join(args[1:3])}{' --bwlimit ' + bw if bw else ''}")
    if f is None:
        os.execv(REAL, [REAL, *args])
    stdin = sys.stdin.buffer.read() if not sys.stdin.isatty() else b""
    act = f["action"]
    if act == "ratelimit":
        sys.stderr.write(RATE)
        return 1
    if act == "quota":
        sys.stderr.write(QUOTA)
        return 1
    p = subprocess.Popen([REAL, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if act in ("kill_after", "enospc"):
        try:
            out, err = p.communicate(stdin, timeout=float(f.get("secs", 5)))
            sys.stdout.buffer.write(out)
            sys.stderr.buffer.write(err)
            log(f"{op} {d} finished before the kill (rc {p.returncode})")
            return p.returncode
        except subprocess.TimeoutExpired:
            p.kill()
            p.communicate()
            log(f"{op} {d} killed after {f.get('secs')} s")
            if act == "enospc":
                sys.stderr.write("ERROR : write: no space left on device\nFailed to copy: write: no space left on device\n")
                return 1
            return 137
    if act == "stall":
        p.stdin.write(stdin)
        p.stdin.close()
        time.sleep(1.0)
        os.kill(p.pid, signal.SIGSTOP)
        log(f"{op} {d} stopped for {f.get('secs')} s")
        time.sleep(float(f.get("secs", 30)))
        os.kill(p.pid, signal.SIGCONT)
        out, err = p.stdout.read(), p.stderr.read()
        p.wait()
        sys.stdout.buffer.write(out)
        sys.stderr.buffer.write(err)
        log(f"{op} {d} continued, rc {p.returncode}")
        return p.returncode
    if act == "corrupt":
        out, err = p.communicate(stdin)
        if p.returncode == 0 and d == "down":
            log(f"{op} {d} corrupted {flip_first(args, stdin)}")
        sys.stdout.buffer.write(out)
        sys.stderr.buffer.write(err)
        return p.returncode
    sys.stderr.write(f"fault_rclone: unknown action {act}\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
