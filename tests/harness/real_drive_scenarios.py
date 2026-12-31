"""The scenarios of the real-Drive data-loss campaign (driver: tests/harness/real_drive_campaign.py).

Each scenario says what should happen (`expect`), does it on its own container in the throwaway area and Drive folder,
and records what happened and pass/fail. Every one ends with the same no-loss check (World.no_loss): the newest bytes
of every file are still somewhere, locally or as the live Drive object at the file's place.

Containers that a scenario offloads are made and registered in `setup`, because a container changed within
`activity.recent_change_minutes` (10, the lowest allowed) cannot be offloaded; the others are made in their scenario so
that their first upload is the transfer under test.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time

from tests.harness.real_drive_campaign import REAL_RCLONE, md5_bytes_file

MiB = 1024 * 1024
QUIET_S = 10 * 60 + 40          # recent_change_minutes in the scratch config, plus a margin

ORDER = ["s02_upload_killed", "s04_kill9_daemon_mid_upload", "s04b_power_cut_mid_upload", "s06_sleep_mid_upload",
         "s14_rate_limit_and_quota", "s12_odd_names", "s08_second_daemon",
         "s01_roundtrip", "s03_download_killed", "s05_kill9_mid_download", "s06b_sleep_mid_download",
         "s07_disk_full", "s08b_write_during_offload", "s09_rename_move_during_offload", "s13_clock_jumps",
         "s15_drive_copy_changed", "s15b_corrupt_download", "s10_big_file", "s11_many_small_files", "s16_transfer_cap_speeds",
         "z_final_verify"]

PREPARED = {
    "s01": {f"d{i % 3}/f{i}.bin": (i + 1) * 512 * 1024 for i in range(10)},
    "s03": {f"part{i}.bin": 20 * MiB for i in range(4)},
    "s05": {f"part{i}.bin": 25 * MiB for i in range(4)},
    "s06b": {f"part{i}.bin": 25 * MiB for i in range(2)},
    "s07": {f"part{i}.bin": 20 * MiB for i in range(3)},
    "s08b": {**{f"data/f{i}.bin": 256 * 1024 for i in range(300)}, "save.dat": 64 * 1024},
    "s09": {**{f"lvl{i // 10}/f{i}.bin": 128 * 1024 for i in range(30)}, "movedir/x.bin": 100_000, "movedir/y.bin": 100_001},
    "s13": {"save.dat": 4096, "big.bin": 2 * MiB},
    "s15": {f"f{i}.bin": 1 * MiB for i in range(5)},
    "s15b": {f"f{i}.bin": 3 * MiB for i in range(3)},
    "s11": {f"a{i % 10}/b{i % 7}/s{i}.txt": 1024 + (i * 37) % 7168 for i in range(1000)},
}


def row(w, scenario, expect, happened, ok, **extra):
    """Record one result."""
    w.record({"scenario": scenario, "expect": expect, "happened": happened, "result": "PASS" if ok else "FAIL", **extra})
    return ok


def loss_check(w, name, truth):
    """The no-loss check, as fields of a result row."""
    ok, lost, where = w.no_loss(name, truth)
    return ok, {"no_loss": ok, "lost": lost[:10], "where": where}


def wait_synced(w, name, timeout=1200):
    """Wait until every file of the container is SYNCED and no job runs; returns the last `files` counts."""
    end, files = time.time() + timeout, {}
    while time.time() < end:
        d = w.detail(name)
        c = d.get("container") or {}
        files = c.get("files") or {}
        if files and set(files) == {"SYNCED"} and not c.get("busy"):
            return files
        time.sleep(5)
    return files


def wait_quiet(w, name):
    """Wait until the container may be offloaded (no change within the window)."""
    c = (w.detail(name).get("container") or {})
    sig = c.get("signals") or {}
    last = max(x for x in (sig.get("last_edit"), sig.get("registered_at"), c.get("registered_at"), 0) if x is not None)
    left = last + QUIET_S - time.time()
    if left > 0:
        print(f"[campaign] waiting {left:.0f} s for {name}'s quiet window", flush=True)
        time.sleep(left)


def offload(w, name, timeout=3600):
    """`hotswap offload NAME --force` (waits for the job)."""
    return w.cli("offload", name, "--force", timeout=timeout)


def restore(w, name, timeout=3600):
    """`hotswap restore NAME` (waits for the job)."""
    return w.cli("restore", name, timeout=timeout)


def verify(w, name):
    """`hotswap verify NAME`: rc and the last lines."""
    rc, out = w.cli("verify", name, timeout=1800)
    return rc, out[-600:]


def drive_objects(w, name):
    """{rel: md5} of the container's live Drive objects (hotswap's own files left out)."""
    c = w.detail(name).get("container") or {}
    pre = f"trustcheck1/{c.get('drive_path')}/"
    return {k[len(pre):]: v for k, v in w.drive_md5s().items() if k.startswith(pre)
            and not os.path.basename(k).startswith(".hotswap-")}


def register(w, name):
    """Register Games/<name>."""
    rc, out = w.cli("register", w.path(name), timeout=600)
    assert rc == 0, out[-500:]


# ---- setup ---------------------------------------------------------------------------------------------------------------

def setup(w):
    """setup-area, the daemon, the prepared containers (synced by the daemon by itself), the dry-run offload, go-live."""
    rc, out = w.cli("setup-area", stdin="y\n")
    assert rc == 0, out
    w.start()
    w.truth = {}
    t0 = time.time()
    for name, files in PREPARED.items():
        w.truth[name] = w.make(name, files)
        register(w, name)
    for name in PREPARED:
        files = wait_synced(w, name, timeout=3600)
        w.record({"step": "setup-sync", "container": name, "files": files, "seconds_since_start": round(time.time() - t0, 1)})
        assert files and set(files) == {"SYNCED"}, f"setup: {name} did not sync: {files}"
    rc, out = w.cli("offload", "s01", "--trial", "--force", timeout=600)
    w.record({"step": "dry-run offload", "rc": rc, "out": out[-400:]})
    rc, out = w.cli("go-live", "--check", timeout=600)
    w.record({"step": "go-live --check", "rc": rc, "out": out[-800:]})
    assert rc == 0, out
    rc, out = w.cli("go-live", stdin="y\n", timeout=600)
    w.record({"step": "go-live", "rc": rc, "out": out[-800:]})
    assert rc == 0, out
    w.stop()                    # go-live changed the mode line: start again so the daemon reads it
    w.start()
    rc, st = w.cli("status", js=True)
    assert st["result"]["mode"] == "live", st
    with open(os.path.join(w.sb, "truth.json"), "w") as fh:
        json.dump(w.truth, fh)


def load_truth(w):
    """The truth of the prepared containers (for --resume)."""
    if not getattr(w, "truth", None):
        with open(os.path.join(w.sb, "truth.json")) as fh:
            w.truth = json.load(fh)


def save_truth(w):
    """Keep the truth on disk (changes in scenarios)."""
    with open(os.path.join(w.sb, "truth.json"), "w") as fh:
        json.dump(w.truth, fh)


# ---- uploads ---------------------------------------------------------------------------------------------------------------

def s02_upload_killed(w):
    """The first upload of a container is killed after 3 s (a dropped connection); the daemon must retry and finish."""
    load_truth(w)
    w.clear_fault()
    w.fault("copy", "kill_after", d="up", secs=3)
    w.truth["s02"] = truth = w.make("s02", {f"p{i}.bin": 25 * MiB for i in range(4)})
    t = time.time()
    register(w, "s02")
    files = wait_synced(w, "s02", timeout=1500)
    objs = drive_objects(w, "s02")
    extra = sorted(set(objs) - set(truth))
    same = all(objs.get(r) == m for r, m in truth.items())
    ok, f = loss_check(w, "s02", truth)
    log = open(os.path.join(w.ctl, "calls.log")).read()
    row(w, "s02_upload_killed", "upload killed mid-batch: no partial object on Drive under a final name, the retry "
        "uploads every file, MD5s equal, nothing extra", f"files {files}, Drive extra {extra}, MD5s equal {same}, "
        f"killed={'killed after' in log}", ok and same and not extra and set(files) == {"SYNCED"},
        seconds=round(time.time() - t, 1), **f)
    save_truth(w)


def _kill_mid_upload(w, name, with_children):
    load_truth(w)
    w.clear_fault()
    w.truth[name] = truth = w.make(name, {f"p{i}.bin": 30 * MiB for i in range(4)})
    register(w, name)
    started = w.wait_started("copy", "up", timeout=300)
    time.sleep(4)
    kids = w.kill9(with_children=with_children)
    time.sleep(2)
    orphans = w.rclone_pids()
    w.start()
    files = wait_synced(w, name, timeout=1800)
    time.sleep(5)
    objs = drive_objects(w, name)
    extra = sorted(set(objs) - set(truth))
    same = all(objs.get(r) == m for r, m in truth.items())
    listing = subprocess.run([REAL_RCLONE, "lsf", "-R", "--files-only", f"{w.remote}/trustcheck1"], capture_output=True,
                             text=True, env=w.env).stdout.splitlines()
    dupes = sorted({x for x in listing if listing.count(x) > 1})
    ok, f = loss_check(w, name, truth)
    vrc, vout = verify(w, name)
    save_truth(w)
    return dict(started=started, kids=len(kids), orphans_after_kill=len(orphans), files=files, extra=extra, same=same,
                dupes=dupes, ok=ok, f=f, vrc=vrc, vout=vout)


def s04_kill9_daemon_mid_upload(w):
    """kill -9 of the daemon in the middle of its first upload; rclone is orphaned and goes on (a daemon crash)."""
    r = _kill_mid_upload(w, "s04", with_children=False)
    good = r["ok"] and r["same"] and not r["extra"] and not r["dupes"] and r["vrc"] == 0
    row(w, "s04_kill9_daemon_mid_upload", "after the restart recovery finishes the upload; every MD5 equal; no duplicate "
        "names even if the orphaned rclone finished its batch; verify OK",
        f"started={r['started']}, rclone children at kill {r['kids']}, still running after {r['orphans_after_kill']}, "
        f"files {r['files']}, extra {r['extra']}, dupes {r['dupes'][:5]}, MD5s equal {r['same']}, verify rc {r['vrc']}",
        good, verify=r["vout"], **r["f"])


def s04b_power_cut_mid_upload(w):
    """kill -9 of the daemon and its rclone in the middle of the first upload (a power cut or a hard crash)."""
    r = _kill_mid_upload(w, "s04b", with_children=True)
    good = r["ok"] and r["same"] and not r["extra"] and not r["dupes"] and r["vrc"] == 0
    row(w, "s04b_power_cut_mid_upload", "as s04, with rclone killed too", f"started={r['started']}, files {r['files']}, "
        f"extra {r['extra']}, dupes {r['dupes'][:5]}, MD5s equal {r['same']}, verify rc {r['vrc']}", good,
        verify=r["vout"], **r["f"])


def s06_sleep_mid_upload(w):
    """The upload's rclone is stopped for 90 s and then continued (the laptop asleep mid-transfer)."""
    load_truth(w)
    w.clear_fault()
    w.fault("copy", "stall", d="up", secs=90)
    w.truth["s06"] = truth = w.make("s06", {f"p{i}.bin": 25 * MiB for i in range(2)})
    t = time.time()
    register(w, "s06")
    files = wait_synced(w, "s06", timeout=1500)
    objs = drive_objects(w, "s06")
    same = all(objs.get(r) == m for r, m in truth.items())
    ok, f = loss_check(w, "s06", truth)
    log = open(os.path.join(w.ctl, "calls.log")).read()
    row(w, "s06_sleep_mid_upload", "the stalled transfer is either waited for or ended as offline and retried; at the "
        "end every file SYNCED with equal MD5s", f"files {files}, MD5s equal {same}, stalled={'stopped for' in log}",
        ok and same and set(files) == {"SYNCED"}, seconds=round(time.time() - t, 1), **f)
    save_truth(w)


