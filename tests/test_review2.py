"""Second independent review (branch review2): attacks on the phase 6b paths (batched verify-before-delete, offline
detection, go-live) and on the phase 5b hooks. Each test names the invariant it attacks; the regression tests for the
bugs found here are marked with their B number (docs/BUGS.md).

Everything runs on throwaway areas under the sandbox with the fake Drive, a throwaway HOME / XDG_* (conftest.py), and
real child processes where a script is executed.
"""
import os
import random
import resource
import time

import pytest

from hotswap import faults
from hotswap.errors import HotswapError
from tests.harness.env import Env


def code(fn, *a, **k):
    try:
        fn(*a, **k)
    except HotswapError as x:
        return x.code
    return None


def read(p):
    with open(p, "rb") as fh:
        return fh.read()


def write(p, data: bytes):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as fh:
        fh.write(data)


@pytest.fixture
def e():
    env = Env(name="rv2")
    env.start()
    env.add_collection("Games")
    yield env
    faults.set_hook(None)


def drive_has(e, cid, rel) -> bool:
    c = e.svc.ctx.row(cid)
    return any(x.path == rel for x in e.svc.ctx.store.lsjson(c["drive_path"], recursive=True) if not x.is_dir)


# ---- B32: an error in the middle of a delete batch ------------------------------------------------------------------------

def _fail_at(name: str, n: int, exc: Exception):
    seen = {"n": 0}

    def hook(point):
        if point == name:
            seen["n"] += 1
            if seen["n"] == n:
                raise exc
    return hook


@pytest.mark.parametrize("exc", [OSError(5, "Input/output error"), FileNotFoundError(2, "No such file or directory")])
def test_b32_error_mid_batch_never_marks_an_unlinked_file_synced(e, exc):
    """Invariant: a row says SYNCED only while the local file exists. Attack: the first file of a delete batch is
    unlinked, then an OSError (a read error, or the next file vanishing between its lstat and its open) escapes
    `_one` for the second file. Before the fix the abort put EVICTING back to SYNCED for EVERY pending row, so the
    unlinked file became SYNCED-but-absent; the next scan called that a user deletion and, after the grace period,
    moved its Drive copy out of the live path (history)."""
    files = {f"f{i:02d}.bin": 2000 + i for i in range(12)}      # 12 files: one loss stays under the mass-delete guard
    c = e.make("Games", "g1", files)
    faults.set_hook(_fail_at("evict.before_unlink", 2, exc))
    try:
        e.offload("g1")
    finally:
        faults.set_hook(None)
    st = e.files("g1")
    for rel in files:
        with _window(c["path"]):
            present = os.path.lexists(os.path.join(c["path"], rel))
        if not present:
            assert st[rel] == "EVICTED", f"{rel} was unlinked but its row says {st[rel]}"
    assert any(v == "EVICTED" for v in st.values()), st
    # the next scans and the user-delete propagation must not treat the offloaded file as a user deletion
    e.svc.handle("scan", {})
    e.clock.advance(seconds=(e.svc.cfg.sync.delete_grace_hours + 1) * 3600)
    e.svc.tick(force_scan=True)
    e.svc.sync.propagate_user_deletes()
    for rel, s in e.files("g1").items():
        assert s != "USER_DELETED", (rel, e.files("g1"))
        assert drive_has(e, c["id"], rel), f"{rel}: its Drive copy left the live path"
    # and the container comes back whole
    e.restore("g1")
    with _window(c["path"]):
        assert sorted(os.listdir(c["path"])) == sorted([".hotswap-id", *files])
        for rel in files:
            assert os.path.getsize(os.path.join(c["path"], rel)) == files[rel]


def test_b32_error_after_an_unlink_counts_the_file_as_offloaded(e):
    """The error comes after the unlink of the first file (inside `_one`): that file is gone and Drive holds the
    verified copy, so it is EVICTED, never SYNCED."""
    files = {f"f{i:02d}.bin": 2000 + i for i in range(6)}
    e.make("Games", "g1", files)
    faults.set_hook(_fail_at("evict.after_unlink", 1, OSError(5, "Input/output error")))
    try:
        e.offload("g1")
    finally:
        faults.set_hook(None)
    st = {k: v for k, v in e.files("g1").items() if k in files}
    assert "SYNCED" not in st.values() or all(
        v != "SYNCED" or os.path.lexists(os.path.join(e.container("g1")["path"], k)) for k, v in st.items()), st
    assert list(st.values()).count("EVICTED") >= 1, st


