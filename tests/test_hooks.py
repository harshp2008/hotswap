"""Phase 5b: onboarding/offboarding hooks and desktop entries (the December 7 final design).

Every test uses a throwaway HOME / XDG_DATA_HOME / XDG_RUNTIME_DIR (conftest) and its own launcher, ~/.local/bin and hooks
folders inside the sandbox; the session fixture `real_home_untouched` proves the real ones did not change.
A real `hotswap` command (a shim around `python -m hotswap.cli`) runs inside the scripts and talks to the daemon over its
control socket, exactly as in production.
"""
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

import pytest

from hotswap.api import ApiServer
from hotswap.errors import HotswapError
from hotswap.hook_form import generate_scripts, validate_form
from tests.conftest import sandbox_root
from tests.harness.env import Env

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FORM = {"desktop_entries": [{"name": "Metro", "exec": "bin/metro.sh", "icon": "art/icon.png", "on_offload": "remove"}],
        "bin_links": [{"name": "metro", "target": "bin/metro.sh"}]}


def make_world(*, live=True, hooks_cfg=None, name="hook", extra=None, before_start=None):
    d = tempfile.mkdtemp(prefix="hk-", dir=sandbox_root())
    shim = os.path.join(d, "shim")
    os.makedirs(shim)
    exe = os.path.join(shim, "hotswap")
    with open(exe, "w") as fh:
        fh.write(f'#!/bin/sh\nPYTHONPATH="{ROOT}" exec "{sys.executable}" -m hotswap.cli "$@"\n')
    os.chmod(exe, 0o755)
    w = SimpleNamespace(d=d, apps=os.path.join(d, "apps"), bin=os.path.join(d, "bin"), hooks=os.path.join(d, "hooks"),
                        parked=os.path.join(d, "parked"))
    cfg = {"paths": {"hooks_dir": w.hooks, "parked_dir": w.parked, "applications_dir": w.apps, "bin_dir": w.bin},
           "hooks": {"extra_path": shim, "timeout_s": 20, **(hooks_cfg or {})}}
    for sec, vals in (extra or {}).items():
        cfg.setdefault(sec, {}).update(vals)
    w.e = Env(name=name, live=live, cfg=cfg)
    if before_start:
        before_start(w.e)
    w.e.start()
    w.e.add_collection("Games")
    w.srv = ApiServer(w.e.svc, w.e.paths.socket)
    w.srv.start()

    def reserve():
        """After a daemon restart the socket must serve the NEW service (scripts talk to it)."""
        w.srv.stop()
        w.srv = ApiServer(w.e.svc, w.e.paths.socket)
        w.srv.start()
    w.reserve = reserve
    return w


@pytest.fixture
def w():
    world = make_world()
    yield world
    world.srv.stop()


def metro(w, name="metro", form=True, **kw):
    c = w.e.make("Games", name, {"bin/metro.sh": b"#!/bin/sh\necho metro\n", "art/icon.png": 100, "data.bin": 5000}, **kw)
    os.chmod(os.path.join(c["path"], "bin", "metro.sh"), 0o755)
    if form:
        hook(w, c, "form", form=FORM)
    return c


def hook(w, c, op, **kw):
    return w.e.svc.handle("hook", {"op": op, "container": c["id"] if isinstance(c, dict) else c, **kw})


def entry(w, c, name="metro"):
    return os.path.join(w.apps, f"hotswap-{c['id'][:8]}-{name}.desktop")


def link(w, name="metro"):
    return os.path.join(w.bin, name)


def reconcile(w):
    return w.e.svc.hooks_reconcile()


def write_script(w, c, event, text):
    p = os.path.join(w.hooks, c["id"], f"{event}.sh")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as fh:
        fh.write(text)
    os.chmod(p, 0o700)
    return p


def code(fn, *a, **k):
    try:
        fn(*a, **k)
    except HotswapError as x:
        return x.code
    return None


def notices(w, kind=None):
    return [n for n in w.e.svc.handle("notices", {})["notices"] if kind is None or n["kind"] == kind]


