"""Test sandbox: every test area, fake Drive, DB, socket and pytest temp dir lives under one
`/tmp/hotswap-sandbox.XXXXXX` directory created by `tests/harness/sandbox.py` (with a marker naming it).
It is removed at the end of the session only if `sandbox.is_ours()` proves it is ours (prefix, owner, marker,
nothing mounted inside; `findmnt` is consulted). Nothing in the tests may touch /mnt/hotswap.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from hotswap.context import Ctx  # noqa: E402
from tests.harness import gate as _gate  # noqa: E402
from tests.harness import sandbox as _sb  # noqa: E402

SANDBOX_MARKER = _sb.MARKER


def sandbox_root() -> str:
    """One sandbox per pytest session. The path is shared through the environment, because this file is imported
    twice (as pytest's conftest and as `tests.conftest`) and a module-level dict would give two sandboxes, one
    of them never cleaned. Child processes inherit the variable and use the same directory; only the owner removes it."""
    p = os.environ.get("HOTSWAP_SANDBOX", "")
    if p.startswith(_sb.PREFIX) and os.path.isdir(p) and _sb.is_ours(p)[0]:
        return p
    p = _sb.create()
    os.environ["HOTSWAP_SANDBOX"] = p
    os.environ["HOTSWAP_SANDBOX_OWNER"] = str(os.getpid())
    return p


def pytest_configure(config):
    config.addinivalue_line("markers", f"{_gate.MARK}: the go-live gate is meant to hold this test back to dry-run")
    _gate.install(Ctx)
    # pytest's own tmp_path directories go inside the sandbox too (instead of /tmp/pytest-of-<user>)
    if not config.option.basetemp:
        config.option.basetemp = os.path.join(sandbox_root(), "pytest-tmp")
    # phase 5b: every test (and every child process) sees a throwaway HOME, XDG_DATA_HOME and XDG_RUNTIME_DIR, so a
    # launcher, a ~/.local/bin link or a hook folder can never land in the real home
    sb = sandbox_root()
    for var, sub in (("HOME", "home"), ("XDG_DATA_HOME", "xdg/data"), ("XDG_CONFIG_HOME", "xdg/config"),
                     ("XDG_STATE_HOME", "xdg/state"), ("XDG_CACHE_HOME", "xdg/cache"), ("XDG_RUNTIME_DIR", "xdg/run")):
        d = os.path.join(sb, sub)
        os.makedirs(d, mode=0o700, exist_ok=True)
        os.environ[var] = d


def pytest_runtest_logstart(nodeid, location):
    _gate.DROPS.clear()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    if report.when == "call" and report.passed and _gate.DROPS and item.get_closest_marker(_gate.MARK) is None:
        report.outcome = "failed"
        report.longrepr = _gate.complaint(_gate.DROPS)


def pytest_sessionfinish(session, exitstatus):
    p = os.environ.get("HOTSWAP_SANDBOX", "")
    if os.environ.get("HOTSWAP_SANDBOX_OWNER") != str(os.getpid()):
        return                                              # a child, or run_suite.sh (its trap removes the sandbox)
    if os.environ.get("HOTSWAP_KEEP_SANDBOX"):
        print(f"\nkeeping sandbox {p}", file=sys.stderr)
        return
    ok, why = _sb.remove(p)
    if not ok:
        print(f"\nsandbox {p} NOT removed: {why}", file=sys.stderr)


@pytest.fixture(scope="session")
def sandbox():
    return sandbox_root()


@pytest.fixture(scope="session", autouse=True)
def real_home_untouched():
    """The real ~/.local/share/applications, ~/.local/bin and hotswap folders must be identical after the run."""
    from tests.harness import realhome
    before = realhome.listing()
    yield
    after = realhome.listing()
    assert before == after, "the test run changed the REAL home:\n" + "\n".join(
        sorted(set(after.splitlines()) ^ set(before.splitlines()))[:20])