def test_b32_abort_outside_a_file_leaves_the_gone_files_to_recovery(e, monkeypatch):
    """The commit of a delete batch itself fails (after its unlinks). The abort must not call the unlinked files
    SYNCED: they stay EVICTING with an open transaction, and crash recovery marks them EVICTED against Drive."""
    files = {f"f{i:02d}.bin": 2000 + i for i in range(6)}
    c = e.make("Games", "g1", files)
    real = e.svc.ctx.journal.mark_done
    calls = {"n": 0}

    def boom(tid, rels):
        calls["n"] += 1
        if rels:
            raise RuntimeError("database went away")
        return real(tid, rels)
    monkeypatch.setattr(e.svc.ctx.journal, "mark_done", boom)
    e.offload("g1")
    monkeypatch.setattr(e.svc.ctx.journal, "mark_done", real)
    st = e.files("g1")
    with _window(c["path"]):
        gone = [r for r in files if not os.path.lexists(os.path.join(c["path"], r))]
    assert gone, "the batch should have unlinked files before the commit failed"
    for r in gone:
        assert st[r] != "SYNCED", (r, st)
    e.restart()
    e.start()
    st = e.files("g1")
    for r in gone:
        assert st[r] == "EVICTED", (r, st)
    e.svc.handle("scan", {})
    assert "USER_DELETED" not in e.files("g1").values()
    e.restore("g1")
    with _window(c["path"]):
        for rel in files:
            assert os.path.getsize(os.path.join(c["path"], rel)) == files[rel]


def test_b32_unreadable_file_at_verification_stays_and_the_others_go(e, monkeypatch):
    """A read error on one file while everything is verified must not fail the whole offload: that file stays
    (SYNCED, untouched) and the others are offloaded."""
    import hotswap.offload as off
    files = {f"f{i:02d}.bin": 2000 + i for i in range(5)}
    c = e.make("Games", "g1", files)
    real = off.md5_at

    def md5_at(dfd, name, *a, **k):
        if name == "f02.bin":
            raise PermissionError(13, "Permission denied")
        return real(dfd, name, *a, **k)
    monkeypatch.setattr(off, "md5_at", md5_at)
    r = e.offload("g1")
    assert r["result"]["files"] == 4 and [x[0] for x in r["result"]["cancelled"]] == ["f02.bin"], r
    st = e.files("g1")
    assert st["f02.bin"] == "SYNCED" and [st[k] for k in files if k != "f02.bin"] == ["EVICTED"] * 4, st
    with _window(c["path"]):
        assert read(os.path.join(c["path"], "f02.bin"))


# ---- B33: entries the walk cannot represent were hidden inside the lock ----------------------------------------------------

def _make_bad_name(root):
    write(os.path.join(root, "notes\tfrom the web.txt"), b"only copy of this text")
    return ["notes\tfrom the web.txt"]


def _make_unreadable_dir(root):
    write(os.path.join(root, "saves", "slot1.sav"), b"only copy of this save")
    os.chmod(os.path.join(root, "saves"), 0)
    return ["saves"]


def _make_too_deep(root):
    from hotswap.scan import MAX_DEPTH
    rel = "/".join(["d"] * (MAX_DEPTH + 1))
    write(os.path.join(root, rel, "deep.txt"), b"only copy, too deep to sync")
    return [rel]


@pytest.mark.parametrize("make", [_make_bad_name, _make_unreadable_dir, _make_too_deep], ids=["bad_name", "unreadable_dir", "too_deep"])
@pytest.mark.parametrize("when", ["before_offload", "during_offboard"])
def test_b33_offload_never_locks_in_an_entry_that_cannot_be_synced(e, make, when, monkeypatch):
    """Invariant: a container is locked and called offloaded only when everything in it is known and on Drive (B19).
    Attack: an entry the walk cannot represent - a name with a control character (B24: Drive cannot keep it), a
    folder the daemon cannot read, a file deeper than MAX_DEPTH - appears after registration, either before the
    offload or while offboard.sh runs (between the last scan and the lock). The scan skips such entries (only a
    notice), so before the fix the offload locked the container with the only copy hidden inside, the container
    showed OFFLOADED, and nothing would ever sync it."""
    c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 2500})
    made = []
    if when == "before_offload":
        made = make(c["path"])
    else:
        real = e.svc.ctx.hooks.offboard

        def offboard(cid, reason):
            made.extend(make(c["path"]))
            return real(cid, reason)
        monkeypatch.setattr(e.svc.ctx.hooks, "offboard", offboard)
    try:
        e.offload("g1")
        cont = e.container("g1")
        assert cont["state"] == "LOCAL" and not cont["locked"], cont
        assert os.lstat(c["path"]).st_mode & 0o777 != 0, "the container was left locked"
        assert {k: v for k, v in e.files("g1").items() if k != ".hotswap-id"} == {"a.bin": "SYNCED", "b.bin": "SYNCED"}
    finally:
        for m in made:
            p = os.path.join(c["path"], m)
            if os.path.isdir(p):
                os.chmod(p, 0o755)
    assert os.path.lexists(os.path.join(c["path"], made[0]))