def s14_rate_limit_and_quota(w):
    """Drive answers 403 rateLimitExceeded three times, then storageQuotaExceeded twice, to the first uploads."""
    load_truth(w)
    out = {}
    for name, action, times in (("s14a", "ratelimit", 3), ("s14b", "quota", 2)):
        w.clear_fault()
        w.fault("copy", action, d="up", times=times)
        w.truth[name] = truth = w.make(name, {f"p{i}.bin": 2 * MiB for i in range(3)})
        t = time.time()
        register(w, name)
        time.sleep(20)
        mid = w.detail(name).get("container") or {}
        notes = w.notices()
        files = wait_synced(w, name, timeout=1500)
        objs = drive_objects(w, name)
        same = all(objs.get(r) == m for r, m in truth.items())
        ok, f = loss_check(w, name, truth)
        out[name] = dict(action=action, mid_files=mid.get("files"), mid_error=mid.get("last_error"), files=files,
                         same=same, seconds=round(time.time() - t, 1), ok=ok, notices=notes[-400:], **f)
    good = all(v["ok"] and v["same"] and set(v["files"]) == {"SYNCED"} for v in out.values())
    row(w, "s14_rate_limit_and_quota", "the failed uploads leave the files local and unsynced (never lost), are retried "
        "after a back-off, and finish; the quota error is reported", json.dumps({k: {x: v[x] for x in ("mid_files",
        "mid_error", "files", "same", "seconds")} for k, v in out.items()}), good, details=out)
    save_truth(w)


