"""A folder at the top of the area that hotswap does not manage (`/mnt/hotswap/_unmanaged`): setup-area, the daemon and every
command that looks at the area leave it alone. Not opened, not listed, not changed.

How it is seen: a Python audit hook records every open, listdir, scandir, chmod, rename, remove, mkdir, rmdir and link under
that folder while hotswap runs in this process. Throwaway areas and the fake Drive only.
"""
import io
import os
import sys

import pytest

from hotswap.cli import setup_area
from hotswap.config import build
from tests.harness.env import Env

WATCH: dict = {"root": None, "hits": []}
EVENTS = ("open", "os.listdir", "os.scandir", "os.chmod", "os.rename", "os.remove", "os.mkdir", "os.rmdir", "os.link",
          "os.symlink", "os.truncate", "os.utime", "os.chown", "os.setxattr", "os.getxattr", "os.listxattr", "shutil.rmtree")


def _audit(event, args):
    root = WATCH["root"]
    if root is None or event not in EVENTS:
        return
    for a in args:
        if isinstance(a, bytes):
            a = os.fsdecode(a)
        if isinstance(a, str) and (a == root or a.startswith(root + "/")):
            WATCH["hits"].append((event, a))


sys.addaudithook(_audit)                 # cannot be removed again; it does nothing while WATCH["root"] is None


class watching:
    def __init__(self, root):
        self.root = root

    def __enter__(self):
        WATCH["hits"] = []
        WATCH["root"] = self.root
        return WATCH["hits"]

    def __exit__(self, *a):
        WATCH["root"] = None
        return False


def unmanaged(area) -> str:
    """As tempting as possible: a container marker, a Games folder, an area marker, a link, a folder nobody may read."""
    u = os.path.join(area, "_unmanaged")
    for d in ("Prefixes/game", "Games/g1", "closed"):
        os.makedirs(os.path.join(u, d))
    for rel, data in (("Prefixes/game/data.pak", b"x" * 50000), ("Games/g1/.hotswap-id", b"11111111-1111-4111-8111-111111111111"),
                      (".hotswap-area-id", b"another"), ("game.desktop", b"[Desktop Entry]\nType=Application\n")):
        with open(os.path.join(u, rel), "wb") as fh:
            fh.write(data)
    os.symlink(u, os.path.join(u, "loop"))
    os.chmod(os.path.join(u, "closed"), 0)
    return u


def picture(u):
    out = []
    for dp, _dn, fs in os.walk(u):
        for n in [""] + fs:
            p = os.path.join(dp, n) if n else dp
            st = os.lstat(p)
            out.append((os.path.relpath(p, u), st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino))
    return sorted(out)


def test_the_watch_itself_sees_a_look_into_the_folder(tmp_path):
    u = unmanaged(str(tmp_path))
    for look in (lambda: os.listdir(u), lambda: list(os.scandir(u + "/Games")), lambda: open(u + "/game.desktop").close(),
                 lambda: list(os.walk(str(tmp_path)))):
        with watching(u) as hits:
            look()
        assert hits, "the test would not notice"
    with watching(u) as hits:
        os.listdir(str(tmp_path))
    assert hits == []


def test_setup_area_tolerates_it_and_does_not_look_inside(tmp_path):
    area = str(tmp_path)
    os.makedirs(os.path.join(area, "lost+found"))
    u = unmanaged(area)
    before = picture(u)
    cfg = build({"area": {"mount": area, "area_id": "t1", "drive_remote": "d:x"}}, live_allowed=True)
    out = io.StringIO()
    with watching(u) as hits:
        rc = setup_area(cfg, ismount_fn=lambda p: True, input_fn=lambda _q: "y", out=out)
        again = setup_area(cfg, ismount_fn=lambda p: True, input_fn=lambda _q: "y", out=out)
    assert rc == 0 and again == 0 and hits == [], hits
    assert "_unmanaged" not in out.getvalue()
    assert picture(u) == before
    assert sorted(os.listdir(area)) == [".hotswap-area-id", "Files", "Games", "Projects", "_unmanaged", "lost+found"]


@pytest.mark.parametrize("mode", ["live", "dry-run", "observe"])
def test_the_daemon_neither_scans_nor_touches_it(mode):
    e = Env(name="unm")
    u = unmanaged(e.area)
    before = picture(u)
    with watching(u) as hits:
        e.start()
        e.add_collection("Games")
        c = e.make("Games", "g1", {"a.bin": 3000, "b.bin": 3000})
        e.sync(c["id"])
        if mode != "live":
            e.restart(e.cfg.with_changes(mode={"mode": mode}))
            e.start()

        def call(cmd, args):
            try:
                return e.svc.handle(cmd, args)
            except Exception as x:                          # noqa: BLE001 - refused in observe: not what is asked here
                return repr(x)
        for _ in range(3):
            e.clock.advance(seconds=700)
            e.svc.tick(force_scan=True)
            e.svc.run_jobs()
        for cmd, args in (("scan", {}), ("status", {}), ("list", {}), ("tree", {}), ("doctor", {}), ("rebuild", {"dry": True}),
                          ("rebuild", {}), ("verify", {"all": True}), ("offload", {"container": c["id"], "force": True, "wait": 60}),
                          ("restore", {"container": c["id"], "wait": 60}),
                          ("make-room", {"bytes": 10 ** 9, "absolute": False, "wait": 60}), ("go-live", {"check": True})):
            call(cmd, args)
            e.svc.run_jobs()
        # a container whose folder vanished is looked for among the collections' children, nowhere else
        os.rename(c["path"], os.path.join(e.root, "elsewhere"))
        e.clock.advance(seconds=700)
        e.svc.tick(force_scan=True)
        e.svc.run_jobs()
        # a full area: the cleaner looks for something to offload
        e.space.extra = e.capacity
        e.clock.advance(seconds=61)
        e.svc.tick(force_scan=True)
        e.svc.run_jobs()
    assert hits == [], hits[:5]
    assert picture(u) == before
    assert not [r["path"] for r in e.svc.db.q("SELECT path FROM containers") if "_unmanaged" in r["path"]]
    assert not [k for k in e.fd.all_objects() if "_unmanaged" in k]
