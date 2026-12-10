"""`hotswap verify` and the scratch object of a manifest that was being replaced when the daemon was killed (B81, D76).

It is PENDING_REPAIR (printed on its own line with the reason, not counted as a problem) ONLY when all three are true:
  1. it has exactly the reserved scratch name of the manifest;
  2. it lies in that container's own manifest folder;
  3. the journal has an open replace of that container's manifest.
In every other case it is EXTRA, as before.
"""
import json
import os

import pytest

from hotswap import cli
from hotswap.api import ApiServer
from tests.harness.env import Env
from tests.test_crash import child
from tests.test_integrity_verify import statuses, verify

SCRATCH = ".hotswap-manifest.json.hotswap-tmp"


def killed(at="history.after_op_planned#1", online=False):
    """g1 was killed while its manifest was replaced, and the daemon came back while Drive did not answer: the journal
    entry is still open. (With Drive up, its recovery closes it at once.)"""
    e = Env(name="pr")
    e.start()
    e.add_collection("Games")
    c = e.make("Games", "g1", {"a.bin": 3000})
    e.make("Games", "g2", {"b.bin": 3000})
    with open(os.path.join(c["path"], "new.bin"), "wb") as fh:          # a NEW file: only the manifest is replaced
        fh.write(b"new")
    e.svc.handle("scan", {})
    e.clock.advance(minutes=30)
    r = child(e, "sync", c["id"], {}, crash=at)
    assert r.returncode == -9, (r.returncode, r.stderr[-1500:])
    e.fd.offline = not online
    e.restart()
    e.start()
    e.fd.offline = False
    return e, e.svc.ctx.row(c["id"])


def base(e, c):
    return f"{e.area_id}/{c['drive_path']}"


def ops(e):
    return [(o["kind"], o["status"], o["rel"]) for o in e.svc.db.q("SELECT * FROM remote_ops WHERE status IN ('PLANNED','MOVED')")]


def of(rep, path):
    return [f for c in rep["containers"] for f in c["files"] if f["path"] == path]


@pytest.fixture
def world():
    e, c = killed()
    assert ops(e) == [("REPLACE", "PLANNED", f"{c['drive_path']}/.hotswap-manifest.json")]
    assert f"{base(e, c)}/{SCRATCH}" in e.fd.all_objects()
    return e, c


def test_all_three_are_true(world):
    e, c = world
    rep = verify(e, "g1")
    [f] = of(rep, SCRATCH)
    assert (f["status"], f["where"]) == ("PENDING_REPAIR", "drive")
    assert "manifest" in f["detail"] and "interrupted" in f["detail"]
    assert rep["ok"] and rep["problems"] == 0 and rep["counts"]["PENDING_REPAIR"] == 1
    assert "EXTRA" not in rep["counts"]


def test_verify_still_writes_nothing(world):
    e, c = world
    before = e.fd.all_objects(), "\n".join(e.svc.db.conn.iterdump())
    verify(e, "g1")
    assert (e.fd.all_objects(), "\n".join(e.svc.db.conn.iterdump())) == before


# ---- 1: the name -------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("name", [".hotswap-manifest.json.hotswap-tmp2", ".hotswap-manifest.json.HOTSWAP-TMP",
                                  "x.hotswap-manifest.json.hotswap-tmp", ".hotswap-manifest.hotswap-tmp",
                                  "a.bin.hotswap-tmp", ".hotswap-tmp"])
def test_another_name_is_extra(world, name):
    e, c = world
    e.fd.put_raw(f"{base(e, c)}/{name}", e.fd.peek(f"{base(e, c)}/{SCRATCH}"))
    e.fd.delete_raw(f"{base(e, c)}/{SCRATCH}")
    rep = verify(e, "g1")
    assert (name, "EXTRA", "drive") in statuses(rep) and not rep["ok"] and "PENDING_REPAIR" not in rep["counts"]


# ---- 2: the place ------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("folder", ["sub", "sub/deeper", ".hotswap-manifest.json"])
def test_another_folder_is_extra(world, folder):
    e, c = world
    e.fd.put_raw(f"{base(e, c)}/x{folder}/{SCRATCH}", e.fd.peek(f"{base(e, c)}/{SCRATCH}"))
    e.fd.delete_raw(f"{base(e, c)}/{SCRATCH}")
    rep = verify(e, "g1")
    assert (f"x{folder}/{SCRATCH}", "EXTRA", "drive") in statuses(rep) and not rep["ok"]
    assert "PENDING_REPAIR" not in rep["counts"]


def test_the_same_name_on_the_local_disk_is_extra(world):
    e, c = world
    with open(os.path.join(c["path"], SCRATCH), "wb") as fh:
        fh.write(b"a file of the user's")
    rep = verify(e, "g1")
    assert sorted((f["status"], f["where"]) for f in of(rep, SCRATCH)) == [("EXTRA", "local"), ("PENDING_REPAIR", "drive")]
    assert not rep["ok"]


# ---- 3: the journal -----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("change", ["status='DONE'", "status='CANCELLED'", "kind='REMOVE'", "container_id='another'",
                                    "rel=rel || '.x'", "rel=replace(rel, '.hotswap-manifest.json', 'a.bin')"])
