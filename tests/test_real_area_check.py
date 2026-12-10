"""scripts/check_real_area_untouched.sh on throwaway folders only (HOTSWAP_REAL_AREA / HOTSWAP_BASELINE_FILE): the owner's
`_unmanaged` folder at the top of the area is ignored, everything else that appears or changes at the top is noticed (D73).
"""
import os
import shutil
import subprocess

import pytest

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts", "check_real_area_untouched.sh")


@pytest.fixture
def area(tmp_path):
    a = tmp_path / "area"
    (a / "lost+found").mkdir(parents=True)
    (a / "_unmanaged" / "Prefixes").mkdir(parents=True)
    (a / "_unmanaged" / "Prefixes" / "g.pak").write_bytes(b"x" * 1000)
    return a


def check(area, cmd, *before):
    env = dict(os.environ, HOTSWAP_REAL_AREA=str(area), HOTSWAP_BASELINE_FILE=str(area.parent / "base.txt"))
    r = subprocess.run([*before, "bash", SCRIPT, cmd], env=env, capture_output=True, text=True, timeout=60)
    return r.returncode, r.stdout + r.stderr


def test_changes_inside_unmanaged_do_not_matter(area):
    assert check(area, "baseline")[0] == 0
    (area / "_unmanaged" / "Prefixes" / "new.pak").write_bytes(b"y" * 5_000_000)
    (area / "_unmanaged" / "more").mkdir()
    rc, out = check(area, "verify")
    assert rc == 0 and "REAL AREA UNTOUCHED" in out, out
    assert not (area.parent / "base.txt.now").exists()


def test_the_folder_itself_may_come_and_go(area):
    assert check(area, "baseline")[0] == 0
    shutil.rmtree(area / "_unmanaged")
    rc, out = check(area, "verify")
    assert rc == 0, out
    (area / "_unmanaged").mkdir()
    rc, out = check(area, "verify")
    assert rc == 0, out


@pytest.mark.parametrize("name", [".hotswap-area-id", ".hotswap-daemon", "Games", "_unmanaged2", "x_unmanaged", "_Unmanaged",
                                  "_unmanaged.bak", "a _unmanaged", "_unmanaged b", "a\n_unmanaged"])
def test_anything_else_at_the_top_is_noticed(area, name):
    assert check(area, "baseline")[0] == 0
    (area / name).mkdir()
    rc, out = check(area, "verify")
    assert rc == 1 and "REAL AREA DIFFERS" in out, out


def test_an_entry_that_disappears_is_noticed(area):
    (area / "kept.txt").write_text("x")
    assert check(area, "baseline")[0] == 0
    (area / "kept.txt").unlink()
    assert check(area, "verify")[0] == 1


def test_a_change_of_lost_and_found_or_of_the_top_folder_is_noticed(area):
    os.utime(area / "lost+found", (10 ** 9, 10 ** 9))        # the script compares whole seconds
    assert check(area, "baseline")[0] == 0
    (area / "lost+found" / "#12").write_text("x")
    assert check(area, "verify")[0] == 1
    assert check(area, "baseline")[0] == 0 and check(area, "verify")[0] == 0
    os.chmod(area, 0o700 if (area.stat().st_mode & 0o777) != 0o700 else 0o755)
    assert check(area, "verify")[0] == 1


def test_lost_and_found_gone_is_noticed(area):
    assert check(area, "baseline")[0] == 0
    (area / "lost+found").rmdir()
    assert check(area, "verify")[0] == 1


def test_a_missing_area_is_never_called_untouched(area):
    assert check(area, "baseline")[0] == 0
    os.rename(area, str(area) + "-away")
    rc, out = check(area, "verify")
    assert rc == 1 and "UNTOUCHED" not in out, out


@pytest.mark.skipif(shutil.which("strace") is None, reason="strace not installed")
def test_it_never_looks_inside_unmanaged(area):
    log = area.parent / "trace"
    for cmd in ("baseline", "verify"):
        rc, out = check(area, cmd, "strace", "-f", "-y", "-e", "trace=%file,getdents64", "-o", str(log))
        assert rc == 0, out
        lines = log.read_text(errors="replace").splitlines()
        assert [x for x in lines if "lost+found" in x], "the trace would not notice"
        assert not [x for x in lines if "_unmanaged" in x and "execve(" not in x]     # (grep is given the name to leave out)