# ---- the form and the generator ----------------------------------------------------------------------------------------------
def test_form_writes_two_bash_scripts_outside_the_container_and_nothing_inside(w):
    c = metro(w)
    d = os.path.join(w.hooks, c["id"])
    assert sorted(os.listdir(d)) == ["form.json", "offboard.sh", "onboard.sh"]
    for ev in ("onboard", "offboard"):
        text = open(os.path.join(d, ev + ".sh")).read()
        assert text.startswith("#!/usr/bin/env bash\nset -euo pipefail\n")
        assert "BEGIN" not in text and "generated" not in text.lower(), "no markers inside the scripts"
        assert stat.S_IMODE(os.stat(os.path.join(d, ev + ".sh")).st_mode) == 0o700
        subprocess.run(["bash", "-n", os.path.join(d, ev + ".sh")], check=True)
    on = open(os.path.join(d, "onboard.sh")).read()
    assert "hotswap hook desktop-entry ensure --name Metro --exec bin/metro.sh --icon art/icon.png" in on
    assert "hotswap hook bin-link ensure --name metro --target bin/metro.sh" in on
    st = hook(w, c, "status")
    assert st["mode"] == "form" and all(s["approved"] for s in st["scripts"].values())
    # a container only ever holds data (plus its markers)
    names = {n for _dp, _dn, fs in os.walk(c["path"]) for n in fs}
    assert names <= {"metro.sh", "icon.png", "data.bin", ".hotswap-id"}, names


def test_form_quotes_hostile_names_so_they_cannot_inject_shell(w):
    evil = {"desktop_entries": [{"name": "it's \"Metro\"; touch /tmp/pwned $(id)", "exec": "bin/metro.sh", "on_offload": "remove"}]}
    s = generate_scripts(validate_form(evil))
    marker = os.path.join(w.d, "pwned")
    s["onboard"] = s["onboard"].replace("/tmp/pwned", marker)
    p = os.path.join(w.d, "t.sh")
    open(p, "w").write("#!/bin/sh\nhotswap() { printf '%s\\n' \"$@\" > " + os.path.join(w.d, "argv") + "; }\n" +
                       s["onboard"].split("\n", 2)[2])
    subprocess.run(["bash", p], check=True)
    assert not os.path.exists(marker)
    assert "touch" in open(os.path.join(w.d, "argv")).read()


@pytest.mark.parametrize("bad", [
    {"desktop_entries": [{"name": "x", "exec": "../escape.sh"}]},
    {"desktop_entries": [{"name": "x", "exec": "/etc/passwd"}]},
    {"desktop_entries": [{"name": "", "exec": "a"}]},
    {"desktop_entries": [{"name": "x", "exec": "a", "on_offload": "burn"}]},
    {"desktop_entries": [{"name": "x\ny", "exec": "a"}]},
    {"bin_links": [{"name": "a/b", "target": "x"}]},
    {"bin_links": [{"name": "ok", "target": "../../x"}]},
    {"surprise": 1},
    {"desktop_entries": [{"name": f"e{i}", "exec": "a"} for i in range(30)]},
])
def test_form_validation_refuses_bad_input(w, bad):
    c = metro(w, form=False)
    assert code(hook, w, c, "form", form=bad) == "bad_request"
    assert not os.path.exists(os.path.join(w.hooks, c["id"], "onboard.sh"))


# ---- scripts run, in the right order, with the right environment -------------------------------------------------------------
def test_reconciler_makes_the_launcher_and_the_link_and_offload_removes_them_before_the_lock(w):
    c = metro(w)
    assert not os.path.exists(entry(w, c)), "nothing happens until the reconciler or an event runs the script"
    reconcile(w)
    ent = open(entry(w, c)).read()
    assert f"X-Hotswap-Container={c['id']}" in ent and f'Exec="{c["path"]}/bin/metro.sh"' in ent
    assert f"Icon={c['path']}/art/icon.png" in ent and f"Path={c['path']}" in ent
    assert os.path.islink(link(w)) and os.readlink(link(w)) == os.path.join(c["path"], "bin", "metro.sh")
    w.e.offload("metro")
    assert w.e.container("metro")["state"] == "OFFLOADED"
    assert not os.path.exists(entry(w, c)) and not os.path.lexists(link(w))
    w.e.restore("metro")
    assert os.path.exists(entry(w, c)) and os.path.islink(link(w)), "restore puts the launcher back"