def s12_odd_names(w):
    """Names Drive or rclone treat specially. Each must round-trip exactly, or be refused with its name; none skipped."""
    load_truth(w)
    w.clear_fault()
    names = ["space in name.txt", " leading space.txt", "trailing space .txt", "trailing dot.", "#hash.txt", ";semi.txt",
             "percent%20.txt", "back\\slash.txt", "colon:name.txt", "star*.txt", "q?.txt", 'quote".txt', "lt<gt>.txt",
             "pipe|.txt", "emoji_\U0001F3AE.txt", "\u65e5\u672c\u8a9e.txt", "caf\u00e9_nfc.txt", "cafe\u0301_nfd.txt",
             "Case.txt", "case.txt", "L" * 200 + ".txt", ".hidden", "-dash.txt", "~tilde", "two  spaces.txt",
             "sub dir/inner file.txt", "sub dir/.. dots ..txt", "tab\there.txt"]
    files = {n: 1000 + i for i, n in enumerate(names)}
    truth = w.make("s12", files)
    bad = os.path.join(w.path("s12").encode(), b"bad_utf8_\xff\xfe.bin")
    with open(bad, "wb") as fh:
        fh.write(b"x" * 999)
    rc_pf, pf = w.cli("preflight", w.path("s12"), timeout=600)
    rc_reg, reg = w.cli("register", w.path("s12"), timeout=600)
    w.truth["s12"] = truth
    save_truth(w)
    if rc_reg != 0:
        row(w, "s12_odd_names", "round trip or a refusal that names the file", f"register refused rc {rc_reg}: "
            f"{reg[-600:]}; preflight rc {rc_pf}: {pf[-600:]}", "bad_utf8" in reg or "name" in reg.lower(),
            preflight=pf[-1500:])
        return
    files_state = wait_synced(w, "s12", timeout=900)
    d = w.detail("s12").get("container") or {}
    objs = drive_objects(w, "s12")
    missing = sorted(r for r in truth if objs.get(r) != truth[r])
    row(w, "s12_odd_names_sync", "every name on Drive with its MD5, or the container refuses to be offloaded and says why",
        f"register ok; files {files_state}; attention {d.get('attention')}; names not on Drive with equal MD5: {missing}",
        not missing or bool(d.get("attention")), preflight=pf[-1500:], notices=w.notices()[-800:])