# ---- B34: the hook time limit and the hook output ---------------------------------------------------------------------------

@pytest.fixture
def hk():
    env = Env(name="rv2h", cfg={"hooks": {"timeout_s": 2}})
    env.start()
    env.add_collection("Games")
    c = env.make("Games", "g1", {"a.bin": 1000})
    yield env, env.svc.ctx.row(c["id"])


def _script(env, c, event, text):
    d = env.svc.ctx.hooks.dir_for(c["id"])
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, f"{event}.sh")
    with open(p, "w") as fh:
        fh.write(text)
    os.chmod(p, 0o700)
    env.svc.handle("hook", {"op": "approve", "container": c["id"]})
    return p


def _kill_pidfile(path):
    import signal
    try:
        pid = int(open(path).read().strip())
        os.kill(pid, signal.SIGKILL)
    except (OSError, ValueError):
        pass


def test_b34_time_limit_holds_when_a_child_leaves_the_process_group(hk):
    """Invariant: a hook never runs longer than hooks.timeout_s (it runs inside offloads and on the worker thread).
    Attack: the script starts a child in its own session (`setsid`, as anything that daemonizes does) that keeps the
    output pipe open. The killpg at the time limit cannot reach it, and the second `communicate()` had no time limit,
    so the worker waited for that child for ever (here 60 s): no job, offload or restore ran meanwhile."""
    env, c = hk
    pidfile = os.path.join(env.root, "child.pid")
    _script(env, c, "onboard", f"#!/usr/bin/env bash\nsetsid bash -c 'echo $$ > {pidfile}; exec sleep 60' &\necho started\nsleep 30\n")
    t = time.monotonic()
    try:
        res = env.svc.ctx.hooks.run(c, "onboard", "reconcile")
    finally:
        took = time.monotonic() - t
        _kill_pidfile(pidfile)
    assert took < 10, f"the hook ran {took:.1f} s with a 2 s time limit"
    assert res["timed_out"] and res["rc"] == -9 and "started" in res["output"]


def test_b34_a_script_that_exits_is_not_held_by_its_background_child(hk):
    """The script itself exits 0 at once, a background child (same process group) keeps the pipe open. The run must
    end soon after the script (not at the time limit), report the script's own exit code, and leave no child behind."""
    env, c = hk
    env.svc.ctx.set_config(env.svc.cfg.with_changes(hooks={"timeout_s": 20}))
    pidfile = os.path.join(env.root, "bg.pid")
    _script(env, c, "onboard", f"#!/usr/bin/env bash\nbash -c 'echo $$ > {pidfile}; exec sleep 60' &\necho ok\nexit 0\n")
    t = time.monotonic()
    try:
        res = env.svc.ctx.hooks.run(c, "onboard", "reconcile")
        took = time.monotonic() - t
        time.sleep(0.3)
        pid = int(open(pidfile).read().strip())
        alive = os.path.exists(f"/proc/{pid}") and open(f"/proc/{pid}/stat").read().split()[2] != "Z"
    finally:
        _kill_pidfile(pidfile)
    assert took < 8, f"waited {took:.1f} s for a background child"
    assert res["rc"] == 0 and not res["timed_out"] and "ok" in res["output"], res
    assert not alive, "the background child of the hook is still running"


def test_b34_hook_output_is_bounded_in_memory(hk):
    """A script that prints a lot (a debug `cat` of a big file, `yes`) must not be held in the daemon's memory: only
    the last MAX_OUTPUT bytes are ever kept. Before the fix `communicate()` collected everything (100 MB here; `yes`
    for the 60 s default limit is many GB, enough to get the daemon killed by the OOM killer)."""
    import tracemalloc
    env, c = hk
    env.svc.ctx.set_config(env.svc.cfg.with_changes(hooks={"timeout_s": 30}))
    _script(env, c, "onboard", "#!/usr/bin/env bash\nhead -c 100000000 /dev/zero | tr '\\0' x\necho; echo the-end\n")
    tracemalloc.start()
    try:
        res = env.svc.ctx.hooks.run(c, "onboard", "reconcile")
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert res["rc"] == 0 and res["output"].rstrip().endswith("the-end"), res["output"][-100:]
    assert peak < 20 * (1 << 20), f"the daemon held {peak >> 20} MB of hook output"
    runs = env.svc.handle("hook", {"op": "log", "container": c["id"]})["runs"]
    assert len(runs[0]["output"]) <= 8192


