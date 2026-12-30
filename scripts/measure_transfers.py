#!/usr/bin/env python3
"""Measure `[sync] transfers`: the same 200 files of 50 KB, uploaded and verified at 4, 8 and 16 transfers, and as one
tar.zst for comparison. Measurement only: nothing here is a feature.

    scripts/measure_transfers.py gdrive:HotSwap-TEST-YYYYMMDD-HHMMSS --out result.json
    scripts/measure_transfers.py --local --out result.json          # against a folder in the sandbox, no network

Each run is a throwaway daemon on a sandbox area that talks to its own sub-folder of the test folder through the
daemon's own remote (`build_remote`) and sync engine, with every other setting at its default. It refuses any other
Drive folder, stops at the first sign of throttling or a failed file, and counts the bytes it moves (limit 60 MB).
Remove the Drive folder afterwards with scripts/real_drive_cleanup.py.
"""
import argparse
import json
import os
import pwd
import re
import subprocess
import sys
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

FILES, SIZE, SWEEP = 200, 50 * 1024, (4, 8, 16)
BUDGET = 60_000_000
THROTTLE = re.compile(r"rate ?limit|userRateLimitExceeded|Error 403|Error 429|too many requests|low level retry", re.I)


class Stop(Exception):
    """The measurement must not go on."""
    pass


def sandbox_home() -> str:
    """HOME and XDG_* inside one test sandbox. Only rclone's own config (the Drive login) is used from the real home,
    by path: rclone reads it (and stores a refreshed token in it, as the daemon's rclone does)."""
    os.environ.setdefault("RCLONE_CONFIG", os.path.join(pwd.getpwuid(os.getuid()).pw_dir, ".config", "rclone", "rclone.conf"))
    os.environ.pop("HOTSWAP_REMOTE_BASE", None)
    from tests.conftest import sandbox_root
    sb = sandbox_root()
    for var, sub in (("HOME", "home"), ("XDG_DATA_HOME", "xdg/data"), ("XDG_CONFIG_HOME", "xdg/config"),
                     ("XDG_STATE_HOME", "xdg/state"), ("XDG_CACHE_HOME", "xdg/cache"), ("XDG_RUNTIME_DIR", "xdg/run")):
        os.environ[var] = os.path.join(sb, sub)
        os.makedirs(os.environ[var], mode=0o700, exist_ok=True)
    return sb


