#!/usr/bin/env python3
"""Remove the throwaway Drive folder of a phase 6 run and PROVE it is gone with a listing.

    scripts/real_drive_cleanup.py gdrive:HotSwap-TEST-20261207-004613

Refuses anything that is not `<remote>:HotSwap-TEST-YYYYMMDD-HHMMSS` (so the real `HotSwap/` folder, or any other
folder, can never be removed by this script). `rclone purge` on Drive sends the folder to the Drive trash (it does not
empty the trash; the owner can empty it). Exit 0 only when the folder no longer appears in the remote's top-level listing.
"""
import re
import subprocess
import sys


def main(argv: list[str]) -> int:
    """Remove one `HotSwap-TEST-*` folder from the real Drive."""
    if len(argv) != 1 or not re.fullmatch(r"[A-Za-z0-9_.-]+:HotSwap-TEST-\d{8}-\d{6}", argv[0]):
        print("usage: real_drive_cleanup.py <remote>:HotSwap-TEST-YYYYMMDD-HHMMSS", file=sys.stderr)
        return 2
    base = argv[0]
    remote, folder = base.split(":", 1)
    before = subprocess.run(["rclone", "lsf", base, "-R", "--files-only"], capture_output=True, text=True)
    print(f"files inside before removal: {len(before.stdout.split())}")
    p = subprocess.run(["rclone", "purge", base], capture_output=True, text=True)
    print("purge rc", p.returncode, p.stderr.strip()[-200:])
    top = subprocess.run(["rclone", "lsf", f"{remote}:", "--dirs-only", "--max-depth", "1"], capture_output=True, text=True)
    names = [x.rstrip("/") for x in top.stdout.splitlines()]
    gone = folder not in names
    print(f"listing of {remote}: after removal ({len(names)} folders): {'folder NOT present' if gone else 'FOLDER STILL PRESENT'}")
    again = subprocess.run(["rclone", "lsf", base], capture_output=True, text=True)
    print("listing of the folder itself: rc", again.returncode, "->", "directory not found" if again.returncode == 3 else again.stdout[:100])
    return 0 if gone and again.returncode == 3 else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