def test_without_an_open_replace_of_that_manifest_it_is_extra(world, change):
    e, c = world
    e.svc.db.exec(f"UPDATE remote_ops SET {change} WHERE status IN ('PLANNED','MOVED')")
    rep = verify(e, "g1")
    assert (SCRATCH, "EXTRA", "drive") in statuses(rep) and not rep["ok"] and "PENDING_REPAIR" not in rep["counts"]


def test_the_open_replace_of_one_container_excuses_no_other(world):
    e, c = world
    g2 = e.svc.ctx.resolve("g2")
    e.fd.put_raw(f"{base(e, g2)}/{SCRATCH}", b"{}")
    rep = verify(e)
    by = {x["container"]: x for x in rep["containers"]}
    assert by["g1"]["ok"] and by["g1"]["counts"]["PENDING_REPAIR"] == 1
    assert not by["g2"]["ok"] and by["g2"]["counts"]["EXTRA"] == 1 and "PENDING_REPAIR" not in by["g2"]["counts"]
    assert not rep["ok"] and rep["problems"] == 1


# ---- it hides nothing else ----------------------------------------------------------------------------------------------
def test_every_other_problem_still_counts(world):
    e, c = world
    e.fd.put_raw(f"{base(e, c)}/stray.bin", b"only on Drive")
    e.fd.put_raw(f"{base(e, c)}/a.bin", b"edited on the web")
    rep = verify(e, "g1")
    got = statuses(rep)
    assert {(SCRATCH, "PENDING_REPAIR", "drive"), ("stray.bin", "EXTRA", "drive"), ("a.bin", "MISMATCH", "drive")} <= got
    assert rep["problems"] == 2 and not rep["ok"]


def test_killed_one_step_later_the_missing_manifest_is_still_a_problem():
    """After the move into history no manifest is live: that is said as before, next to the PENDING_REPAIR line."""
    e, c = killed(at="history.after_move#1")
    assert [x[0] for x in ops(e)] == ["REPLACE"]
    rep = verify(e, "g1")
    assert {(SCRATCH, "PENDING_REPAIR", "drive"), ("", "MISSING", "manifest")} <= statuses(rep)
    assert rep["problems"] == 1 and not rep["ok"]


# ---- after the repair ----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("at", ["history.after_op_planned#1", "history.after_move#1"])
def test_clean_after_the_repair(at):
    e, c = killed(at=at)
    assert verify(e, "g1")["counts"]["PENDING_REPAIR"] == 1
    for _ in range(3):
        e.clock.advance(minutes=31)
        e.svc.tick(force_scan=True)
        e.svc.run_jobs()
    assert ops(e) == [] and not [k for k in e.fd.all_objects() if k.endswith(".hotswap-tmp")]
    rep = verify(e, "g1")
    assert rep["ok"] and set(rep["counts"]) == {"OK"} and not e.fd.violations


@pytest.mark.parametrize("at", ["manifest.after_tmp_written#1", "history.after_op_planned#1"])
def test_today_with_drive_up_the_daemon_closes_the_entry_at_its_start_so_it_is_extra(at):
    """What B81 really looks like (NEEDS_DECISION in the report): the third condition is never true there."""
    e, c = killed(at=at, online=True)
    if f"{base(e, c)}/{SCRATCH}" not in e.fd.all_objects():
        pytest.fail("the start already wrote the manifest again: B81 cannot show")
    assert ops(e) == []
    rep = verify(e, "g1")
    assert (SCRATCH, "EXTRA", "drive") in statuses(rep) and not rep["ok"]


# ---- the command --------------------------------------------------------------------------------------------------------
@pytest.fixture
def served(world):
    e, c = world
    srv = ApiServer(e.svc, e.paths.socket)
    srv.start()
    yield e, c
    srv.stop()


def run(e, capsys, *args):
    rc = cli.main(["--socket", e.paths.socket, *args])
    return rc, capsys.readouterr().out


def test_the_command_exits_0_and_prints_it_on_its_own_line(served, capsys):
    e, c = served
    for args in (["verify", "g1"], ["verify", "--all"], ["verify", "g1", "--verbose"]):
        rc, out = run(e, capsys, *args)
        lines = out.splitlines()
        assert rc == 0, out
        [line] = [x for x in lines if x.startswith("PENDING_REPAIR")]
        assert f"g1/{SCRATCH}" in line and "interrupted" in line
        assert lines[-1].startswith("all verified: ") and "PENDING_REPAIR 1" in lines[-1] and "PROBLEMS" not in out
    rc, out = run(e, capsys, "--json", "verify", "g1")
    rep = json.loads(out)["result"]["result"]
    assert rc == 0 and rep["ok"] and rep["problems"] == 0


def test_the_command_exits_4_when_it_is_extra(served, capsys):
    e, c = served
    e.svc.db.exec("UPDATE remote_ops SET status='CANCELLED'")
    rc, out = run(e, capsys, "verify", "g1")
    assert rc == 4 and "PROBLEMS: 1" in out.splitlines()[-1] and f"EXTRA      drive       g1/{SCRATCH}" in out