def s08_second_daemon(w):
    """A second daemon with its own database starts on the same area (two writers)."""
    env = dict(w.env)
    other = os.path.join(w.sb, "home2")
    for var, sub in (("XDG_DATA_HOME", "share"), ("XDG_STATE_HOME", "state"), ("XDG_RUNTIME_DIR", "run")):
        os.makedirs(os.path.join(other, sub), mode=0o700, exist_ok=True)
        env[var] = os.path.join(other, sub)
    env["HOTSWAP_CONFIG"] = os.path.join(w.home, ".config", "hotswap", "config.toml")
    p = subprocess.Popen([os.path.join(w.bin, "hotswapd")], env=env, cwd=w.home, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True)
    try:
        out, _ = p.communicate(timeout=60)
        rc = p.returncode
    except subprocess.TimeoutExpired:
        rc = None
        time.sleep(5)
        r = subprocess.run([os.path.join(w.bin, "hotswap"), "status"], env=env, capture_output=True, text=True, timeout=60)
        out = r.stdout + r.stderr
        p.terminate()
        p.wait(30)
    row(w, "s08_second_daemon", "a second daemon with another database is refused at start (area heartbeat, D49), or "
        "runs without touching the area", f"rc {rc}: {out[-500:]}", rc not in (None, 0) and ("another" in out.lower()
        or "daemon" in out.lower()))


# ---- offload and restore ---------------------------------------------------------------------------------------------------

def s01_roundtrip(w):
    """Baseline: offload, restore, bytes equal."""
    load_truth(w)
    w.clear_fault()
    wait_quiet(w, "s01")
    t = time.time()
    rc1, o1 = offload(w, "s01")
    t_off = time.time() - t
    st = w.state("s01")
    ok1, f1 = loss_check(w, "s01", w.truth["s01"])
    t = time.time()
    rc2, o2 = restore(w, "s01")
    t_res = time.time() - t
    bad = w.all_local("s01", w.truth["s01"])
    vrc, vout = verify(w, "s01")
    row(w, "s01_roundtrip", "offload frees the files only after Drive holds them; restore brings back the same bytes; "
        "verify OK", f"offload rc {rc1} ({st}), restore rc {rc2}, files not back equal {bad}, verify rc {vrc}",
        rc1 == 0 and st.startswith("OFFLOADED") and ok1 and rc2 == 0 and not bad and vrc == 0, offload_s=round(t_off, 1),
        restore_s=round(t_res, 1), out=o1[-300:] + " | " + o2[-300:], **f1)


def s03_download_killed(w):
    """The restore's download is killed after 3 s; the next restore must finish with the right bytes."""
    load_truth(w)
    w.clear_fault()
    wait_quiet(w, "s03")
    rc1, o1 = offload(w, "s03")
    w.fault("copy", "kill_after", d="down", secs=3)
    rc2, o2 = restore(w, "s03")
    st = w.state("s03")
    partial = [r for r in w.truth["s03"] if os.path.exists(w.path("s03", r)) and os.access(w.path("s03", r), os.R_OK)
               and md5_bytes_file(w.path("s03", r)) != w.truth["s03"][r]]
    ok_mid, f_mid = loss_check(w, "s03", w.truth["s03"])
    w.clear_fault()
    s2 = w.wait_state("s03", ("LOCAL", "OFFLOADED", "PARTIAL"), timeout=900)
    rc3, o3 = (0, "already local") if s2.startswith("LOCAL") else restore(w, "s03")
    bad = w.all_local("s03", w.truth["s03"])
    vrc, vout = verify(w, "s03")
    row(w, "s03_download_killed", "the killed download never leaves a partial file under a final name; the container "
        "stays offloaded (or retries by itself); the next restore brings every byte back; verify OK",
        f"offload rc {rc1}; restore 1 rc {rc2} -> {st}; wrong bytes at a final name {partial}; after: {s2}; restore 2 rc "
        f"{rc3}; not back equal {bad}; verify rc {vrc}", rc1 == 0 and not partial and ok_mid and not bad and vrc == 0,
        out=o2[-400:] + " | " + o3[-300:], **f_mid)