def test_order_offboard_runs_before_the_lock_and_onboard_after_the_restore_is_unlocked(w):
    c = metro(w, form=False)
    log = os.path.join(w.d, "order.log")
    body = ('#!/usr/bin/env bash\nset -euo pipefail\n'
            'echo "$HOTSWAP_EVENT $HOTSWAP_REASON mode=$(stat -c %a "$HOTSWAP_CONTAINER_PATH") '
            'data=$(test -e "$HOTSWAP_CONTAINER_PATH/data.bin" && echo yes || echo no)" >> ' + log + '\n')
    for ev in ("onboard", "offboard"):
        write_script(w, c, ev, body)
    hook(w, c, "approve")
    reconcile(w)
    w.e.offload("metro")
    w.e.restore("metro")
    lines = open(log).read().splitlines()
    import re
    assert re.match(r"onboard reconcile mode=7\d\d data=yes", lines[0]), lines
    assert re.match(r"offboard offload mode=7\d\d data=yes", lines[1]), "offboard runs BEFORE the lock and the deletes"
    assert re.match(r"onboard restore mode=7\d\d data=yes", lines[2]), "onboard runs AFTER the restore is verified and unlocked"
    assert len(lines) == 3


def test_register_runs_onboard_for_a_container_that_already_has_scripts(w):
    c = metro(w)
    reconcile(w)
    w.e.svc.handle("unregister", {"container": "metro"})
    assert not os.path.exists(entry(w, c)) and not os.path.lexists(link(w)), "unregister: offboard, then everything is removed"
    assert w.e.svc.db.scalar("SELECT COUNT(*) FROM hook_artifacts WHERE container_id=?", (c["id"],), 0) == 0
    w.e.svc.handle("register", {"path": c["path"]})
    assert os.path.exists(entry(w, c)), "re-registering runs onboard.sh (reason register) from the stored scripts"


def test_environment_is_minimal_and_carries_the_hotswap_variables(w, monkeypatch):
    monkeypatch.setenv("SECRET_CANARY", "do-not-leak")
    c = metro(w, form=False)
    dump = os.path.join(w.d, "env.txt")
    write_script(w, c, "onboard", f'#!/usr/bin/env bash\nenv | sort > {dump}\nid -u >> {dump}\n')
    hook(w, c, "approve")
    reconcile(w)
    env = dict(ln.split("=", 1) for ln in open(dump).read().splitlines() if "=" in ln)
    assert env["HOTSWAP_EVENT"] == "onboard" and env["HOTSWAP_REASON"] == "reconcile"
    assert env["HOTSWAP_CONTAINER_ID"] == c["id"] and env["HOTSWAP_CONTAINER_NAME"] == "metro"
    assert env["HOTSWAP_CONTAINER_PATH"] == c["path"] and env["HOTSWAP_DRY_RUN"] == "0"
    assert "SECRET_CANARY" not in env, "a minimal environment: nothing the daemon happens to hold leaks into scripts"
    assert open(dump).read().splitlines()[-1] == str(os.getuid()), "runs as the user"
    assert env["PATH"].startswith(os.path.join(w.d, "shim"))


def test_failing_and_hanging_scripts_never_block_an_offload_or_a_restore(w):
    c = metro(w, form=False)
    write_script(w, c, "offboard", "#!/usr/bin/env bash\necho nope >&2\nexit 3\n")
    write_script(w, c, "onboard", "#!/usr/bin/env bash\nsleep 60\n")
    hook(w, c, "approve")
    w.e.svc.ctx.set_config(w.e.svc.cfg.with_changes(hooks={"timeout_s": 1.5}))
    t = time.time()
    assert w.e.offload("metro")["state"] == "done" and w.e.container("metro")["state"] == "OFFLOADED"
    assert any(n["kind"] == "hook_failed" for n in notices(w))
    runs = hook(w, c, "log")["runs"]
    assert runs[0]["rc"] == 3 and "nope" in runs[0]["output"]
    assert w.e.restore("metro")["state"] == "done" and w.e.container("metro")["state"] == "LOCAL"
    runs = hook(w, c, "log")["runs"]
    assert runs[0]["event"] == "onboard" and runs[0]["timed_out"] == 1 and runs[0]["rc"] == -9
    assert time.time() - t < 30, "the time limit killed the sleeping script"
    assert os.listdir(os.path.join(w.e.paths.state_dir, "hook-run")) == [], "no private copy left behind"


