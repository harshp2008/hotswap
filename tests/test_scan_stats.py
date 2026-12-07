"""`hotswap scan-stats <path>`: what is in a tree, read-only, without the daemon.

Everything is under pytest's tmp_path, which conftest puts inside the test sandbox.
"""
import json
import os

import pytest

from hotswap import cli
from hotswap.config import ConfigError, build


def write(root, rel, size):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as fh:
        fh.truncate(size)
    return p


def snapshot(root):
    """Everything a write would change: names, sizes, modes, modification and change times."""
    out = []
    for d, dirs, files in os.walk(root):
        for n in ["."] + dirs + files:
            st = os.lstat(os.path.join(d, n))
            out.append((os.path.relpath(os.path.join(d, n), root), st.st_size, st.st_mode, st.st_mtime_ns, st.st_ctime_ns))
    return sorted(out)


def run(capsys, *argv):
    rc = cli.main(list(argv))
    out = capsys.readouterr()
    return rc, out.out, out.err


@pytest.fixture
def tree(tmp_path):
    root = str(tmp_path / "t")
    sizes = {"empty": 0, "a": 4095, "b": 4096, "c": 65535, "d/e": 65536, "d/f": 1048576, "d/g/h": 16 * 1048576,
             "d/g/a-much-longer-file-name-than-all-the-others": 256 * 1048576}
    for rel, n in sizes.items():
        write(root, rel, n)
    os.symlink("/nonexistent/elsewhere", os.path.join(root, "link"))
    os.symlink(root, os.path.join(root, "d", "loop"))              # a followed link would never end
    return root, sizes


def test_counts_sizes_histogram_median_and_links(tree, capsys):
    root, sizes = tree
    before = snapshot(root)
    rc, out, err = run(capsys, "--json", "scan-stats", root)
    assert rc == 0, err
    r = json.loads(out)
    assert r["files"] == len(sizes) and r["total_bytes"] == sum(sizes.values())
    assert r["empty_files"] == 1 and r["symlinks"] == 2 and r["unreadable"] == 0
    assert r["histogram"] == {"<4 KB": 2, "<64 KB": 2, "<1 MB": 1, "<16 MB": 1, "<256 MB": 1, "larger": 1}
    assert r["median_bytes"] == (65535 + 65536) / 2
    assert r["longest_path"] == "d/g/a-much-longer-file-name-than-all-the-others"
    assert r["longest_path_chars"] == len(r["longest_path"])
    assert r["recommendation"] == "plain mirror is fine"
    assert snapshot(root) == before


def test_the_readable_report_shows_every_figure(tree, capsys):
    root, _ = tree
    rc, out, err = run(capsys, "scan-stats", root)
    assert rc == 0, err
    for words in ("files", "total size", "median file size", "empty files", "symlinks", "longest path", "<4 KB", "larger"):
        assert words in out
    assert out.rstrip().splitlines()[-1] == "plain mirror is fine"


@pytest.mark.parametrize("count,size,words", [
    (2001, 10, "many small files: consider packed mode"),
    (2000, 10, "plain mirror is fine"),                       # "more than 2000"
    (2001, 1048576, "plain mirror is fine"),                  # median "under 1 MB"
])
def test_recommendation_needs_both_many_files_and_a_small_median(tmp_path, capsys, count, size, words):
    root = str(tmp_path / "t")
    for i in range(count):
        write(root, f"d{i % 20}/{i}", size)
    rc, out, err = run(capsys, "scan-stats", root)
    assert rc == 0, err
    assert out.rstrip().splitlines()[-1] == words


def test_thresholds_come_from_the_config_and_from_flags(tmp_path, capsys):
    root = str(tmp_path / "t")
    for i in range(5):
        write(root, str(i), 3000)
    cfg = tmp_path / "config.toml"
    cfg.write_text("[scan_stats]\nmany_files = 4\nsmall_median_mb = 0.5\n")
    rc, out, _ = run(capsys, "scan-stats", root, "--config", str(cfg))
    assert rc == 0 and out.rstrip().splitlines()[-1] == "many small files: consider packed mode"
    rc, out, _ = run(capsys, "scan-stats", root, "--config", str(cfg), "--many-files", "5")
    assert out.rstrip().splitlines()[-1] == "plain mirror is fine"
    rc, out, _ = run(capsys, "scan-stats", root, "--config", str(cfg), "--small-median-mb", "0.001")
    assert out.rstrip().splitlines()[-1] == "plain mirror is fine"
    with pytest.raises(ConfigError):
        build({"scan_stats": {"many_files": 0}})


def test_a_single_file_an_empty_folder_and_a_missing_path(tmp_path, capsys):
    f = write(str(tmp_path), "one", 100)
    rc, out, _ = run(capsys, "--json", "scan-stats", f)
    assert rc == 0 and json.loads(out)["files"] == 1 and json.loads(out)["longest_path"] == "one"
    os.mkdir(tmp_path / "nothing")
    rc, out, _ = run(capsys, "--json", "scan-stats", str(tmp_path / "nothing"))
    assert rc == 0 and json.loads(out)["files"] == 0 and json.loads(out)["median_bytes"] == 0
    rc, _, err = run(capsys, "scan-stats", str(tmp_path / "missing"))
    assert rc == 1 and "missing" in err


def test_an_unreadable_folder_and_odd_names_are_reported_not_fatal(tmp_path, capsys):
    root = str(tmp_path / "t")
    write(root, "ok", 1)
    write(root, "shut/inside", 1)
    write(root, "a\nnewline-and-a-name-long-enough-to-be-the-longest", 1)
    with open(os.path.join(os.fsencode(root), b"bad\xff"), "wb"):
        pass
    os.chmod(os.path.join(root, "shut"), 0)
    try:
        rc, out, err = run(capsys, "scan-stats", root)
        assert rc == 0, err
        assert "1 folder(s) or entries could not be read" in out
        assert "a\\nnewline" in out and "a\nnewline" not in out
        assert out.encode("utf-8")                                  # printable on any terminal
        rc, out, _ = run(capsys, "--json", "scan-stats", root)
        assert json.loads(out)["files"] == 3 and json.loads(out)["unreadable"] == 1
    finally:
        os.chmod(os.path.join(root, "shut"), 0o755)


def test_it_needs_no_daemon_and_ignores_a_broken_default_config(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    write(str(tmp_path / "cfg" / "hotswap"), "config.toml", 0)
    (tmp_path / "cfg" / "hotswap" / "config.toml").write_text("not toml [")
    write(str(tmp_path / "t"), "one", 100)
    rc, out, err = run(capsys, "--socket", str(tmp_path / "no.sock"), "scan-stats", str(tmp_path / "t"))
    assert rc == 0 and "using the default thresholds" in err
    rc, _, err = run(capsys, "scan-stats", str(tmp_path / "t"), "--config", str(tmp_path / "cfg" / "hotswap" / "config.toml"))
    assert rc == 1 and "config" in err                              # a file named on the command line must load
