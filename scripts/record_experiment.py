#!/usr/bin/env python3
"""Write one experiment record under docs/experiments/ after a test run (date, time, the machine, metadata, exact counts,
revert hash)."""
import argparse
import datetime as dt
import os
import platform
import subprocess
import sys
import xml.etree.ElementTree as ET


def git(*a: str) -> str:
    """The output of one git command."""
    r = subprocess.run(["git", *a], capture_output=True, text=True)
    return r.stdout.strip()


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def _out(*cmd: str) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def machine() -> list[str]:
    """The laptop the run was on, collected (never typed in): hostname, model, CPU, cores and threads, RAM, OS, GNOME, kernel,
    tools, and the load when the record is written."""
    cpu = next((ln.split(":", 1)[1].strip() for ln in _read("/proc/cpuinfo").splitlines() if ln.startswith("model name")), "?")
    lscpu = dict((k.strip(), v.strip()) for k, v in (ln.split(":", 1) for ln in _out("lscpu").splitlines() if ":" in ln))
    try:
        cores = int(lscpu.get("Core(s) per socket", "0")) * int(lscpu.get("Socket(s)", "1"))
    except ValueError:
        cores = 0
    mem = next((int(ln.split()[1]) for ln in _read("/proc/meminfo").splitlines() if ln.startswith("MemTotal:")), 0)
    osr = next((ln.split("=", 1)[1].strip('"') for ln in _read("/etc/os-release").splitlines()
                if ln.startswith("PRETTY_NAME=")), "?")
    model = _read("/sys/devices/virtual/dmi/id/product_name").strip() or "?"
    rclone = (_out("rclone", "version").splitlines() or ["no rclone"])[0]
    load = " / ".join(f"{x:.2f}" for x in os.getloadavg())
    return ["## Machine", "",
            "| | |", "|---|---|",
            f"| hostname | `{platform.node()}` ({model}) |",
            f"| CPU | {cpu}, {cores or '?'} cores, {os.cpu_count()} threads |",
            f"| RAM | {mem / 1024 / 1024:.1f} GiB |",
            f"| OS | {osr}, {_out('gnome-shell', '--version') or 'no GNOME Shell'}, kernel {platform.release()} |",
            f"| tools | Python {platform.python_version()}, {rclone} |",
            f"| load when written | {load} (1 / 5 / 15 min) |", ""]


def main() -> int:
    """Write the record of one suite run."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", required=True)
    ap.add_argument("--junit", required=True)
    ap.add_argument("--seconds", type=int, default=0)
    ap.add_argument("--pytest-rc", type=int, default=0)
    ap.add_argument("--real-before", type=int, default=0)
    ap.add_argument("--real-after", type=int, default=0)
    ap.add_argument("--home-before", type=int, default=0)
    ap.add_argument("--home-after", type=int, default=0)
    ap.add_argument("--out", default="docs/experiments")
    ap.add_argument("--bugs", default="docs/BUGS.md")
    a = ap.parse_args()

    root = ET.parse(a.junit).getroot()
    suites = [root] if root.tag == "testsuite" else list(root)
    total = sum(int(s.get("tests", 0)) for s in suites)
    fails = sum(int(s.get("failures", 0)) for s in suites)
    errs = sum(int(s.get("errors", 0)) for s in suites)
    skips = sum(int(s.get("skipped", 0)) for s in suites)
    passed = total - fails - errs - skips
    failed_names, per_file = [], {}
    for tc in root.iter("testcase"):
        f = tc.get("classname", "").rsplit(".", 1)[-1] or "?"
        d = per_file.setdefault(f, [0, 0])
        d[0] += 1
        if tc.find("failure") is not None or tc.find("error") is not None:
            d[1] += 1
            failed_names.append(f"{tc.get('classname')}::{tc.get('name')}")

    now = dt.datetime.now().astimezone()
    head = git("rev-parse", "--short", "HEAD")
    subject = git("log", "-1", "--format=%s")
    dirty = bool(git("status", "--porcelain"))
    prev = git("rev-parse", "--short", "HEAD~1") if git("rev-parse", "HEAD~1") else ""
    nbugs = 0
    if os.path.exists(a.bugs):
        nbugs = sum(1 for ln in open(a.bugs, encoding="utf-8") if ln.startswith("| B"))
    os.makedirs(a.out, exist_ok=True)
    path = os.path.join(a.out, f"{now:%Y-%m-%d-%H%M}-{a.name}.md")
    lines = [
        f"# Experiment {a.name}",
        "",
        f"- **Date:** {now:%Y-%m-%d}   **Time:** {now:%H:%M:%S %Z}   **Duration:** {a.seconds} s",
        f"- **Host:** {platform.node()}  {platform.platform()}  Python {platform.python_version()}",
        f"- **Commit tested:** `{head}` ({subject}){' + uncommitted changes' if dirty else ''}",
        f"- **Revert commit hash (last state before this run):** `{head}`" + (f"; its parent is `{prev}`" if prev else ""),
        "- **Mode:** all tests run on throwaway areas under `/tmp/hotswap-sandbox.*`; modes observe/dry-run/live on throwaway data only; fake Drive and local-folder rclone only",
        "",
    ] + machine() + [
        "## Counts (exact)",
        "",
        f"| tests run | passed | failed | errors | skipped |",
        f"|---|---|---|---|---|",
        f"| {total} | {passed} | {fails} | {errs} | {skips} |",
        "",
        f"pytest exit code: {a.pytest_rc}",
        "",
        "| test file | run | failed |",
        "|---|---|---|",
    ]
    for f in sorted(per_file):
        lines.append(f"| {f} | {per_file[f][0]} | {per_file[f][1]} |")
    lines += ["", "## Failures", ""]
    lines += [f"- `{n}`" for n in failed_names] or ["none"]
    lines += ["", "## Real area (/mnt/hotswap)", "",
              f"- baseline check before the run: {'unchanged' if a.real_before == 0 else 'DIFFERS'}",
              f"- baseline check after the run: {'unchanged' if a.real_after == 0 else 'DIFFERS'}",
              f"- real home (launchers, ~/.local/bin, hotswap folders) before / after the run: "
              f"{'unchanged' if a.home_before == 0 else 'DIFFERS'} / {'unchanged' if a.home_after == 0 else 'DIFFERS'}",
              "- the tests never reference the real mount; this check only runs stat/ls/findmnt/df", "",
              "## Bugs", "", f"{nbugs} bug(s) logged so far in `docs/BUGS.md` (the entries for this run are listed there).", ""]
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))
    print(f"experiment record: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
