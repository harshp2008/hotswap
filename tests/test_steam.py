"""`hotswap steam add|remove|list` against a fake Steam library, a fake area and a fake Drive (all in the sandbox)."""
import os
import subprocess
import sys
import time

import pytest

from hotswap import steam
from hotswap.errors import HotswapError
from tests.harness.env import MB, Env

APPID = "967050"
ACF = """"AppState"
{
	"appid"		"%s"
	"name"		"Fake Game"
	"StateFlags"		"%d"
	"installdir"		"Fake Game"
	"SizeOnDisk"		"123"
}
"""


def code(fn, *a, **k):
    try:
        fn(*a, **k)
    except HotswapError as x:
        return x.code
    return None


@pytest.fixture
def s():
    env = Env(name="steam", capacity_mb=256)
    env.start()
    games = os.path.join(env.area, "Games")
    os.makedirs(games)
    root = os.path.join(env.root, "Steam")
    sa = os.path.join(root, "steamapps")
    os.makedirs(os.path.join(sa, "common"))
    with open(os.path.join(sa, "libraryfolders.vdf"), "w") as fh:
        fh.write('"libraryfolders"\n{\n\t"0"\n\t{\n\t\t"path"\t\t"%s"\n\t\t"apps"\n\t\t{\n\t\t\t"%s"\t\t"123"\n\t\t}\n\t}\n}\n'
                 % (root, APPID))
    with open(os.path.join(sa, f"appmanifest_{APPID}.acf"), "w") as fh:
        fh.write(ACF % (APPID, 4))
    game = os.path.join(sa, "common", "Fake Game")
    env.write_tree(game, {"Game.exe": 2 * MB, "data/pak0.pak": 3 * MB, "data/odd name ü.txt": b"x",
                          "bin/link": ("link", "../Game.exe"), "empty.cfg": b""}, age_days=40)
    os.chmod(os.path.join(game, "Game.exe"), 0o755)
    save = os.path.join(sa, "compatdata", APPID, "pfx", "drive_c", "users", "steamuser", "AppData", "Local", "Fake",
                        "Saved", "slot1.sav")
    os.makedirs(os.path.dirname(save))
    with open(save, "wb") as fh:
        fh.write(b"my save " * 100)

    class S:
        pass
    x = S()
    x.env, x.games, x.root, x.sa, x.game, x.save = env, games, root, sa, game, save
    x.api = lambda cmd, args: env.svc.handle(cmd, args)
    x.target = os.path.join(games, "Fake Game")
    x.old = os.path.join(sa, "common", ".hotswap-old-Fake Game")
    x.add = lambda **k: steam.add(x.api, APPID, games_dir=games, steam_root=root, say=lambda m: None, **k)
    x.remove = lambda **k: steam.remove(x.api, APPID, games_dir=games, steam_root=root, say=lambda m: None, **k)
    return x


def listing(p):
    return steam.tree_listing(p)


def test_parse_vdf_reads_nested_keys_and_escapes():
    d = steam.parse_vdf('"a"\n{\n\t"b"\t"1"\n\t// comment\n\t"c"\n\t{\n\t\t"d"\t"x \\"q\\" y"\n\t}\n}\n')
    assert d == {"a": {"b": "1", "c": {"d": 'x "q" y'}}}


def test_find_app_and_list(s):
    a = steam.find_app(APPID, s.root)
    assert a["installdir"] == "Fake Game" and a["state_flags"] == 4 and a["common"] == s.game
    assert [r["where"] for r in steam.list_apps(s.root, s.games)] == ["steam"]
    assert code(steam.find_app, "12345", s.root) == "not_found"
    assert code(steam.find_app, "../x", s.root) == "bad_args"


def test_add_moves_links_registers_syncs_and_verifies(s):
    before, save_before = listing(s.game), listing(os.path.join(s.sa, "compatdata"))
    r = s.add()
    assert os.path.islink(s.game) and os.path.realpath(s.game) == os.path.realpath(s.target)
    assert r["verified"] is True and r["files_checked"] == 4 and r["original_kept"]
    after = steam.tree_listing(s.target, skip=(".hotswap-id",))
    assert after == before == listing(s.old)
    c = s.env.container("Fake Game")
    assert c["state"] == "LOCAL" and set(s.env.files("Fake Game").values()) == {"SYNCED"}
    assert listing(os.path.join(s.sa, "compatdata")) == save_before        # saves never move
    assert [x["where"] for x in steam.list_apps(s.root, s.games)] == ["hotswap"]
    s.add()                                                                # again: nothing to do, still fine
    s.add(delete_original=True)
    assert not os.path.exists(s.old) and os.path.islink(s.game)


@pytest.mark.parametrize("why", ["downloading", "flags", "in_use", "full", "target_exists", "too_large"])
def test_add_refuses_and_leaves_the_game_alone(s, why, monkeypatch):
    before = listing(s.game)
    p = None
    if why == "downloading":
        os.makedirs(os.path.join(s.sa, "downloading", APPID, "x"))
        want = "busy"
    elif why == "flags":
        with open(os.path.join(s.sa, f"appmanifest_{APPID}.acf"), "w") as fh:
            fh.write(ACF % (APPID, 1026))
        want = "busy"
    elif why == "in_use":
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], cwd=os.path.join(s.game, "data"))
        time.sleep(0.2)
        want = "in_use"
    elif why == "full":
        monkeypatch.setattr(steam, "tree_size", lambda root: 10 << 30)
        want = "area_full"
    elif why == "too_large":
        want = "too_large"
    else:
        os.makedirs(s.target)
        want = "exists"
    try:
        assert code(s.add, max_bytes=(1 * MB if why == "too_large" else None)) == want
    finally:
        if p:
            p.kill()
            p.wait()
    assert os.path.isdir(s.game) and not os.path.islink(s.game) and listing(s.game) == before
    assert not os.path.exists(s.old) and not os.path.exists(os.path.join(s.games, ".hotswap-incoming-Fake Game"))
    assert s.env.svc.db.one("SELECT * FROM containers WHERE name='Fake Game'") is None