class _window:
    """Look inside a possibly locked container from the test (as the daemon's own window does)."""

    def __init__(self, path):
        self.path = path
        self.mode = None

    def __enter__(self):
        self.mode = os.lstat(self.path).st_mode & 0o7777
        if self.mode == 0:
            os.chmod(self.path, 0o700)
        return self

    def __exit__(self, *a):
        if self.mode == 0:
            os.chmod(self.path, 0)
        return False


# ---- seeded random attack on verify-before-delete ------------------------------------------------------------------------------
# Every seed: a container with random odd names (spaces, leading dashes, '#', ';', unicode in both normal forms but never
# both in one folder, very long names, deep paths, empty files, symlinks, empty folders), one random disturbance at a
# random point of the offload (an edit that keeps size AND mtime so only a re-hash can see it, an ordinary edit, a
# deletion, a replacement by another file, a read error), sometimes a daemon restart (recovery), then a full restore.
# Checked against a model after the offload, after the restart and after the restore. Replay: HOTSWAP_RV2_SEED=<n>.

import hashlib
import unicodedata

RV2_POINTS = ["evict.after_lock", "evict.after_evicting_marks", "evict.after_verify_all", "evict.before_unlink",
              "evict.after_unlink", "evict.after_batch_done"]
RV2_SEEDS = [int(os.environ["HOTSWAP_RV2_SEED"])] if os.environ.get("HOTSWAP_RV2_SEED") else \
    list(range(int(os.environ.get("HOTSWAP_RV2_BASE", 3000)), int(os.environ.get("HOTSWAP_RV2_BASE", 3000)) +
               int(os.environ.get("HOTSWAP_RV2_SEEDS", 40))))


def _rand_name(rnd: random.Random) -> str:
    parts = ["a", "Z", "save", "data", "tex", "é", "ü", "日本", "ß", "ﬁ", "Ω", "😀", " ", "-", "#", ";", "'", '"', "$",
             "%", "&", "(", ")", "[", "]", "{", "}", "+", "=", ",", "@", "!", "~", "`", "^", ".", "_", "\\", "*", "?",
             ":", "|", "<", ">", "／"]
    n = "".join(rnd.choice(parts) for _ in range(rnd.randint(1, 8)))
    if rnd.random() < 0.1:
        n = n + "x" * rnd.randint(100, 200)                # long names (under 255 bytes)
    if rnd.random() < 0.3:
        n = unicodedata.normalize(rnd.choice(["NFC", "NFD"]), n)
    n = n.encode("utf-8")[:240].decode("utf-8", "ignore")
    if n in (".", "..", "") or n.startswith(".hotswap") or n == ".hotswap-manifest.json":
        n = "f" + n
    return n


def _rv2_tree(rnd: random.Random) -> dict:
    files, seen = {}, set()
    for _ in range(rnd.randint(6, 18)):
        depth = rnd.choice([0, 0, 1, 2, 5])
        parts = [_rand_name(rnd) for _ in range(depth + 1)]
        rel = "/".join(parts)
        key = tuple(unicodedata.normalize("NFC", p).lower() for p in parts)
        prefixes = {k[:i] for k in seen for i in range(1, len(k) + 1)}
        if key in prefixes or any(key[:i] in {k for k in seen} for i in range(1, len(key))):
            continue                                          # a file where a folder is, or the other way round
        if any(unicodedata.normalize("NFC", a).lower() == unicodedata.normalize("NFC", b).lower() and a != b
               for r in files for a, b in zip(r.split("/"), parts)):
            continue                                          # case/normal-form twins in one folder are refused (D6)
        seen.add(key)
        kind = rnd.random()
        if kind < 0.12:
            files[rel] = b""
        elif kind < 0.2:
            files[rel] = ("link", rnd.choice(["../elsewhere", "target-" + str(rnd.randint(0, 9)), "/etc/hostname"]))
        else:
            files[rel] = rnd.randbytes(rnd.randint(1, 30000))
    return files


def _md5(b: bytes) -> str:
    return hashlib.md5(b).hexdigest()


def _repaired_same_stat_edit(env, stage, action, victim, rel, tree, want, got) -> bool:
    """Integrity campaign (B48, D40): bytes that changed with size and mtime unchanged cannot be told from rot. The
    offload leaves them UNVERIFIED (never uploaded, never deleted) and the restore puts the verified Drive copy back,
    keeping the changed bytes in <area>/.hotswap-kept/. Accepted only in that exact shape, after a restore."""
    if not (action == "edit_same_stat" and rel == victim and stage == "after restore" and got == tree[rel]):
        return False
    base = os.path.join(env.area, ".hotswap-kept")
    kept = [read(os.path.join(dp, f)) for dp, _dn, fs in os.walk(base) for f in fs]
    assert want in kept, f"{rel!r}: the changed bytes were replaced but not kept aside"
    return True