# ---- approval by hash -----------------------------------------------------------------------------------------------------------
def test_hand_edited_script_is_skipped_until_approved_and_a_later_edit_blocks_again(w):
    c = metro(w)
    reconcile(w)
    marker = os.path.join(w.d, "ran")
    p = os.path.join(w.hooks, c["id"], "offboard.sh")
    open(p, "a").write(f"touch {marker}\n")                           # a hand edit appended to the generated script
    assert hook(w, c, "status")["mode"] == "custom"
    assert hook(w, c, "status")["scripts"]["offboard"]["approved"] is False
    w.e.offload("metro")
    assert not os.path.exists(marker), "an unapproved script never runs"
    assert any(n["kind"] == "hook_unapproved" for n in notices(w))
    assert not os.path.exists(entry(w, c)), "the safety net still removed the launcher from its record"
    w.e.restore("metro")
    hook(w, c, "approve")
    assert hook(w, c, "status")["scripts"]["offboard"]["approved"] is True
    w.e.clock.advance(minutes=30)                                    # past the "recently changed" guard of the restore
    w.e.offload("metro")
    assert os.path.exists(marker), "approved: it runs"
    os.unlink(marker)
    w.e.restore("metro")
    open(p, "a").write("# sneaky change after approval\n")           # changed again: the hash no longer matches
    w.e.offload("metro")
    assert not os.path.exists(marker)


def test_form_saved_scripts_are_auto_approved_and_reset_restores_form_mode(w):
    c = metro(w)
    p = os.path.join(w.hooks, c["id"], "onboard.sh")
    open(p, "a").write("echo hand-edit\n")
    assert hook(w, c, "status")["mode"] == "custom"
    st = hook(w, c, "reset")
    assert st["mode"] == "form" and open(p).read() == generate_scripts(validate_form(FORM))["onboard"]
    assert code(hook, w, c, "reset") is None
    os.unlink(os.path.join(w.hooks, c["id"], "form.json"))
    assert code(hook, w, c, "reset") == "no_form"


def test_changed_script_between_approval_and_run_is_not_run(w):
    c = metro(w, form=False)
    marker = os.path.join(w.d, "evil")
    write_script(w, c, "onboard", "#!/usr/bin/env bash\ntrue\n")
    hook(w, c, "approve")
    write_script(w, c, "onboard", f"#!/usr/bin/env bash\ntouch {marker}\n")
    reconcile(w)
    assert not os.path.exists(marker)


# ---- the ready-made commands -----------------------------------------------------------------------------------------------------
def test_primitives_are_idempotent_and_record_what_they_made(w):
    c = metro(w, form=False)
    for _ in range(2):
        hook(w, c, "desktop-entry", action="ensure", name="Metro", exec="bin/metro.sh", icon="art/icon.png")
        hook(w, c, "bin-link", action="ensure", name="metro", target="bin/metro.sh")
    assert os.listdir(w.apps) == [os.path.basename(entry(w, c))] and os.listdir(w.bin) == ["metro"]
    rows = w.e.svc.db.q("SELECT kind,name,state FROM hook_artifacts WHERE container_id=? ORDER BY kind", (c["id"],))
    assert [(x["kind"], x["name"], x["state"]) for x in rows] == [("bin_link", "metro", "present"), ("desktop_entry", "Metro", "present")]
    first = open(entry(w, c)).read()
    hook(w, c, "desktop-entry", action="ensure", name="Metro", exec="bin/metro.sh", icon="art/icon.png")
    assert open(entry(w, c)).read() == first
    for _ in range(2):
        hook(w, c, "desktop-entry", action="remove", name="Metro")
        hook(w, c, "bin-link", action="remove", name="metro")
    assert os.listdir(w.apps) == [] and os.listdir(w.bin) == []