def watch_log(path: str) -> list:
    """Lines of an rclone log that show rate limiting or retries."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            # a listing of a folder that nothing has been uploaded to yet is logged as an ERROR and is expected
            return [ln.strip()[:200] for ln in fh
                    if THROTTLE.search(ln) or (" ERROR " in ln and "directory not found" not in ln)]
    except FileNotFoundError:
        return []


class Run:
    """One measurement session against a throwaway folder, with a byte budget."""
    def __init__(self, base: str, sb: str, out: dict):
        self.base, self.sb, self.out, self.moved = base, sb, out, 0

    def spend(self, nbytes: int) -> None:
        """Count bytes against the budget before moving them."""
        if self.moved + nbytes > BUDGET:
            raise Stop(f"the next step would pass the {BUDGET} byte budget ({self.moved} already moved)")
        self.moved += nbytes
        self.out["bytes_moved"] = self.moved

    def remote(self, cfg, paths, sub: str):
        """An rclone remote for a subfolder of the test folder."""
        from hotswap.daemon import build_remote
        r = build_remote(cfg.with_changes(area={"drive_remote": f"{self.base}/{sub}"}), paths)
        log = os.path.join(self.sb, f"rclone-{sub}.log")
        r.extra = ["-vv", "--log-file", log]                 # observation only: what rclone retried and why
        return r, log

    def sweep(self, transfers: int, payload: dict, rid: str) -> dict:
        """Time upload and download at one `transfers` setting."""
        from tests.harness.env import Env
        e = Env(name=f"m{transfers}", cfg={"sync": {"transfers": transfers}})
        rem, log = self.remote(e.cfg, e.paths, f"t{transfers}-{rid}")
        e.fd = rem
        e.restart()
        e.start()
        assert not e.svc.ctx.dry_run and e.svc.ctx.remote is rem
        e.add_collection("Games")
        c = e.make("Games", "sweep", payload, sync=False)
        self.spend(sum(map(len, payload.values())))
        calls = []
        for name in ("upload_many", "lsjson"):
            def timed(*a, _f=getattr(rem, name), _n=name, **kw):
                t = time.monotonic()
                try:
                    return _f(*a, **kw)
                finally:
                    calls.append((_n, round(time.monotonic() - t, 2)))
            setattr(rem, name, timed)
        t = time.monotonic()
        e.sync(c["id"])
        secs = time.monotonic() - t
        states = e.files(c["id"])
        synced = sum(states.get(rel) == "SYNCED" for rel in payload)
        trouble = watch_log(log)
        e.svc.close()
        row = {"transfers": transfers, "remote_transfers": rem.transfers, "files": len(payload), "synced_files": synced,
               "seconds": round(secs, 1), "files_per_second": round(len(payload) / secs, 2),
               "upload_call_s": [s for n, s in calls if n == "upload_many"],
               "listing_s": [s for n, s in calls if n == "lsjson"], "trouble_lines": len(trouble), "trouble": trouble[:5],
               "tpslimit": rem.tpslimit, "bwlimit": rem.bwlimit, "checkers": rem.checkers}
        self.out["sweep"].append(row)
        print(json.dumps(row), flush=True)
        if trouble:
            raise Stop(f"rclone reported errors or throttling at transfers={transfers}")
        if synced < len(payload):
            raise Stop(f"only {synced} of {len(payload)} files were verified at transfers={transfers}")
        return row

    def tarball(self, payload: dict, rid: str) -> None:
        """Time the same data as one tar file."""
        from hotswap.util import md5_file
        from tests.harness.env import Env
        e = Env(name="mtar")
        rem, log = self.remote(e.cfg, e.paths, f"tar-{rid}")
        work = os.path.join(e.root, "tar")
        src, down, unpacked = (os.path.join(work, d) for d in ("src", "down", "unpacked"))
        for d in (src, down, unpacked):
            os.makedirs(d)
        for rel, data in payload.items():
            with open(os.path.join(src, rel), "wb") as fh:
                fh.write(data)
        hashes = {rel: md5_file(os.path.join(src, rel)) for rel in payload}
        arc, back = os.path.join(work, "pack.tar.zst"), os.path.join(down, "pack.tar.zst")
        row: dict = {"files": len(payload)}

        def step(name, fn):
            t = time.monotonic()
            got = fn()
            row[name + "_s"] = round(time.monotonic() - t, 2)
            return got

        step("pack", lambda: subprocess.run(["tar", "--zstd", "-cf", arc, "-C", src, "."], check=True))
        size, md5 = os.path.getsize(arc), md5_file(arc)
        row["archive_bytes"] = size
        self.spend(size)
        step("upload", lambda: rem.upload(arc, "pack.tar.zst"))
        ent = step("verify_upload", lambda: rem.stat("pack.tar.zst"))
        if ent is None or (ent.size, ent.md5) != (size, md5):
            raise Stop("the uploaded archive does not match")
        self.spend(size)
        step("download", lambda: rem.download("pack.tar.zst", back))
        if step("md5", lambda: md5_file(back)) != md5:
            raise Stop("the downloaded archive does not match")
        step("unpack", lambda: subprocess.run(["tar", "--zstd", "-xf", back, "-C", unpacked], check=True))
        bad = step("hash_files", lambda: [r for r, h in hashes.items() if md5_file(os.path.join(unpacked, r)) != h])
        if bad or len(os.listdir(unpacked)) != len(hashes):
            raise Stop(f"unpacked files differ: {bad[:5]}")
        trouble = watch_log(log)
        row.update(verified_files=len(hashes), trouble_lines=len(trouble), trouble=trouble[:5],
                   upload_and_verify_s=round(row["pack_s"] + row["upload_s"] + row["verify_upload_s"], 2),
                   download_and_verify_s=round(row["download_s"] + row["md5_s"] + row["unpack_s"] + row["hash_files_s"], 2))
        e.svc.close()
        self.out["tar"] = row
        print(json.dumps(row), flush=True)
        if trouble:
            raise Stop("rclone reported errors or throttling during the archive run")


def main(argv: list[str]) -> int:
    """Command line of the measurement."""
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("base", nargs="?", help="<remote>:HotSwap-TEST-YYYYMMDD-HHMMSS")
    ap.add_argument("--local", action="store_true", help="use a folder in the sandbox instead of Drive")
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    if a.local == bool(a.base) or (a.base and not re.fullmatch(r"[A-Za-z0-9_.-]+:HotSwap-TEST-\d{8}-\d{6}", a.base)):
        ap.error("give either --local or <remote>:HotSwap-TEST-YYYYMMDD-HHMMSS")
    out_path = os.path.abspath(a.out)
    sb = sandbox_home()
    from tests.harness import sandbox
    base = os.path.join(sb, "local-remote") if a.local else a.base
    out = {"base": "local folder" if a.local else a.base, "started": time.strftime("%Y-%m-%d %H:%M:%S"),
           "file_bytes": SIZE, "sweep": [], "stopped": None}
    rid = os.urandom(3).hex()
    payload = {f"f{i:03d}.bin": os.urandom(SIZE) for i in range(FILES)}
    run = Run(base, sb, out)
    try:
        for n in SWEEP:
            run.sweep(n, payload, rid)
        run.tarball(payload, rid)
    except Exception as e:                                   # report what was measured, whatever ended the sweep
        out["stopped"] = f"{type(e).__name__}: {e}"[:500]
        print("STOPPED:", out["stopped"], file=sys.stderr)
    finally:
        with open(out_path, "w") as fh:
            json.dump(out, fh, indent=2)
        ok, why = sandbox.remove(sb)                         # only if provably ours: marker, owner, findmnt
        print(f"sandbox {sb} {'removed' if ok else 'NOT removed: ' + why}", file=sys.stderr)
    return 1 if out["stopped"] else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