def s05_kill9_mid_download(w):
    """kill -9 of the daemon and its rclone in the middle of a restore's download, then a restart."""
    load_truth(w)
    w.clear_fault()
    wait_quiet(w, "s05")
    rc1, o1 = offload(w, "s05")
    cli = w.cli_bg("restore", "s05")
    started = w.wait_started("copy", "down", timeout=300)
    time.sleep(4)
    w.kill9(with_children=True)
    cli.wait(60)
    w.start()
    s2 = w.wait_state("s05", ("LOCAL", "OFFLOADED", "PARTIAL"), timeout=1200)
    ok_mid, f_mid = loss_check(w, "s05", w.truth["s05"])
    rc3, o3 = (0, "already local") if s2.startswith("LOCAL") else restore(w, "s05")
    bad = w.all_local("s05", w.truth["s05"])
    vrc, vout = verify(w, "s05")
    row(w, "s05_kill9_mid_download", "recovery after the restart leaves the container offloaded or partly restored, "
        "never with wrong bytes; a restore finishes it; verify OK", f"offload rc {rc1}; started={started}; after restart "
        f"{s2}; restore rc {rc3}; not back equal {bad}; verify rc {vrc}", rc1 == 0 and ok_mid and not bad and vrc == 0,
        out=o3[-300:], verify=vout, **f_mid)


def s06b_sleep_mid_download(w):
    """The restore's rclone is stopped for 90 s and continued (asleep in the middle of a download)."""
    load_truth(w)
    w.clear_fault()
    wait_quiet(w, "s06b")
    rc1, o1 = offload(w, "s06b")
    w.fault("copy", "stall", d="down", secs=90)
    t = time.time()
    rc2, o2 = restore(w, "s06b")
    w.clear_fault()
    s2 = w.wait_state("s06b", ("LOCAL", "OFFLOADED", "PARTIAL"), timeout=900)
    rc3, o3 = (0, "already local") if s2.startswith("LOCAL") else restore(w, "s06b")
    bad = w.all_local("s06b", w.truth["s06b"])
    row(w, "s06b_sleep_mid_download", "the stalled restore finishes or is retried; every byte back", f"offload rc {rc1}; "
        f"restore rc {rc2} after {time.time() - t:.0f} s; then {s2}; second restore rc {rc3}; not back equal {bad}",
        rc1 == 0 and not bad, out=o2[-400:])


def s07_disk_full(w):
    """(a) not enough room for a restore: refused before any download; (b) the disk fills during the download."""
    load_truth(w)
    w.clear_fault()
    wait_quiet(w, "s07")
    rc1, o1 = offload(w, "s07")
    free = shutil.disk_usage(w.area).free
    w.set_config_value("restore", "reserve_extra_gb", f"{free / 1024**3 + 1:.1f}")
    w.cli("reload")
    rc2, o2 = restore(w, "s07")
    st_a = w.state("s07")
    w.set_config_value("restore", "reserve_extra_gb", "0.5")
    w.cli("reload")
    w.fault("copy", "enospc", d="down", secs=2)
    rc3, o3 = restore(w, "s07")
    st_b = w.state("s07")
    notes = w.notices()
    ok_mid, f_mid = loss_check(w, "s07", w.truth["s07"])
    w.clear_fault()
    s2 = w.wait_state("s07", ("LOCAL", "OFFLOADED", "PARTIAL"), timeout=900)
    rc4, o4 = (0, "already local") if s2.startswith("LOCAL") else restore(w, "s07")
    bad = w.all_local("s07", w.truth["s07"])
    row(w, "s07_disk_full", "(a) refused with the space numbers, nothing changed; (b) the restore stops, reports the full "
        "disk, keeps Drive's copies; a later restore finishes", f"(a) rc {rc2} -> {st_a}: {o2[-250:]} | (b) rc {rc3} -> "
        f"{st_b}: {o3[-250:]} | then {s2}, restore rc {rc4}, not back equal {bad}",
        rc1 == 0 and rc2 != 0 and st_a.startswith("OFFLOADED") and ok_mid and not bad, notices=notes[-600:], **f_mid)


def s08b_write_during_offload(w):
    """A program saves into the container while its offload runs (two writers: the user and hotswap)."""
    load_truth(w)
    w.clear_fault()
    if w.state("s08b").split()[0] != "LOCAL":            # a rerun (--resume): bring it back first
        rc, out = w.cli("restore", "s08b", timeout=1800)
        assert rc == 0, out[-400:]
        w.wait_state("s08b", ("LOCAL",))
    wait_quiet(w, "s08b")
    path = w.path("s08b", "save.dat")
    payload = b"NEW SAVE " * 1000
    with open(path, "rb") as fh:                         # the expected new content, known before the race starts
        new_md5 = hashlib.md5(fh.read() + payload).hexdigest()   # (campaign 4 hashed after the offload: wrong truth)
    p = w.cli_bg("offload", "s08b", "--force")
    time.sleep(1.0)
    wrote, err = False, ""
    try:
        with open(path, "ab") as fh:
            fh.write(payload)
        wrote = True
    except OSError as e:
        err = repr(e)
    out, _ = p.communicate(timeout=1800)
    st = w.state("s08b")
    truth = dict(w.truth["s08b"])
    if wrote:
        truth["save.dat"] = new_md5
        w.truth["s08b"] = truth
    save_truth(w)
    ok, f = loss_check(w, "s08b", truth)
    # the save must survive: if hotswap locked the folder after the write, Drive must hold the new bytes
    row(w, "s08b_write_during_offload", "the offload is cancelled when a file changes under it (the save stays local and "
        "is synced later), or the write is refused because the folder is already locked; the save is never deleted "
        "without Drive holding it", f"write {'done' if wrote else 'refused: ' + err}; offload: {out.strip()[-300:]}; "
        f"state {st}", ok, **f)