def test_removal_needs_nothing_inside_the_locked_container(w):
    c = metro(w)
    reconcile(w)
    os.chmod(c["path"], 0)                                           # as in a locked, offloaded container
    w.e.svc.db.update("containers", "id", c["id"], state="OFFLOADED", locked=1)
    try:
        hook(w, c, "desktop-entry", action="remove", name="Metro")
        hook(w, c, "bin-link", action="remove", name="metro")
    finally:
        os.chmod(c["path"], 0o755)
    assert os.listdir(w.apps) == [] and os.listdir(w.bin) == []


def test_primitives_never_overwrite_or_remove_what_they_did_not_make(w):
    c = metro(w, form=False)
    os.makedirs(w.apps)
    os.makedirs(w.bin)
    foreign = entry(w, c)
    open(foreign, "w").write("[Desktop Entry]\nName=Mine\n")
    assert code(hook, w, c, "desktop-entry", action="ensure", name="Metro", exec="bin/metro.sh") == "exists"
    assert open(foreign).read() == "[Desktop Entry]\nName=Mine\n"
    open(link(w), "w").write("a file of mine")
    assert code(hook, w, c, "bin-link", action="ensure", name="metro", target="bin/metro.sh") == "exists"
    os.unlink(link(w))
    os.unlink(foreign)
    hook(w, c, "bin-link", action="ensure", name="metro", target="bin/metro.sh")
    os.unlink(link(w))
    os.symlink("/somewhere/else", link(w))                           # somebody repointed our link
    hook(w, c, "bin-link", action="remove", name="metro")
    assert os.readlink(link(w)) == "/somewhere/else", "a link that is no longer ours is never touched"
    assert code(hook, w, c, "desktop-entry", action="ensure", name="x", exec="../../etc/passwd") == "bad_request"


def test_primitive_refuses_while_the_container_is_not_local(w):
    c = metro(w, form=False)
    w.e.offload("metro")
    assert code(hook, w, c, "desktop-entry", action="ensure", name="Metro", exec="bin/metro.sh") == "not_local"
    assert code(hook, w, c, "bin-link", action="ensure", name="metro", target="bin/metro.sh") == "not_local"
    assert os.listdir(w.apps) == [] if os.path.isdir(w.apps) else True


# ---- on_offload: remove | park | restore_on_launch ----------------------------------------------------------------------------------
def test_park_moves_the_entry_aside_and_brings_back_the_same_bytes(w):
    c = metro(w, form=False)
    hook(w, c, "form", form={"desktop_entries": [{"name": "Metro", "exec": "bin/metro.sh", "on_offload": "park"}]})
    reconcile(w)
    before = open(entry(w, c), "rb").read()
    w.e.offload("metro")
    parked = os.path.join(w.parked, c["id"], os.path.basename(entry(w, c)))
    assert not os.path.exists(entry(w, c)) and open(parked, "rb").read() == before
    w.e.restore("metro")
    assert open(entry(w, c), "rb").read() == before and not os.path.exists(parked)


def test_restore_on_launch_keeps_the_entry_but_routes_it_through_hotswap_run(w):
    c = metro(w, form=False)
    hook(w, c, "form", form={"desktop_entries": [{"name": "Metro", "exec": "bin/metro.sh", "on_offload": "restore_on_launch"}]})
    reconcile(w)
    assert " run " not in open(entry(w, c)).read()
    w.e.offload("metro")
    ent = open(entry(w, c)).read()
    assert f' run "{c["id"]}" -- "{c["path"]}/bin/metro.sh"' in ent
    w.e.restore("metro")
    assert " run " not in open(entry(w, c)).read()


def test_edited_entry_is_never_deleted_silently_and_never_overwritten(w):
    c = metro(w)
    reconcile(w)
    p = entry(w, c)
    open(p, "a").write("X-Hotswap-Edited=true\nComment=my own words\n")
    hook(w, c, "desktop-entry", action="ensure", name="Metro", exec="bin/metro.sh")
    assert "my own words" in open(p).read(), "an edited entry is kept as it is"
    w.e.offload("metro")
    assert "my own words" in open(os.path.join(w.parked, c["id"], os.path.basename(p))).read(), "parked, not deleted"