@pytest.mark.parametrize("seed", RV2_SEEDS)
def test_random_verify_before_delete(seed):
    rnd = random.Random(seed)
    env = Env(name=f"r{seed}")
    env.start()
    env.add_collection("Games")
    tree = _rv2_tree(rnd)
    if rnd.random() < 0.3:
        env.svc.offload_engine.batch_files = rnd.choice([1, 2, 3])
    c = env.make("Games", "g1", tree)
    if rnd.random() < 0.3:
        os.makedirs(os.path.join(c["path"], "empty dir", "inner"), exist_ok=True)
        env.svc.handle("scan", {})
        env.sync(c["id"])
    regular = [r for r, v in tree.items() if isinstance(v, bytes)]
    model = {r: v for r, v in tree.items()}                 # what the user's files are now
    deleted: set = set()
    log = [f"seed {seed}: {len(tree)} entries, batch {env.svc.offload_engine.batch_files}"]
    point = rnd.choice(RV2_POINTS)
    nth = rnd.randint(1, 3)
    action = rnd.choice(["edit_same_stat", "edit", "delete", "replace", "oserror", "none"])
    victim = rnd.choice(regular) if regular else None
    log.append(f"{action} {victim!r} at {point}#{nth}")
    hits = {"n": 0}

    def disturb(name):
        if name != point or victim is None:
            return
        hits["n"] += 1
        if hits["n"] != nth:
            return
        if action == "oserror":
            raise OSError(5, "Input/output error (injected)")
        p = os.path.join(c["path"], victim)
        with _window(c["path"]):
            if not os.path.lexists(p):
                log.append("victim already gone")
                return
            if action == "edit_same_stat":
                st = os.stat(p)
                old = model[victim]
                new = bytes((b ^ 0x5A) for b in old) if old else b""
                with open(p, "r+b") as fh:
                    fh.write(new)
                os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
                model[victim] = new
            elif action == "edit":
                with open(p, "ab") as fh:
                    fh.write(b"+edit")
                model[victim] = model[victim] + b"+edit"
            elif action == "delete":
                os.unlink(p)
                deleted.add(victim)
            elif action == "replace":
                tmp = p + ".new"
                with open(tmp, "wb") as fh:
                    fh.write(b"replacement " + str(seed).encode())
                os.replace(tmp, p)
                model[victim] = b"replacement " + str(seed).encode()

    def check(stage):
        rows = {r["rel"]: r for r in env.svc.db.q("SELECT * FROM files WHERE container_id=?", (c["id"],))}
        live = {x.path: x for x in env.svc.ctx.store.lsjson(env.svc.ctx.row(c["id"])["drive_path"], recursive=True)
                if not x.is_dir}
        with _window(c["path"]):
            for rel, v in model.items():
                p = os.path.join(c["path"], rel)
                if isinstance(v, tuple):
                    continue
                if os.path.lexists(p):
                    if read(p) != v and _repaired_same_stat_edit(env, stage, action, victim, rel, tree, v, read(p)):
                        continue
                    assert read(p) == v, f"{stage}: {rel!r} corrupted locally; " + "; ".join(log)
                    continue
                if rel in deleted:
                    continue
                st = rows.get(rel, {"state": None})["state"]
                assert st == "EVICTED", f"{stage}: {rel!r} is gone locally but its row is {st}; " + "; ".join(log)
                assert rel in live and live[rel].md5 == _md5(v), \
                    f"{stage}: {rel!r} deleted locally without its CURRENT bytes on Drive; " + "; ".join(log)
            for rel, r in rows.items():
                if r["state"] == "USER_DELETED":
                    assert rel in deleted, f"{stage}: {rel!r} became USER_DELETED; " + "; ".join(log)

    faults.set_hook(disturb)
    try:
        res = env.offload("g1")
    finally:
        faults.set_hook(None)
    log.append(f"offload {res.get('state')} {res.get('error') and res['error'].get('code')}")
    check("after offload")
    if rnd.random() < 0.5:
        env.restart()
        env.start()
        log.append("restart")
        check("after restart")
    env.svc.handle("scan", {})
    check("after scan")
    env.restore("g1", include_user_deleted=False)
    check("after restore")
    with _window(c["path"]):
        for rel, v in model.items():
            p = os.path.join(c["path"], rel)
            if rel in deleted:
                if os.path.lexists(p):                       # the pre-deletion copy may come back from Drive
                    assert _md5(read(p)) == _md5(tree[rel]), "; ".join(log)
                continue
            if isinstance(v, tuple):
                assert os.path.islink(p) and os.readlink(p) == v[1], f"{rel!r}; " + "; ".join(log)
            else:
                if read(p) != v and _repaired_same_stat_edit(env, "after restore", action, victim, rel, tree, v, read(p)):
                    continue
                assert read(p) == v, f"after restore: {rel!r} differs; " + "; ".join(log)


