"""The sandbox helper must never accept a directory it did not create (review: other tools share /tmp)."""
import os
import tempfile

from tests.harness import sandbox as sb


def test_create_is_ours_and_foreign_dirs_are_refused():
    p = sb.create()
    try:
        assert sb.is_ours(p) == (True, "")
        other = tempfile.mkdtemp(prefix="hotswap-sandbox.", dir="/tmp")    # right prefix, no marker
        assert sb.is_ours(other)[0] is False
        with open(os.path.join(p, sb.MARKER)) as fh, open(os.path.join(other, sb.MARKER), "w") as out:
            out.write(fh.read())                                          # copied marker names the wrong dir
        assert sb.is_ours(other) == (False, "marker does not name this directory")
        assert sb.remove(other)[0] is False and os.path.isdir(other)
        link = other + "-link"
        os.symlink(p, link)
        assert sb.is_ours(link)[0] is False
        os.unlink(link)
        os.unlink(os.path.join(other, sb.MARKER))
        os.rmdir(other)
    finally:
        assert sb.remove(p)[0] is True
    assert not os.path.exists(p)


def test_legacy_prefix_never_ours():
    assert sb.is_ours("/tmp/w11c-sandbox.abcdef")[0] is False