# ---- the reconciler ----------------------------------------------------------------------------------------------------------------------
def test_reconciler_removes_a_launcher_left_behind_by_a_crash_before_the_offboard(w, monkeypatch):
    c = metro(w)
    reconcile(w)
    assert os.path.exists(entry(w, c))
    monkeypatch.setattr(w.e.svc.ctx.hooks, "offboard", lambda cid, reason: {"ran": False})     # the daemon died before offboard
    w.e.offload("metro")
    assert w.e.container("metro")["state"] == "OFFLOADED" and os.path.exists(entry(w, c)), "the stale state"
    monkeypatch.undo()
    out = reconcile(w)
    assert "metro" in out["offboard"] and not os.path.exists(entry(w, c)) and not os.path.lexists(link(w))
    assert reconcile(w)["offboard"] == [], "and it settles: nothing to do the second time"


def test_reconciler_recreates_a_launcher_missing_from_a_local_container_and_runs_at_start(w):
    c = metro(w)
    reconcile(w)
    os.unlink(entry(w, c))
    w.e.restart()
    w.reserve()
    w.e.start()                                                      # startup: recovery first, then the reconciler
    assert os.path.exists(entry(w, c))
    runs = hook(w, c, "log")["runs"]
    assert runs[0]["reason"] == "reconcile"


def test_failed_offboard_script_cannot_leave_a_launcher_behind(w):
    c = metro(w, form=False)
    write_script(w, c, "onboard", '#!/usr/bin/env bash\nset -e\nhotswap hook desktop-entry ensure --name Metro --exec bin/metro.sh\n')
    write_script(w, c, "offboard", "#!/usr/bin/env bash\nexit 1\n")
    hook(w, c, "approve")
    reconcile(w)
    assert os.path.exists(entry(w, c))
    w.e.offload("metro")
    assert not os.path.exists(entry(w, c)), "the database record removes it even though the script did nothing"


def test_failures_are_retried_with_a_delay_not_every_tick(w):
    c = metro(w, form=False)
    write_script(w, c, "onboard", "#!/usr/bin/env bash\nexit 2\n")
    hook(w, c, "approve")
    reconcile(w)
    reconcile(w)
    assert len(hook(w, c, "log")["runs"]) == 1
    w.e.clock.advance(minutes=2)
    reconcile(w)
    assert len(hook(w, c, "log")["runs"]) == 2


def test_disable_removes_the_launcher_and_enable_brings_it_back(w):
    c = metro(w)
    reconcile(w)
    hook(w, c, "disable")
    assert not os.path.exists(entry(w, c))
    reconcile(w)
    assert not os.path.exists(entry(w, c)), "disabled: the reconciler does not recreate it"
    hook(w, c, "enable")
    reconcile(w)
    assert os.path.exists(entry(w, c))


def test_containers_without_hooks_are_not_touched(w):
    w.e.make("Games", "plain", {"a.bin": 1000})
    assert reconcile(w) == {"onboard": [], "offboard": [], "skipped": [], "watch": {"offered": [], "dangling": []}}
    assert w.e.svc.db.scalar("SELECT COUNT(*) FROM hooks", (), 0) == 0
    assert not os.path.exists(w.hooks) or os.listdir(w.hooks) == []


# ---- modes ------------------------------------------------------------------------------------------------------------------------------------
def test_dry_run_plans_only_and_a_manual_preview_writes_nothing():
    d = make_world(live=False, name="hdry")
    try:
        c = metro(d)
        reconcile(d)
        assert not os.path.exists(d.apps) and not os.path.exists(d.bin), "dry-run: no automatic run"
        assert any("would run onboard.sh" in e["summary"] for e in d.e.svc.handle("log", {"kind": "hook"})["entries"])
        r = hook(d, c, "run", event="onboard")
        assert r["dry_run"] is True and r["rc"] == 0
        assert not os.path.exists(d.apps) and not os.path.exists(d.bin), "the primitives only report in dry-run"
    finally:
        d.srv.stop()