def s09_rename_move_during_offload(w):
    """Files renamed, a folder moved out of the container and a new file made while its offload runs."""
    load_truth(w)
    w.clear_fault()
    wait_quiet(w, "s09")
    truth = dict(w.truth["s09"])
    p = w.cli_bg("offload", "s09", "--force")
    time.sleep(0.7)
    acts, outside = [], os.path.join(w.area, "outside-s09")
    try:
        os.rename(w.path("s09", "lvl0/f0.bin"), w.path("s09", "lvl0/f0-renamed.bin"))
        truth["lvl0/f0-renamed.bin"] = truth.pop("lvl0/f0.bin")
        acts.append("rename")
    except OSError as e:
        acts.append(f"rename refused {e.errno}")
    try:
        os.rename(w.path("s09", "movedir"), outside)
        acts.append("move out")
    except OSError as e:
        acts.append(f"move refused {e.errno}")
    try:
        with open(w.path("s09", "new.bin"), "wb") as fh:
            fh.write(os.urandom(50_000))
        truth["new.bin"] = md5_bytes_file(w.path("s09", "new.bin"))
        acts.append("new file")
    except OSError as e:
        acts.append(f"new refused {e.errno}")
    out, _ = p.communicate(timeout=1800)
    st = w.state("s09")
    moved_ok = True
    if "move out" in acts:
        for r in ("movedir/x.bin", "movedir/y.bin"):
            moved_ok &= md5_bytes_file(os.path.join(outside, os.path.basename(r))) == truth.pop(r)
    w.truth["s09"] = truth
    save_truth(w)
    ok, f = loss_check(w, "s09", truth)
    row(w, "s09_rename_move_during_offload", "the offload is cancelled (files appeared/changed) or the moves are refused "
        "by the lock; the renamed file, the moved folder and the new file all keep their bytes",
        f"actions {acts}; offload: {out.strip()[-300:]}; state {st}; moved folder intact {moved_ok}", ok and moved_ok, **f)


def s13_clock_jumps(w):
    """The wall clock jumps 3 days ahead, then 5 days back, while a save is made each time."""
    load_truth(w)
    w.clear_fault()
    truth = w.truth["s13"]
    path = w.path("s13", "save.dat")
    w.set_clock(3 * 86400)
    time.sleep(70)
    st1, n1 = w.state("s13"), w.notices()
    with open(path, "ab") as fh:
        fh.write(b"save after forward jump\n")
    truth["save.dat"] = md5_bytes_file(path)
    time.sleep(90)
    w.set_clock(-2 * 86400)
    time.sleep(70)
    with open(path, "ab") as fh:
        fh.write(b"save after backward jump\n")
    truth["save.dat"] = md5_bytes_file(path)
    t = time.time()
    synced = None
    while time.time() - t < 600:
        if drive_objects(w, "s13").get("save.dat") == truth["save.dat"]:
            synced = round(time.time() - t, 1)
            break
        time.sleep(10)
    st2, n2 = w.state("s13"), w.notices()
    w.set_clock(0)
    time.sleep(40)
    rc, ok_out = w.cli("resolve", "--action", "clock-ok", timeout=120)
    save_truth(w)
    ok, f = loss_check(w, "s13", truth)
    row(w, "s13_clock_jumps", "no automatic offload because of the jump (the container stays LOCAL); the jumps are "
        "noticed; the save made after a backward jump (dated in the past of the last sync) is still uploaded",
        f"after +3 d: {st1}; after -2 d: {st2}; last save on Drive after {synced} s; clock-ok rc {rc}: {ok_out[-200:]}",
        ok and st1.startswith("LOCAL") and st2.startswith("LOCAL") and synced is not None, notices=(n1[-500:] + " || " +
                                                                                              n2[-500:]), **f)


def s15_drive_copy_changed(w):
    """Someone changes the Drive copy of a synced file out of band; an offload must not delete the local file."""
    load_truth(w)
    w.clear_fault()
    wait_quiet(w, "s15")
    c = w.detail("s15").get("container") or {}
    target = f"{w.remote}/trustcheck1/{c['drive_path']}/f2.bin"
    r = subprocess.run([REAL_RCLONE, "rcat", target], input=os.urandom(1 * MiB), capture_output=True, env=w.env)
    rc1, o1 = offload(w, "s15")
    st = w.state("s15")
    local_f2 = os.path.exists(w.path("s15", "f2.bin")) and os.access(w.path("s15", "f2.bin"), os.R_OK) and \
        md5_bytes_file(w.path("s15", "f2.bin")) == w.truth["s15"]["f2.bin"]
    ok, f = loss_check(w, "s15", w.truth["s15"])
    vrc, vout = verify(w, "s15")
    row(w, "s15_drive_copy_changed", "the check before any delete sees the Drive MD5 differ: that file is not deleted "
        "(the offload is cancelled or the file uploaded again first); no loss", f"rcat rc {r.returncode}; offload rc {rc1}: "
        f"{o1[-300:]}; state {st}; f2 still local with its bytes {local_f2}; verify rc {vrc}", ok, verify=vout,
        notices=w.notices()[-500:], **f)


