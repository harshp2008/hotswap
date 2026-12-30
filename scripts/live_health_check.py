#!/usr/bin/env python3
"""A read-only health check of a live hotswap install: does what hotswap reports match the files?

    python3 scripts/live_health_check.py [--sample 4] [--max-download-mb 700] [--remote gdrive:HotSwap]

For every container that `hotswap --json list` reports, it compares three things that hotswap did not compute in this run:

1. the Drive manifest of the container (`.hotswap-manifest.json`, read with `rclone cat`) against the live Drive listing
   (`rclone lsjson -R --hash`): every file of the manifest must be on Drive with the same size and MD5, and nothing else;
2. for a LOCAL container: the MD5 of every local file against the manifest (the local bytes are what Drive holds);
3. for an OFFLOADED or PARTIAL container: a sample of its files is downloaded with `rclone cat` into memory and hashed, so
   the bytes are proven to come back, not only Drive's claim about them (up to --sample files, each at most
   --max-download-mb).

Nothing is written anywhere: no file, no database, no Drive object, no daemon state (the only daemon call is `list`).
A locked (offloaded) folder is not opened. Exit 0 when everything matches, 1 otherwise.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time


def sh(args, **kw):
    """Run a command, return CompletedProcess (bytes)."""
    return subprocess.run(args, capture_output=True, **kw)


def md5_file(path: str) -> str:
    """MD5 of a local file."""
    h = hashlib.md5()
    with open(path, "rb") as fh:
        for b in iter(lambda: fh.read(4 << 20), b""):
            h.update(b)
    return h.hexdigest()


def md5_remote(obj: str) -> tuple[str, float]:
    """MD5 of a Drive object streamed through `rclone cat`, and the seconds it took."""
    t = time.time()
    p = subprocess.Popen(["rclone", "cat", obj], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    h = hashlib.md5()
    for b in iter(lambda: p.stdout.read(4 << 20), b""):
        h.update(b)
    p.wait()
    if p.returncode != 0:
        return f"rclone cat failed ({p.returncode})", time.time() - t
    return h.hexdigest(), time.time() - t


def check(c: dict, area_remote: str, sample: int, max_mb: float) -> dict:
    """Check one container; returns a result dict."""
    base = f"{area_remote}/{c['drive_path']}"
    res = {"name": c["name"], "state": c["state"], "files": c["files"], "problems": []}
    r = sh(["rclone", "cat", f"{base}/.hotswap-manifest.json"])
    if r.returncode != 0:
        res["problems"].append("no manifest on Drive")
        return res
    man = json.loads(r.stdout)
    mfiles = {f["path"]: f for f in man.get("files", []) if f.get("type") == "file"}
    r = sh(["rclone", "lsjson", "-R", "--hash", "--files-only", base])
    live = {j["Path"]: j for j in json.loads(r.stdout or b"[]")}
    res["manifest_files"], res["drive_objects"] = len(mfiles), len(live)
    for rel, f in mfiles.items():
        j = live.get(rel)
        if j is None:
            res["problems"].append(f"in the manifest, not on Drive: {rel}")
        elif (j.get("Hashes") or {}).get("md5") != f["md5"] or int(j["Size"]) != int(f["size"]):
            res["problems"].append(f"Drive MD5/size differs from the manifest: {rel}")
    extra = [p for p in live if p not in mfiles and not os.path.basename(p).startswith(".hotswap-manifest")]
    if extra:
        res["problems"].append(f"on Drive, not in the manifest: {extra[:5]}")
    if c["state"] == "LOCAL" and not c.get("locked"):
        n = bad = 0
        for rel, f in mfiles.items():
            p = os.path.join(c["path"], rel)
            n += 1
            if not os.path.isfile(p) or md5_file(p) != f["md5"]:
                bad += 1
                res["problems"].append(f"local file differs from the manifest: {rel}")
        res["local_hashed"] = n
        res["local_differs"] = bad
    else:
        cand = sorted((f for f in mfiles.values() if f["size"] <= max_mb * 1e6), key=lambda f: -f["size"])
        picks = cand[:1] + sorted(cand[1:], key=lambda f: f["size"])[: max(0, sample - 1)]
        res["downloaded"] = []
        for f in picks:
            got, secs = md5_remote(f"{base}/{f['path']}")
            ok = got == f["md5"]
            res["downloaded"].append({"path": f["path"], "bytes": f["size"], "seconds": round(secs, 1),
                                      "MBps": round(f["size"] / 1e6 / max(secs, 0.01), 1), "md5_equal": ok})
            if not ok:
                res["problems"].append(f"downloaded bytes differ from the manifest: {f['path']} ({got})")
    return res


def main(argv=None) -> int:
    """Check every container of the live install."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", type=int, default=4)
    ap.add_argument("--max-download-mb", type=float, default=700)
    ap.add_argument("--remote", default="gdrive:HotSwap")
    ap.add_argument("--area-id", default="hotswap1")
    a = ap.parse_args(argv)
    r = sh(["hotswap", "--json", "list"])
    cs = json.loads(r.stdout)["result"]["containers"]
    out = [check(c, f"{a.remote}/{a.area_id}", a.sample, a.max_download_mb) for c in cs]
    print(json.dumps(out, indent=1))
    return 0 if all(not x["problems"] for x in out) else 1


if __name__ == "__main__":
    sys.exit(main())
