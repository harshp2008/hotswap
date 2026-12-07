"""D35: unregister un-adopts a launcher instead of deleting it (REPORT-review2 Q2), and B40/B41 around adoption.

Every test has its own XDG_DATA_HOME / XDG_RUNTIME_DIR (the `xdg` fixture of test_golive); the launchers live in
$XDG_DATA_HOME/applications, as in production.
"""
import os
import stat

import pytest

from tests.test_golive import xdg  # noqa: F401  (autouse: throwaway XDG folders)
from tests.test_hooks import code, entry, hook, link, make_world, metro, notices, write_script


@pytest.fixture
def w(xdg):
    x = make_world(extra={"paths": {"applications_dir": "", "hooks_dir": "", "parked_dir": ""}})
    x.apps, x.parked, x.hooks = x.e.paths.applications_dir, x.e.paths.parked_dir, x.e.paths.hooks_dir
    assert x.apps == os.path.join(xdg, "data", "applications")
    yield x
    x.srv.stop()


def installer(w, c, fname="metro.desktop", name="Metro", newline="\n", tail="", extra=b"") -> tuple[str, bytes]:
    """A launcher as an installer writes it: comments, a second group, no newline at the end, executable."""
    lines = ["# made by the installer", "[Desktop Entry]", "Type=Application", f"Name={name}",
             f"Exec={c['path']}/bin/metro.sh %U", f"Path={c['path']}", "Icon=metro", "", "[Desktop Action editor]",
             "Name=Editor", "Exec=true"]
    data = newline.join(lines).encode() + extra + tail.encode()
    os.makedirs(w.apps, exist_ok=True)
    p = os.path.join(w.apps, fname)
    with open(p, "wb") as fh:
        fh.write(data)
    os.chmod(p, 0o755)
    return p, data


def adopt(w, p, **kw):
    return w.e.svc.handle("hook", {"op": "adopt", "file": p, **kw})


def unregister(w, name="metro"):
    return w.e.svc.handle("unregister", {"container": name})


def read(p):
    with open(p, "rb") as fh:
        return fh.read()


def assert_as_the_installer_left_it(p, data):
    assert os.path.isfile(p) and not os.path.islink(p), "the installer's launcher is still there"
    assert read(p) == data
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o755


def artifacts(w, c):
    return w.e.svc.db.scalar("SELECT COUNT(*) FROM hook_artifacts WHERE container_id=?", (c["id"],), 0)


def test_unregister_leaves_an_adopted_launcher_without_the_hotswap_keys(w):
    c = metro(w, form=False)
    p, data = installer(w, c)
    adopt(w, p)
    assert b"X-Hotswap-Container=" in read(p)
    unregister(w)
    assert_as_the_installer_left_it(p, data)
    assert artifacts(w, c) == 0


def test_every_hotswap_key_goes_also_ones_added_later(w):
    c = metro(w, form=False)
    p, data = installer(w, c, tail="\n")
    adopt(w, p)
    with open(p, "ab") as fh:
        fh.write(b"X-Hotswap-Edited=true\n")
    unregister(w)
    assert read(p) == data


@pytest.mark.parametrize("newline,extra", [("\r\n", b""), ("\n", b"\n# caf\xe9 (latin-1, not UTF-8)")])
def test_adopting_changes_nothing_but_the_added_keys(w, newline, extra):
    """B40: adopt rewrote the file as UTF-8 with LF endings and default permissions."""
    c = metro(w, form=False)
    p, data = installer(w, c, newline=newline, extra=extra, tail=newline)
    adopt(w, p)
    kept = [ln for ln in read(p).split(b"\n") if not ln.startswith(b"X-Hotswap-")]
    assert b"\n".join(kept) == data and stat.S_IMODE(os.stat(p).st_mode) == 0o755
    unregister(w)
    assert_as_the_installer_left_it(p, data)


def test_a_launcher_that_is_a_symlink_is_not_adopted(w):
    """B40: adopting replaced the symlink with a regular file."""
    c = metro(w, form=False)
    p, data = installer(w, c, fname="real.txt")
    alias = os.path.join(w.apps, "metro.desktop")
    os.symlink(p, alias)
    assert code(adopt, w, alias) == "bad_request"
    assert os.path.islink(alias) and read(p) == data


@pytest.mark.parametrize("on_offload", ["park", "remove"])
def test_a_parked_adopted_launcher_is_put_back_where_it_was(w, on_offload):
    c = metro(w, form=False)
    p, data = installer(w, c)
    adopt(w, p)                                          # parked by default
    hook(w, c, "disable")                                # hooks off: the entry is parked while the container is local
    assert not os.path.exists(p) and os.path.exists(os.path.join(w.parked, c["id"], "metro.desktop"))
    if on_offload == "remove":                           # the recorded policy must not matter at unregister
        w.e.svc.db.exec("UPDATE hook_artifacts SET on_offload='remove'")
    unregister(w)
    assert_as_the_installer_left_it(p, data)
    assert not os.path.exists(os.path.join(w.parked, c["id"], "metro.desktop")) and artifacts(w, c) == 0