@pytest.mark.parametrize("seed", RV2_SEEDS[:20])
def test_random_names_round_trip_through_the_real_rclone_binary(seed):
    """The same random trees through the real rclone binary (a local folder as the remote): batched upload with
    --files-from-raw, the recursive listing that verifies, offload, batched download. Every name must come back with
    its bytes, or the container must refuse to offload; never a deletion of a file whose name the listing confused."""
    from hotswap.rclone import RcloneRemote
    rnd = random.Random(seed)
    env = Env(name=f"rc{seed}")
    env.fd = RcloneRemote(os.path.join(env.root, "rclone-remote"))
    env.restart()
    env.start()
    env.add_collection("Games")
    tree = _rv2_tree(rnd)
    c = env.make("Games", "g1", tree)
    states = env.files("g1")
    assert all(s == "SYNCED" for s in states.values()), states
    env.offload("g1")
    with _window(c["path"]):
        for rel, v in tree.items():
            if not os.path.lexists(os.path.join(c["path"], rel)):
                assert env.files("g1")[rel] == "EVICTED", rel
    env.restore("g1")
    with _window(c["path"]):
        for rel, v in tree.items():
            p = os.path.join(c["path"], rel)
            if isinstance(v, tuple):
                assert os.readlink(p) == v[1], rel
            else:
                assert read(p) == v, rel


# ---- B35: names rclone silently skips (measured locally and on real Drive, review2) --------------------------------------------

def _rclone_env(name):
    from hotswap.rclone import RcloneRemote
    env = Env(name=name)
    env.fd = RcloneRemote(os.path.join(env.root, "rclone-remote"))
    env.restart()
    env.start()
    env.add_collection("Games")
    return env


@pytest.mark.parametrize("twin", ["quote", "nfc_nfd"])
def test_b35_names_rclone_skips_are_refused_not_retried_for_ever(twin):
    """rclone (v1.60, local folder and real Drive alike) silently skips, with exit code 0: a name containing U+201B
    (its own escape character) and one of two names that differ only by Unicode normal form ("Duplicate object found
    in source - ignoring"). The file can never be verified, so before the fix it stayed NEW for ever with a misleading
    "Drive copy does not match" error and the container could never be offloaded, without saying why. Registration
    must refuse such names (like B24), and a name that appears later must be reported, not retried for ever."""
    env = _rclone_env(f"b35{twin}")
    root = os.path.join(env.area, "Games", "g1")
    write(os.path.join(root, "fine.bin"), b"fine")
    names = ["quote‛x.txt"] if twin == "quote" else [unicodedata.normalize("NFC", "café.txt"),
                                                            unicodedata.normalize("NFD", "café.txt")]
    for n in names:
        write(os.path.join(root, n), n.encode())
    pf = env.svc.handle("preflight", {"path": root})
    assert pf["errors"], pf
    assert code(env.svc.handle, "register", {"path": root}) == "preflight_failed"
    # the same names appearing after registration: reported, the container is not offloaded with them inside
    for n in names:
        os.unlink(os.path.join(root, n))
    c = env.svc.handle("register", {"path": root})["container"]
    env.sync(c["id"])
    for n in names:
        write(os.path.join(root, n), n.encode())
    env.svc.handle("scan", {})
    env.sync(c["id"])
    kinds = {n["kind"] for n in env.svc.handle("notices", {})["notices"]}
    assert "bad_names" in kinds, kinds
    env.offload("g1")
    assert env.container("g1")["state"] == "LOCAL" and not env.container("g1")["locked"]
    for n in names:
        assert read(os.path.join(root, n)) == n.encode()


# ---- B36: a folder the daemon cannot read is not a deletion -----------------------------------------------------------------------