def test_a_copy_that_differs_moves_nothing(s, monkeypatch):
    before = listing(s.game)
    real = steam._sha
    monkeypatch.setattr(steam, "_sha", lambda p: "bad" if "hotswap-incoming" in p else real(p))
    assert code(s.add) == "copy_mismatch"
    assert listing(s.game) == before and not os.path.islink(s.game) and not os.path.exists(s.target)
    monkeypatch.setattr(steam, "_sha", real)
    s.add()                                     # the next run clears the bad copy and moves it
    assert os.path.islink(s.game)


def test_add_finishes_after_a_crash_between_rename_and_symlink(s):
    real_symlink = os.symlink

    def boom(*a, **k):
        raise KeyboardInterrupt
    os.symlink = boom
    try:
        with pytest.raises(KeyboardInterrupt):
            s.add()
    finally:
        os.symlink = real_symlink
    assert not os.path.lexists(s.game) and os.path.isdir(s.old) and os.path.isdir(s.target)
    r = s.add()
    assert os.path.islink(s.game) and r["verified"]


def test_saves_and_game_survive_offload_and_restore(s):
    save_before, game_before = listing(os.path.join(s.sa, "compatdata")), listing(s.game)
    s.add(delete_original=True)
    s.env.clock.advance(days=40)
    s.env.svc.db.exec("UPDATE containers SET last_change_seen=?, last_active=NULL, last_launch=NULL",
                      (s.env.clock.now() - 40 * 86400,))
    s.env.offload("Fake Game")
    assert s.env.container("Fake Game")["state"] == "OFFLOADED"
    assert not os.path.exists(os.path.join(s.target, "data", "pak0.pak"))
    assert listing(os.path.join(s.sa, "compatdata")) == save_before
    s.env.restore("Fake Game")
    assert s.env.container("Fake Game")["state"] == "LOCAL"
    assert steam.tree_listing(s.game + "/", skip=(".hotswap-id",)) == game_before
    assert listing(os.path.join(s.sa, "compatdata")) == save_before
    with open(s.save, "rb") as fh:
        assert fh.read() == b"my save " * 100


def test_remove_is_the_clean_reverse(s):
    before = listing(s.game)
    s.add(delete_original=True)
    r = s.remove()
    assert os.path.isdir(s.game) and not os.path.islink(s.game) and listing(s.game) == before
    assert r["area_copy_kept"] and not os.path.exists(s.target)
    assert s.env.svc.db.one("SELECT * FROM containers WHERE name='Fake Game' AND managed=1") is None
    assert [x["where"] for x in steam.list_apps(s.root, s.games)] == ["steam"]
    assert s.remove()["already"]


def test_remove_restores_an_offloaded_game_first_and_can_drop_the_area_copy(s):
    before = listing(s.game)
    s.add(delete_original=True)
    s.env.clock.advance(days=40)
    s.env.svc.db.exec("UPDATE containers SET last_change_seen=?, last_active=NULL, last_launch=NULL",
                      (s.env.clock.now() - 40 * 86400,))
    s.env.offload("Fake Game")
    assert s.env.container("Fake Game")["state"] == "OFFLOADED"
    s.remove(delete_area_copy=True)
    assert listing(s.game) == before and not os.path.islink(s.game)
    assert not os.path.exists(os.path.join(s.games, ".hotswap-old-Fake Game")) and not os.path.exists(s.target)


def test_remove_leaves_a_foreign_symlink_alone(s):
    os.rename(s.game, s.game + ".x")
    os.symlink(s.game + ".x", s.game)
    assert code(s.remove) == "refused"
    assert code(s.add) == "refused"


def test_cli_steam_add_and_list(s, capsys):
    from hotswap import cli

    class Cl:
        def request(self, cmd, args, who="user"):
            try:
                return {"ok": True, "result": s.env.svc.handle(cmd, args)}
            except HotswapError as e:
                return {"ok": False, "error": {"message": e.message, "code": e.code, "data": e.data}}
    s.env.svc.handle("status", {})
    real = s.env.svc.handle

    def handle(cmd, args=None, who="user"):
        r = real(cmd, args, who)
        if cmd == "status":
            r = dict(r, area=dict(r["area"], mount=s.env.area))
        return r
    s.env.svc.handle = handle
    a = cli._parser().parse_args(["steam", "add", APPID, "--steam-root", s.root])
    assert cli.steam_cmd(Cl(), a) == 0 and os.path.islink(s.game)
    a = cli._parser().parse_args(["steam", "list", "--steam-root", s.root])
    assert cli.steam_cmd(Cl(), a) == 0
    assert "hotswap" in capsys.readouterr().out
    a = cli._parser().parse_args(["steam", "add", "999", "--steam-root", s.root])
    assert cli.steam_cmd(Cl(), a) == 1
