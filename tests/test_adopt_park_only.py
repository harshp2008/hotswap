"""D38: an adopted launcher can only be parked. An installer's file cannot be regenerated, so hotswap never deletes it.

Throwaway XDG_DATA_HOME / XDG_RUNTIME_DIR (the `w` fixture of test_decisions_unadopt).
"""
import os

import pytest

from hotswap import cli
from hotswap.errors import Refused
from hotswap.hook_form import validate_form
from tests.test_decisions_unadopt import adopt, assert_as_the_installer_left_it, installer, read, w  # noqa: F401
from tests.test_golive import xdg  # noqa: F401
from tests.test_hooks import metro, notices


def row(w, c):
    return w.e.svc.db.one("SELECT * FROM hook_artifacts WHERE container_id=? AND source='adopted'", (c["id"],))


def stored_as_remove(w, c):
    """What a database written before D38 can hold."""
    w.e.svc.db.exec("UPDATE hook_artifacts SET on_offload='remove' WHERE container_id=? AND source='adopted'", (c["id"],))


def test_adopt_with_remove_is_refused_and_says_why(w):
    c = metro(w, form=False)
    p, data = installer(w, c)
    with pytest.raises(Refused) as e:
        adopt(w, p, on_offload="remove")
    assert e.value.code == "bad_request"
    for words in ("only park", "cannot be regenerated"):
        assert words in e.value.message
    assert_as_the_installer_left_it(p, data)
    assert row(w, c) is None


def test_adopt_still_parks_and_gives_the_file_back(w):
    c = metro(w, form=False)
    p, _ = installer(w, c)
    assert adopt(w, p)["on_offload"] == "park"
    adopted = read(p)
    w.e.offload(c["id"])
    assert not os.path.exists(p) and read(row(w, c)["parked_path"]) == adopted
    w.e.restore(c["id"])
    assert read(p) == adopted


def test_a_stored_remove_is_migrated_to_park_at_start_with_a_notice(w):
    c = metro(w, form=False)
    p, _ = installer(w, c)
    adopt(w, p)
    adopted = read(p)
    stored_as_remove(w, c)
    w.e.restart()
    w.e.start()
    assert row(w, c)["on_offload"] == "park"
    said = [n for n in notices(w) if n["kind"] == "adopt_policy_migrated"]
    assert len(said) == 1 and "metro.desktop" in said[0]["message"] and "parked" in said[0]["message"]
    w.e.offload(c["id"])
    assert read(row(w, c)["parked_path"]) == adopted


def test_migration_says_when_the_file_was_already_deleted(w):
    c = metro(w, form=False)
    p, _ = installer(w, c)
    adopt(w, p)
    stored_as_remove(w, c)
    os.unlink(p)                                                    # what an offload with `remove` did
    w.e.svc.db.exec("UPDATE hook_artifacts SET state='removed' WHERE container_id=?", (c["id"],))
    w.e.restart()
    w.e.start()
    assert row(w, c)["on_offload"] == "park"
    said = [n["message"] for n in notices(w) if n["kind"] == "adopt_policy_migrated"]
    assert "already deleted" in said[0] and "cannot be recreated" in said[0]
    assert not os.path.exists(p)


def test_an_unmigrated_remove_is_still_never_deleted(w):
    c = metro(w, form=False)
    p, _ = installer(w, c)
    adopt(w, p)
    adopted = read(p)
    stored_as_remove(w, c)                                          # no restart, so no migration
    w.e.offload(c["id"])
    assert not os.path.exists(p) and read(row(w, c)["parked_path"]) == adopted


def test_generated_launchers_keep_all_three_choices():
    for on in ("remove", "park", "restore_on_launch"):
        f = validate_form({"desktop_entries": [{"name": "Metro", "exec": "bin/metro.sh", "on_offload": on}]})
        assert f["desktop_entries"][0]["on_offload"] == on


def test_the_cli_help_says_park_only(capsys):
    with pytest.raises(SystemExit):
        cli.main(["hook", "adopt", "--help"])
    out = " ".join(capsys.readouterr().out.split())
    assert "only park is allowed" in out