def test_b36_unreadable_folder_is_not_a_user_deletion(e):
    """Invariant: a file becomes USER_DELETED only when it is gone. Attack: a synced sub-folder becomes unreadable
    (chmod 000 by a tool or by hand, a permission mistake). The walk skips it, the scan took every file under it for
    a deletion, and after the grace period the propagation (whose B17 `lexists` check also fails inside an unreadable
    folder) moved their Drive copies out of the live path, while the files were still on the disk."""
    files = {f"saves/slot{i}.sav": 1000 + i for i in range(2)}
    files.update({f"data/f{i:02d}.bin": 3000 + i for i in range(12)})          # stay under the mass-delete guard
    c = e.make("Games", "g1", files)
    saves = os.path.join(c["path"], "saves")
    os.chmod(saves, 0)
    try:
        e.svc.handle("scan", {})
        e.clock.advance(seconds=(e.svc.cfg.sync.delete_grace_hours + 1) * 3600)
        e.svc.tick(force_scan=True)
        e.svc.sync.propagate_user_deletes()
        st = e.files("g1")
        for rel in files:
            if rel.startswith("saves/"):
                assert st.get(rel) == "SYNCED", (rel, st.get(rel))
                assert drive_has(e, c["id"], rel), f"{rel}: its Drive copy left the live path"
    finally:
        os.chmod(saves, 0o755)
    e.svc.handle("scan", {})
    assert all(e.files("g1")[r] == "SYNCED" for r in files)


# ---- B37: the container's (or collection's) own name -----------------------------------------------------------------------------

@pytest.mark.parametrize("bad", ["tab\tname", "new\nExec=x", "quote‛name"])
@pytest.mark.parametrize("kind", ["container", "collection"])
def test_b37_own_folder_name_that_drive_cannot_keep_is_refused(e, bad, kind):
    """The names INSIDE a container were checked (B24), its own name and its collection's were not, although both
    are part of every Drive path (`<collection>/<name>--<id8>`): every upload of such a container could never be
    verified (stuck for ever, no reason given), and a newline in the path went verbatim into the `Path=` line of a
    generated launcher (an extra key in the .desktop file)."""
    if kind == "container":
        root = os.path.join(e.area, "Games", bad)
        write(os.path.join(root, "f.bin"), b"x")
        assert code(e.svc.handle, "register", {"path": root}) == "preflight_failed"
    else:
        root = os.path.join(e.area, bad)
        os.makedirs(root)
        assert code(e.svc.handle, "register", {"path": root, "kind": "collection", "mode": "dir"}) == "preflight_failed"


def test_b37_a_launcher_value_can_never_start_a_new_line():
    """A container renamed after registration keeps its Drive path, but its local path goes into the launcher: a
    newline there must not end the `Path=` line and add a key; a backslash must survive the spec's two unescape steps."""
    from hotswap.hooks import parse_desktop, render_desktop
    text = render_desktop("0" * 32, "Game", {"exec": "bin/run.sh", "icon": "i.png"}, "/area/Games/odd\nExec=evil\\x")
    lines = text.splitlines()
    assert not any(ln.startswith("Exec=evil") for ln in lines), text
    d = parse_desktop(text)
    assert d["Path"] == "/area/Games/odd\\nExec=evil\\\\x"
    assert d["Exec"] == '"/area/Games/odd\\nExec=evil\\\\\\\\x/bin/run.sh"'


# ---- B38: two runs of one hook shared one private copy ------------------------------------------------------------------------------

def test_b38_concurrent_runs_each_execute_the_bytes_they_hashed(hk):
    """Promise: "the bytes that run are a private copy of the bytes that were hashed". Attack: the same hook runs
    twice at once (a manual `hotswap hook run` on an API thread while the worker's reconciler runs it, or a new
    version approved meanwhile). Both runs wrote the SAME private file (name = container, event, daemon pid) with
    O_TRUNC, and bash reads its script while it runs: the first run went on executing the second run's bytes (here
    it silently skipped its own last line), and the second run's cleanup removed the first one's file."""
    import threading
    env, c = hk
    env.svc.ctx.set_config(env.svc.cfg.with_changes(hooks={"timeout_s": 20}))
    _script(env, c, "onboard", "#!/usr/bin/env bash\nsleep 1.5\necho A-done\n")
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("a", env.svc.ctx.hooks.run(c, "onboard", "reconcile")))
    t.start()
    time.sleep(0.5)
    _script(env, c, "onboard", "#!/usr/bin/env bash\necho B\n")
    out["b"] = env.svc.ctx.hooks.run(c, "onboard", "reconcile")
    t.join(30)
    assert out["b"]["output"].strip() == "B"
    assert out["a"]["output"].strip() == "A-done", f"the first run executed other bytes: {out['a']}"


# ---- Drive changes between the verification and the deletes ------------------------------------------------------------------------