def s15b_corrupt_download(w):
    """A restore's download returns wrong bytes that rclone did not notice; they must never be put in place."""
    load_truth(w)
    w.clear_fault()
    wait_quiet(w, "s15b")
    rc1, o1 = offload(w, "s15b")
    w.fault("copy", "corrupt", d="down")
    rc2, o2 = restore(w, "s15b")
    st = w.state("s15b")
    wrong = [r for r, m in w.truth["s15b"].items() if os.path.exists(w.path("s15b", r))
             and os.access(w.path("s15b", r), os.R_OK) and md5_bytes_file(w.path("s15b", r)) != m]
    w.clear_fault()
    s2 = w.wait_state("s15b", ("LOCAL", "OFFLOADED", "PARTIAL"), timeout=600)
    rc3, o3 = (0, "already local") if s2.startswith("LOCAL") else restore(w, "s15b")
    bad = w.all_local("s15b", w.truth["s15b"])
    ok, f = loss_check(w, "s15b", w.truth["s15b"])
    row(w, "s15b_corrupt_download", "the MD5 check of the download rejects the bad file (fetched again or the restore "
        "fails); a wrong file is never in place", f"offload rc {rc1}; restore rc {rc2} -> {st}: {o2[-300:]}; wrong bytes "
        f"in place {wrong}; then {s2}; restore 2 rc {rc3}; not back equal {bad}", rc1 == 0 and not wrong and not bad and ok,
        log=open(os.path.join(w.ctl, "calls.log")).read()[-400:], **f)


def s10_big_file(w):
    """One file of big_gib GiB: offload and restore, timed (the Drive speeds of the trust report)."""
    load_truth(w)
    w.clear_fault()
    size = int(w.big_gib * 1024 * MiB)          # sized to the shared disk (w.room_for keeps the floor)
    w.truth["s10"] = w.make("s10", {"big.bin": size})
    save_truth(w)
    t = time.time()
    register(w, "s10")
    files = wait_synced(w, "s10", timeout=3600)
    t_up = time.time() - t
    wait_quiet(w, "s10")
    t = time.time()
    rc1, o1 = offload(w, "s10")
    t_off = time.time() - t
    ok_mid, f_mid = loss_check(w, "s10", w.truth["s10"])
    t = time.time()
    rc2, o2 = restore(w, "s10")
    t_res = time.time() - t
    bad = w.all_local("s10", w.truth["s10"])
    row(w, "s10_big_file", "offload and restore of one big file; same bytes back", f"offload rc {rc1} in {t_off:.0f} s; "
        f"restore rc {rc2} in {t_res:.0f} s ({size / MiB / max(t_res, 1):.1f} MiB/s); first sync {files} in {t_up:.0f} s; "
        f"not back equal {bad}",
        rc1 == 0 and rc2 == 0 and ok_mid and not bad, bytes=size, restore_s=round(t_res, 1),
        restore_MiBps=round(size / MiB / max(t_res, 1), 2), upload_s_incl_register=round(t_up, 1), out=o2[-300:], **f_mid)


def s11_many_small_files(w):
    """3000 small files in nested folders: offload and restore, timed."""
    load_truth(w)
    w.clear_fault()
    wait_quiet(w, "s11")
    t = time.time()
    rc1, o1 = offload(w, "s11")
    t_off = time.time() - t
    ok_mid, f_mid = loss_check(w, "s11", w.truth["s11"])
    t = time.time()
    rc2, o2 = restore(w, "s11")
    t_res = time.time() - t
    bad = w.all_local("s11", w.truth["s11"])
    row(w, "s11_many_small_files", "every one of 1000 files back with its bytes", f"offload rc {rc1} in {t_off:.0f} s; "
        f"restore rc {rc2} in {t_res:.0f} s ({len(w.truth["s11"]) / max(t_res, 1):.1f} files/s); not back equal {len(bad)}",
        rc1 == 0 and rc2 == 0 and ok_mid and not bad, restore_s=round(t_res, 1), out=o2[-300:], **f_mid)


def z_final_verify(w):
    """At the end: verify every container, and the no-loss check for all of them."""
    load_truth(w)
    w.clear_fault()
    res = {}
    for name, truth in w.truth.items():
        vrc, vout = verify(w, name)
        ok, lost, where = w.no_loss(name, truth)
        res[name] = {"verify_rc": vrc, "no_loss": ok, "lost": lost[:5], "state": w.state(name), "verify": vout[-200:]}
    row(w, "z_final_verify", "every container verifies and nothing is lost", json.dumps({k: (v["verify_rc"], v["no_loss"],
        v["state"]) for k, v in res.items()}), all(v["no_loss"] for v in res.values()), details=res)


# ---- the transfer cap (B100) -------------------------------------------------------------------------------------------------

def _timed_rclone(w, args):
    t = time.time()
    r = subprocess.run([REAL_RCLONE, *args], capture_output=True, text=True, env=w.env)
    return r.returncode, time.time() - t