def test_observe_refuses_every_writing_hook_command_and_runs_nothing():
    o = make_world(live=True, name="hobs")
    c = metro(o)
    o.srv.stop()
    cfg = o.e.cfg.with_changes(mode={"mode": "observe"})
    o.e.svc.ctx.set_config(cfg)
    assert code(hook, o, c, "form", form=FORM) == "observe_mode"
    assert code(hook, o, c, "approve") == "observe_mode"
    assert code(hook, o, c, "desktop-entry", action="ensure", name="Metro", exec="bin/metro.sh") == "observe_mode"
    assert hook(o, c, "status")["mode"] == "form", "reading is fine"
    reconcile(o)
    assert not os.path.exists(o.apps)


# ---- adoption watcher --------------------------------------------------------------------------------------------------------------------------
def foreign_entry(w, c, fname="installer-made.desktop", exe="bin/metro.sh"):
    os.makedirs(w.apps, exist_ok=True)
    p = os.path.join(w.apps, fname)
    with open(p, "w") as fh:
        fh.write(f"[Desktop Entry]\nType=Application\nName=Installer Metro\nExec={c['path']}/{exe}\nPath={c['path']}\nIcon=metro\n")
    return p


def test_watcher_offers_a_new_launcher_pointing_into_a_container_and_never_adopts_by_itself(w):
    c = metro(w, form=False)
    p = foreign_entry(w, c)
    outside = os.path.join(w.apps, "elsewhere.desktop")
    open(outside, "w").write("[Desktop Entry]\nName=Other\nExec=/usr/bin/true\n")
    out = w.e.svc.hooks_reconcile(force_watch=True)["watch"]
    assert out["offered"] == [p]
    assert [n["kind"] for n in notices(w)].count("desktop_adopt_offer") == 1
    assert hook(w, c, "status")["artifacts"] == [] and "X-Hotswap-Container" not in open(p).read(), "an offer, not an adoption"
    assert w.e.svc.handle("hook", {"op": "offers"})["offers"][0]["path"] == p
    assert w.e.svc.hooks_reconcile(force_watch=True)["watch"]["offered"] == [], "offered once"


def test_adopted_launcher_follows_the_container_and_parks_on_offload(w):
    c = metro(w, form=False)
    p = foreign_entry(w, c)
    w.e.svc.hooks_reconcile(force_watch=True)
    w.e.svc.handle("hook", {"op": "adopt", "file": p})
    text = open(p).read()
    assert f"X-Hotswap-Container={c['id']}" in text and "Exec=" + c["path"] in text, "the installer's own entry, marked"
    original = text
    w.e.offload("metro")
    assert not os.path.exists(p) and os.path.exists(os.path.join(w.parked, c["id"], "installer-made.desktop"))
    w.e.restore("metro")
    assert open(p).read() == original, "back exactly as it was"


def test_dismissed_offer_is_not_offered_again_and_a_launcher_into_an_offloaded_container_is_flagged(w):
    c = metro(w, form=False)
    p = foreign_entry(w, c)
    w.e.svc.hooks_reconcile(force_watch=True)
    w.e.svc.handle("hook", {"op": "dismiss", "file": p})
    w.e.clock.advance(hours=0) if False else None
    w.e.svc.ctx.clear_notice("desktop_adopt_offer", c["id"])
    w.e.svc.hooks_reconcile(force_watch=True)
    assert [n for n in notices(w, "desktop_adopt_offer")] == []
    w.e.offload("metro")
    w.e.svc.hooks_reconcile(force_watch=True)
    assert notices(w, "dangling_desktop_entry"), "a foreign launcher that now points at a locked container is reported"


