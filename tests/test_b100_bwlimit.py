"""B100, found on the live install on 30 December (docs/experiments/2026-12-30-1345-unity-onto-hotswap.md): the 5 MB/s cap
`sync.bwlimit_while_active` was passed to EVERY transfer, also with no game running. DESIGN.md ("Staying out of the way")
says the cap is for while a game or editor is active; otherwise `sync.bwlimit_idle` (empty: no cap). A 20 GB restore took
over an hour instead of about 17 minutes at the measured Drive speed.

Fixed in hotswap-trust-check: the rclone remote asks the service before every transfer (`Service.transfer_bwlimit`): the
cap while a program has a file open in a managed container, `bwlimit_idle` otherwise. Nothing about what is transferred
or verified changes; only the rate.
"""
import os

from hotswap.lock import Handle
from hotswap.rclone import RcloneRemote
from tests.harness.env import Env


class Capture(RcloneRemote):
    """An RcloneRemote that records the arguments of every rclone call instead of running it."""

    def __init__(self, **kw):
        super().__init__("remote:HotSwap", **kw)
        self.calls = []

    def _run(self, args, **kw):
        self.calls.append(list(args))

        class R:
            returncode, stdout, stderr = 0, b"[]", b""
        return R()


def bw_of(args):
    """The --bwlimit value of one call, or None."""
    return args[args.index("--bwlimit") + 1] if "--bwlimit" in args else None


def every_transfer(r):
    """One call of each transfer kind; returns their --bwlimit values."""
    r.calls.clear()
    r.upload("/tmp/x", "a/x")
    r.download("a/x", "/tmp/x")
    r.upload_many("/tmp", "a", ["x"], nbytes=1)
    r.download_many("a", "/tmp", ["x"], nbytes=1)
    return [bw_of(c) for c in r.calls]


def test_a_fixed_bwlimit_string_still_works():
    assert every_transfer(Capture(bwlimit="5M")) == ["5M"] * 4
    assert every_transfer(Capture(bwlimit="")) == [None] * 4


def test_a_callable_bwlimit_is_asked_before_every_transfer():
    state = {"v": "5M"}
    r = Capture(bwlimit=lambda: state["v"])
    assert every_transfer(r) == ["5M"] * 4
    state["v"] = ""
    assert every_transfer(r) == [None] * 4


def test_a_failing_bwlimit_callable_never_stops_a_transfer():
    def boom():
        raise RuntimeError("process scan failed")
    assert every_transfer(Capture(bwlimit=boom)) == [None] * 4


def test_no_cap_with_no_program_running_and_the_cap_while_one_is():
    e = Env(name="b100", cfg={"sync": {"bwlimit_while_active": "5M", "bwlimit_idle": ""}})
    e.start()
    e.add_collection("Games")
    c = e.make("Games", "Game", {"bin/game.exe": e.data(1000)})
    assert e.svc.transfer_bwlimit() == ""                       # nothing running: Drive at full speed
    e.handles.items.append(Handle(4242, "fd", os.path.realpath(os.path.join(c["path"], "bin", "game.exe")), "game.exe", 0))
    assert e.svc.transfer_bwlimit() == "5M"                     # a game runs: transfers stay out of its way
    e.handles.clear()
    assert e.svc.transfer_bwlimit() == ""


def test_bwlimit_idle_is_used_when_set():
    e = Env(name="b100i", cfg={"sync": {"bwlimit_while_active": "5M", "bwlimit_idle": "20M"}})
    e.start()
    assert e.svc.transfer_bwlimit() == "20M"


def test_the_daemon_wires_the_rclone_remote_to_the_service(tmp_path):
    """The production path: hotswapd's RcloneRemote takes its --bwlimit from the service, not the fixed cap."""
    import hotswap.daemon as daemonmod
    e = Env(name="b100d", cfg={"sync": {"bwlimit_while_active": "5M", "bwlimit_idle": ""}})
    r = Capture(bwlimit="5M")
    calls = {}

    class Svc:
        def transfer_bwlimit(self):
            calls["asked"] = True
            return ""
    daemonmod.wire_bwlimit(r, Svc())
    assert every_transfer(r) == [None] * 4 and calls["asked"]
    fake = e.fd
    daemonmod.wire_bwlimit(fake, Svc())                          # any other remote (the fake Drive) is left alone
    assert not callable(getattr(fake, "bwlimit", None))