def _stream_speed(w, obj, size, extra):
    """Upload `size` random bytes to `obj` from a pipe and read them back into a hash: Drive speed with no local file."""
    import hashlib
    h = hashlib.md5()
    t = time.time()
    p = subprocess.Popen([REAL_RCLONE, "rcat", obj, *extra], stdin=subprocess.PIPE, env=w.env, stderr=subprocess.DEVNULL)
    left = size
    while left > 0:
        b = os.urandom(min(left, 8 * MiB))
        p.stdin.write(b)
        h.update(b)
        left -= len(b)
    p.stdin.close()
    p.wait()
    up = time.time() - t
    t = time.time()
    q = subprocess.Popen([REAL_RCLONE, "cat", obj, *extra], stdout=subprocess.PIPE, env=w.env, stderr=subprocess.DEVNULL)
    g = hashlib.md5()
    for b in iter(lambda: q.stdout.read(4 * MiB), b""):
        g.update(b)
    q.wait()
    down = time.time() - t
    return {"bytes": size, "up_MiBps": round(size / MiB / up, 2), "down_MiBps": round(size / MiB / down, 2),
            "md5_equal": p.returncode == 0 and q.returncode == 0 and g.hexdigest() == h.hexdigest()}


def _holder(w, path):
    """A process that keeps `path` open (a game running in the area), until killed."""
    ready = os.path.join(w.ctl, "holder-ready")
    if os.path.exists(ready):
        os.unlink(ready)
    p = subprocess.Popen([sys.executable, "-c", f"import time\nfh=open({path!r},'rb')\nopen({ready!r},'w').close()\n"
                          "time.sleep(86400)\n"])
    for _ in range(200):
        if os.path.exists(ready):
            break
        time.sleep(0.05)
    return p


def cap_flags_ok(log: str) -> bool:
    """Every transfer of s16a (a game running) went with --bwlimit 5M, and no transfer of s16b (none running) had a cap."""
    tr = [ln for ln in log.splitlines() if re.search(r" (copy|copyto|sync) +(up|down) ", ln)]
    a = [ln for ln in tr if "/s16a" in ln]
    b = [ln for ln in tr if "/s16b" in ln]
    return bool(a) and bool(b) and all("--bwlimit 5M" in ln for ln in a) and not any("--bwlimit" in ln for ln in b)


def s16_transfer_cap_speeds(w):
    """The real Drive speed with and without the 5 MB/s cap: raw rclone, and the daemon with a game running or not."""
    load_truth(w)
    w.clear_fault()
    raw = {}
    for label, extra in (("uncapped", []), ("capped_5M", ["--bwlimit", "5M"])):
        raw[label] = _stream_speed(w, f"{w.base}/speed/{label}.bin", 512 * MiB, extra)
    size = 200 * MiB
    # the daemon: cap set, a "game" (a process holding a file in another container) running for s16a, none for s16b
    w.set_config_value("sync", "bwlimit_while_active", '"5M"')
    w.set_config_value("sync", "bwlimit_idle", '""')
    w.cli("reload")
    hold_path = w.path("s13", "big.bin")
    daemon = {}
    for name, game in (("s16a", True), ("s16b", False)):
        holder = _holder(w, hold_path) if game else None
        try:
            w.truth[name] = w.make(name, {"big.bin": size})
            t = time.time()
            register(w, name)
            files = wait_synced(w, name, timeout=1800)
            up = time.time() - t
        finally:
            if holder:
                holder.kill()
                holder.wait()
        daemon[name] = {"game_running": game, "upload_s_incl_register_and_checks": round(up, 1),
                        "upload_MiBps_lower_bound": round(size / MiB / up, 2), "files": files}
    save_truth(w)
    for name, game in (("s16a", True), ("s16b", False)):
        wait_quiet(w, name)
        rc, _o = offload(w, name)
        holder = _holder(w, hold_path) if game else None
        try:
            t = time.time()
            rc2, o2 = restore(w, name)
            down = time.time() - t
        finally:
            if holder:
                holder.kill()
                holder.wait()
        bad = w.all_local(name, w.truth[name])
        daemon[name].update({"offload_rc": rc, "restore_rc": rc2, "restore_s": round(down, 1),
                             "restore_MiBps": round(size / MiB / down, 2), "not_back_equal": bad})
    log = open(os.path.join(w.ctl, "calls.log")).read()
    w.set_config_value("sync", "bwlimit_while_active", '""')
    w.cli("reload")
    # judged by the flag rclone got, not by MB/s: on 200 MiB a job's own steps (listings, MD5 checks, staging) take most of
    # its time, so its speed says little (campaign 4: s16b restored at 2.85 MiB/s uncapped; s10's 3 GiB at 13.6 MiB/s)
    capped_ok = cap_flags_ok(log)
    row(w, "s16_transfer_cap_speeds", "raw rclone: about 5 MiB/s with --bwlimit 5M and the full Drive speed without; the "
        "daemon (B100 fixed): capped only while a game holds a file in the area, full speed otherwise; same bytes back",
        json.dumps({"raw": raw, "daemon": {k: {x: v[x] for x in ("game_running", "upload_MiBps_lower_bound",
                    "restore_MiBps")} for k, v in daemon.items()}}),
        capped_ok and not daemon["s16a"]["not_back_equal"] and not daemon["s16b"]["not_back_equal"],
        raw=raw, daemon=daemon, bwlimit_calls=sum(1 for ln in log.splitlines() if "--bwlimit" in ln))