# ---- rebuild and the Drive copy --------------------------------------------------------------------------------------------------------------------
def test_scripts_are_copied_to_drive_meta_and_rebuild_restores_them(w):
    c = metro(w)
    cid = c["id"]
    objs = w.e.fd.all_objects(f"{w.e.area_id}/.meta/{cid}")
    assert sorted(os.path.basename(k) for k in objs) == ["form.json", "offboard.sh", "onboard.sh"]
    for ev in ("onboard", "offboard"):
        assert objs[f"{w.e.area_id}/.meta/{cid}/{ev}.sh"] == __import__("hashlib").md5(
            open(os.path.join(w.hooks, cid, ev + ".sh"), "rb").read()).hexdigest()
    # custom script too
    c2 = metro(w, "second", form=False)
    write_script(w, c2, "onboard", "#!/usr/bin/env bash\ntrue\n")
    hook(w, c2, "approve")
    assert f"{w.e.area_id}/.meta/{c2['id']}/onboard.sh" in w.e.fd.all_objects()
    # the laptop loses its hook folder AND its database; the area and Drive survive
    import shutil
    shutil.rmtree(w.hooks)
    w.e.svc.ctx.hooks._dry_logged.clear()
    w.e.lose_database()
    w.reserve()
    w.e.start()
    rep = w.e.svc.handle("rebuild", {})
    assert sorted(rep["hooks"]["restored"]) == sorted([cid, c2["id"]]), rep["hooks"]
    assert sorted(os.listdir(os.path.join(w.hooks, cid))) == ["form.json", "offboard.sh", "onboard.sh"]
    assert hook(w, cid, "status")["mode"] == "form" and all(s["approved"] for s in hook(w, cid, "status")["scripts"].values())
    st2 = hook(w, c2["id"], "status")
    assert st2["mode"] == "custom" and st2["scripts"]["onboard"]["approved"] is False, "approvals died with the database"
    assert rep["hooks"]["needs_approval"] == {c2["id"]: ["onboard.sh"]}
    assert any(n["kind"] == "hook_unapproved" for n in notices(w))
    again = w.e.svc.handle("rebuild", {})
    assert again["hooks"]["restored"] == {}, "never overwrites what is already there"


def test_offline_upload_is_retried_later(w):
    c = metro(w, form=False)
    w.e.fd.offline = True
    hook(w, c, "form", form=FORM)
    assert w.e.svc.db.one("SELECT meta_dirty FROM hooks WHERE container_id=?", (c["id"],))["meta_dirty"] == 1
    w.e.fd.offline = False
    assert w.e.svc.ctx.hooks.upload_dirty() == 1
    assert w.e.fd.all_objects(f"{w.e.area_id}/.meta/{c['id']}")


# ---- the CLI ---------------------------------------------------------------------------------------------------------------------------------------
def run_cli(w, *args, env=None):
    e = dict(os.environ, PYTHONPATH=ROOT, **(env or {}))
    return subprocess.run([sys.executable, "-m", "hotswap.cli", "--socket", w.e.paths.socket, "--json", *args], capture_output=True,
                          text=True, env=e, cwd=ROOT, timeout=60)


def test_cli_form_status_approve_log_and_the_container_variable(w):
    c = metro(w, form=False)
    fp = os.path.join(w.d, "form.json")
    json.dump(FORM, open(fp, "w"))
    r = run_cli(w, "hook", "form", c["id"], "--file", fp)
    assert r.returncode == 0, r.stderr
    st = json.loads(run_cli(w, "hook", "status", "metro").stdout)["result"]
    assert st["mode"] == "form"
    r = run_cli(w, "hook", "desktop-entry", "ensure", "--name", "Metro", "--exec", "bin/metro.sh",
                env={"HOTSWAP_CONTAINER_ID": c["id"]})
    assert r.returncode == 0 and os.path.exists(entry(w, c)), r.stderr
    r = run_cli(w, "hook", "desktop-entry", "ensure", "--name", "Metro", "--exec", "bin/metro.sh")
    assert r.returncode == 1 and "container is required" in r.stdout + r.stderr
    show = json.loads(run_cli(w, "hook", "show", "metro").stdout)["result"]
    assert show["onboard"].startswith("#!/usr/bin/env bash") and show["form"]["bin_links"][0]["name"] == "metro"
    assert json.loads(run_cli(w, "hook", "log", "metro").stdout)["ok"]
    assert json.loads(run_cli(w, "hook", "offers").stdout)["ok"]