@pytest.mark.parametrize("change", ["duplicate", "changed_on_web", "deleted_on_web"])
@pytest.mark.parametrize("batch", [1, 50])
def test_drive_change_after_verification_never_deletes_the_unproven_file(e, change, batch):
    """Invariant: a file is unlinked only against the live Drive state of ITS delete batch. Attack: after every file
    was verified (D30), Drive changes behind the daemon's back for one file: a second object with the same name
    appears (B25), the object is edited on the web, or it is deleted on the web. That file must stay, with its bytes."""
    files = {f"f{i:02d}.bin": 3000 + i for i in range(6)}
    c = e.make("Games", "g1", files)
    e.svc.offload_engine.batch_files = batch
    victim = "f03.bin"
    obj = f"{e.area_id}/{e.svc.ctx.row(c['id'])['drive_path']}/{victim}"
    with _window(c["path"]):
        before = read(os.path.join(c["path"], victim))

    def hook(point):
        if point != "evict.after_verify_all":
            return
        if change == "duplicate":
            e.fd.duplicates.add(obj)
        elif change == "changed_on_web":
            e.fd.put_raw(obj, b"edited on the web")
        else:
            e.fd.delete_raw(obj)
    faults.set_hook(hook)
    try:
        e.offload("g1")
    finally:
        faults.set_hook(None)
        e.fd.duplicates.discard(obj)
    with _window(c["path"]):
        assert os.path.exists(os.path.join(c["path"], victim)), f"{victim} was deleted after Drive changed ({change})"
        assert read(os.path.join(c["path"], victim)) == before
    assert e.files("g1")[victim] in ("SYNCED", "DIRTY"), e.files("g1")
    for rel, s in e.files("g1").items():
        if s == "EVICTED":
            assert e.fd.exists(f"{e.area_id}/{e.svc.ctx.row(c['id'])['drive_path']}/{rel}")


# ---- B39: a partial offload was reported as a cancelled job -------------------------------------------------------------------------

def test_b39_an_offload_that_removed_files_is_not_reported_as_cancelled(e, monkeypatch):
    """One file of five is left in place (here a read error), four are removed. The job said "cancelled", so the CLI
    and the app told the user nothing happened while four local files had been deleted (and an undo of that offload
    was never linked). Only an offload that removed nothing is "cancelled"."""
    import hotswap.offload as off
    files = {f"f{i:02d}.bin": 2000 + i for i in range(5)}
    e.make("Games", "g1", files)
    real = off.md5_at

    def md5_at(dfd, name, *a, **k):
        if name == "f02.bin":
            raise PermissionError(13, "Permission denied")
        return real(dfd, name, *a, **k)
    monkeypatch.setattr(off, "md5_at", md5_at)
    r = e.offload("g1")
    assert r["result"]["files"] == 4
    assert r["state"] == "done", r["state"]


# ---- scope 2: the connection is lost in the delete phase, after a batch was already deleted -------------------------------
def test_connection_lost_between_delete_batches_keeps_every_file_and_the_job():
    """The probe and the verification succeed, batch 1 is deleted, then Drive goes away before batch 2's live listing.
    Batch 1 must stay EVICTED (its Drive copies were verified), the rest must stay on the disk as SYNCED, the job must
    wait (not fail, not vanish), and finish once the network is back."""
    e = Env(name="rv2off")
    e.start()
    e.add_collection("Games")
    e.svc.offload_engine.batch_files = 4
    try:
        c = e.make("Games", "g", {f"f{i:02d}.bin": 10_000 + i for i in range(10)})
        r = e.svc.handle("offload", {"container": "g", "force": True})
        job = e.svc._job(r["job"])
        batches = []

        def hook(name):
            if name == "evict.after_batch_done":
                batches.append(name)
                if len(batches) == 1:
                    e.fd.offline = True
        faults.set_hook(hook)
        e.svc.run_jobs()
        faults.set_hook(None)
        st = e.files("g")
        gone = sorted(k for k, v in st.items() if v == "EVICTED")
        assert len(gone) == 4, st
        with _window(c["path"]):
            for rel, s in st.items():
                on_disk = os.path.lexists(os.path.join(c["path"], rel))
                assert on_disk == (s != "EVICTED"), (rel, s)
                assert s in ("EVICTED", "SYNCED"), (rel, s)
        assert job.state == "waiting_network", job
        assert not e.svc.ctx.db.q("SELECT * FROM txns WHERE status='PLANNED' AND kind='EVICT'")
        e.fd.offline = False
        assert all(drive_has(e, c["id"], rel) for rel in st if rel != ".hotswap-id")
        e.clock.advance(seconds=31)
        e.svc.run_jobs()
        assert job.state == "done", job
        assert {v for k, v in e.files("g").items() if k != ".hotswap-id"} == {"EVICTED"} and e.container("g")["state"] == "OFFLOADED"
    finally:
        faults.set_hook(None)
