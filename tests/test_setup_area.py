"""`hotswap setup-area`, only ever against throwaway areas inside the test sandbox (ismount is injected; the one
real-ismount test checks the refusal on a sandbox folder, which is never a mount point)."""
import io
import os
import tempfile

import pytest

from hotswap import cli
from hotswap.area import MARKER, SetupRefused, setup_plan
from hotswap.config import build
from tests.conftest import sandbox_root


def area(**cfg_area):
    m = tempfile.mkdtemp(prefix="setup-", dir=sandbox_root())
    assert not m.startswith("/mnt/")
    cfg = build({"area": {"mount": m, "area_id": "area-test1", **cfg_area}})
    return m, cfg


def listing(m):
    return sorted(os.listdir(m))


def run(cfg, answer, mount_ok=True, uuid="", ):
    out = io.StringIO()
    rc = cli.setup_area(cfg, ismount_fn=lambda p: mount_ok, uuid_fn=lambda p: uuid,
                        input_fn=lambda prompt: answer, out=out)
    return rc, out.getvalue()


def test_prints_plan_and_creates_on_yes():
    m, cfg = area()
    rc, text = run(cfg, "y")
    assert rc == 0
    for name in (MARKER, "Games", "Projects", "Files"):
        assert os.path.join(m, name) in text
    assert "file mode" in text
    assert listing(m) == sorted([MARKER, "Files", "Games", "Projects"])
    assert open(os.path.join(m, MARKER)).read() == "area-test1\n"
    rc, text = run(cfg, "y")                           # second run: nothing to do
    assert rc == 0 and "Nothing to do" in text


@pytest.mark.parametrize("answer", ["n", "", "no", "Y please"])
def test_anything_but_yes_creates_nothing(answer):
    m, cfg = area()
    rc, text = run(cfg, answer)
    assert rc == 1 and "nothing created" in text
    assert listing(m) == []


def test_refuses_when_not_a_mountpoint_real_ismount():
    m, cfg = area()
    rc = cli.setup_area(cfg, input_fn=lambda p: "y", out=io.StringIO())     # real os.path.ismount
    assert rc == 1 and listing(m) == []


def test_refuses_without_area_id():
    m = tempfile.mkdtemp(prefix="setup-", dir=sandbox_root())
    cfg = build({"area": {"mount": m}})
    with pytest.raises(SetupRefused, match="area_id"):
        setup_plan(cfg, ismount_fn=lambda p: True)
    assert listing(m) == []


def test_refuses_bad_area_id():
    m, cfg = area(area_id="../x")
    with pytest.raises(SetupRefused):
        setup_plan(cfg, ismount_fn=lambda p: True)


def test_refuses_wrong_existing_identity():
    m, cfg = area()
    with open(os.path.join(m, MARKER), "w") as fh:
        fh.write("someother\n")
    rc, _ = run(cfg, "y")
    assert rc == 1
    assert listing(m) == [MARKER] and open(os.path.join(m, MARKER)).read() == "someother\n"


def test_refuses_uuid_mismatch():
    m, cfg = area(uuid="1111-2222")
    rc, _ = run(cfg, "y", uuid="3333-4444")
    assert rc == 1 and listing(m) == []
    rc, _ = run(cfg, "y", uuid="1111-2222")
    assert rc == 0


def test_refuses_symlinked_mount_and_symlinked_collection():
    m, cfg = area()
    link = m + "-link"
    os.symlink(m, link)
    cfg2 = build({"area": {"mount": link, "area_id": "area-test1"}})
    rc, _ = run(cfg2, "y")
    assert rc == 1 and listing(m) == []
    outside = tempfile.mkdtemp(prefix="outside-", dir=sandbox_root())
    os.symlink(outside, os.path.join(m, "Games"))
    rc, _ = run(cfg, "y")
    assert rc == 1 and listing(outside) == [] and listing(m) == ["Games"]


def test_existing_right_identity_and_some_folders_only_adds_missing():
    m, cfg = area()
    with open(os.path.join(m, MARKER), "w") as fh:
        fh.write("area-test1\n")
    os.mkdir(os.path.join(m, "Games"))
    with open(os.path.join(m, "Games", "keep.txt"), "w") as fh:
        fh.write("user data")
    plan = setup_plan(cfg, ismount_fn=lambda p: True)
    assert [os.path.basename(p) for _w, p, _n in plan] == ["Projects", "Files"]
    rc, _ = run(cfg, "y")
    assert rc == 0 and open(os.path.join(m, "Games", "keep.txt")).read() == "user data"


def test_cli_parser_has_setup_area_and_never_needs_the_daemon(monkeypatch):
    m, _cfg = area()
    conf = os.path.join(sandbox_root(), "setup-conf.toml")
    with open(conf, "w") as fh:
        fh.write(f'[area]\nmount = "{m}"\narea_id = "area-test1"\n')
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    rc = cli.main(["--socket", "/nonexistent/sock", "setup-area", "--config", conf])
    assert rc == 1 and listing(m) == []                # a sandbox folder is not a mount point: refused