def test_unregister_never_parks_or_removes_a_present_adopted_launcher_on_the_way(w):
    """The offboard safety net runs before the cleanup: with on_offload=remove it deleted the installer's file."""
    c = metro(w, form=False)
    p, data = installer(w, c)
    adopt(w, p)
    w.e.svc.db.exec("UPDATE hook_artifacts SET on_offload='remove'")       # stored before D38
    write_script(w, c, "offboard", "#!/usr/bin/env bash\ntrue\n")
    hook(w, c, "approve")
    unregister(w)
    assert_as_the_installer_left_it(p, data)


def test_an_offboard_script_that_removes_all_entries_does_not_delete_the_adopted_one(w):
    c = metro(w, form=False)
    p, data = installer(w, c)
    adopt(w, p)
    write_script(w, c, "offboard", "#!/usr/bin/env bash\nhotswap hook desktop-entry remove\n")
    hook(w, c, "approve")
    unregister(w)
    assert_as_the_installer_left_it(p, data)
    assert w.e.svc.db.q("SELECT rc FROM hook_runs")[-1]["rc"] == 0


def test_a_generated_launcher_is_deleted(w):
    c = metro(w)
    w.e.svc.hooks_reconcile()
    assert os.path.exists(entry(w, c))
    unregister(w)
    assert not os.path.exists(entry(w, c)) and not os.path.lexists(link(w)) and artifacts(w, c) == 0


@pytest.mark.parametrize("installer_name", ["Metro Installer", "Metro"])
def test_mixed_adopted_and_generated(w, installer_name):
    """B41 for the equal names: the form's entry took over the adopted entry's record, which then pointed at the
    generated file while the installer's file kept the hotswap keys for good."""
    c = metro(w, form=False)
    p, data = installer(w, c, name=installer_name)
    adopt(w, p)
    hook(w, c, "form", form={"desktop_entries": [{"name": "Metro", "exec": "bin/metro.sh"}]})
    w.e.svc.hooks_reconcile()
    w.e.offload("metro")
    assert not os.path.exists(p) and not os.path.exists(entry(w, c))
    w.e.restore("metro")
    assert os.path.exists(p)
    assert os.path.exists(entry(w, c)) == (installer_name != "Metro"), "one launcher per name: the adopted one wins"
    unregister(w)
    assert_as_the_installer_left_it(p, data)
    assert sorted(os.listdir(w.apps)) == ["metro.desktop"]


def test_adopting_after_a_generated_entry_of_the_same_name_keeps_both_records(w):
    c = metro(w)                                         # the form entry "Metro" exists first
    w.e.svc.hooks_reconcile()
    assert os.path.exists(entry(w, c))
    p, data = installer(w, c)
    adopt(w, p)
    unregister(w)
    assert_as_the_installer_left_it(p, data)
    assert not os.path.exists(entry(w, c)) and artifacts(w, c) == 0


def test_two_installer_launchers_with_the_same_name_are_both_given_back(w):
    c = metro(w, form=False)
    p1, d1 = installer(w, c, fname="metro.desktop")
    p2, d2 = installer(w, c, fname="metro-2.desktop")
    adopt(w, p1)
    adopt(w, p2)
    unregister(w)
    assert read(p1) == d1 and read(p2) == d2


def test_a_file_that_took_the_place_of_a_parked_launcher_is_left_and_nothing_is_lost(w):
    c = metro(w, form=False)
    p, data = installer(w, c)
    adopt(w, p)
    hook(w, c, "disable")
    with open(p, "wb") as fh:
        fh.write(b"[Desktop Entry]\nName=Newer Metro\nExec=true\n")
    unregister(w)
    assert read(p) == b"[Desktop Entry]\nName=Newer Metro\nExec=true\n"
    kept = os.path.join(w.parked, c["id"], "metro.desktop")
    assert read(kept) == data, "the parked copy stays, without the hotswap keys"
    assert any(kept in n["message"] for n in notices(w, "launcher_left_parked"))


def test_an_unregistered_launcher_can_be_offered_again(w):
    c = metro(w, form=False)
    p, _data = installer(w, c)
    w.e.svc.hooks_reconcile(force_watch=True)
    adopt(w, p)
    unregister(w)
    w.e.svc.handle("register", {"path": c["path"]})
    assert w.e.svc.hooks_reconcile(force_watch=True)["watch"]["offered"] == [p]
