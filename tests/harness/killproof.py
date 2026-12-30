"""What is left of a real-daemon kill test that failed (tests/test_integrity_daemon_kill.py).

The suite removes its sandbox when it ends, so a failing case used to lose everything but its one-line message. Inside
`keeping(w, label)` a failure writes a report into a sandbox of its own, `/tmp/hotswap-sandbox.XXXXXX/evidence.txt` (what
`verify` says, the journal, the Drive listing, the daemon's log, the traceback), moves the whole case there (`world/`:
area, Drive folder, database) once its daemon is stopped, and puts the path into the assertion message.
`scripts/clean_sandboxes.sh` removes such a sandbox when it is no longer needed.
"""
from __future__ import annotations

import contextlib
import json
import os
import signal
import sqlite3
import subprocess
import time
import traceback

from tests.harness import sandbox

JOURNAL = ("containers", "files", "txns", "plan", "remote_ops", "uploads", "notices", "oplog")


def stop(w: dict) -> None:
    """The end of every case, good or bad: no daemon is left behind."""
    p = w.get("proc")
    if p is not None and p.poll() is None:
        p.send_signal(signal.SIGTERM)
        try:
            p.wait(10)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait(10)


def journal_rows(db_path: str) -> str:
    """The journal of a database as text, for an evidence report."""
    out = []
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        for table in JOURNAL:
            rows = conn.execute(f"SELECT * FROM {table} ORDER BY rowid DESC LIMIT 60").fetchall()
            out.append(f"-- {table}: {len(rows)} row(s), newest first")
            out += [json.dumps(dict(r), default=str) for r in rows]
        conn.close()
    except sqlite3.Error as x:
        out.append(f"-- could not be read: {x!r}")
    return "\n".join(out)


def listing(root: str) -> str:
    """A tree as text, for an evidence report."""
    out = []
    for dp, dirs, files in os.walk(root):
        for n in sorted(dirs + files):
            p = os.path.join(dp, n)
            try:
                st = os.lstat(p)
                out.append(f"{st.st_mode:o} {st.st_size:>9} {time.strftime('%H:%M:%S', time.localtime(st.st_mtime))} {os.path.relpath(p, root)}")
            except OSError as x:
                out.append(f"? {os.path.relpath(p, root)} {x}")
    return "\n".join(out)


def _tail(path: str, n: int = 8000) -> str:
    try:
        with open(path, errors="replace") as fh:
            return fh.read()[-n:]
    except OSError as x:
        return repr(x)


def write_report(w: dict, label: str, exc: BaseException) -> str:
    """Asks the daemon first (it may be dead: then that is the answer). Returns the path of the report."""
    home = sandbox.create()
    path = os.path.join(home, "evidence.txt")
    ask = w.get("cli")
    parts = [("what failed", f"{label} at {time.strftime('%Y-%m-%d %H:%M:%S')}\n" +
              "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))]
    for cmd in (("verify", "hotswap-trial"), ("detail", "hotswap-trial"), ("status",), ("jobs",)):
        try:
            rc, out = ask(w, *cmd, timeout=60) if ask else (None, "no daemon was started")
            text = f"exit {rc}\n{json.dumps(out, indent=1, default=str)}"
        except Exception as x:                               # noqa: BLE001 - whatever it is, it belongs in the report
            text = repr(x)
        parts.append(("hotswap " + " ".join(cmd), text))
    base = w.get("base", "")
    parts += [("journal", journal_rows(os.path.join(base, "st", "state.db"))),
              ("Drive folder", listing(os.path.join(base, "drive"))), ("area", listing(os.path.join(base, "area"))),
              ("daemon.log", _tail(os.path.join(base, "daemon.log")))]
    with open(path, "w") as fh:
        for title, text in parts:
            fh.write(f"===== {title} =====\n{text}\n\n")
    return path


@contextlib.contextmanager
def keeping(w: dict, label: str, *, leave_running: bool = False):
    """`leave_running`: after a good end the daemon goes on (the caller has more to do with it)."""
    good = False
    try:
        yield
        good = True
    except KeyboardInterrupt:
        stop(w)
        raise
    except BaseException as x:                               # noqa: BLE001 - pytest.fail is not an Exception
        if getattr(x, "kept_evidence", None):                # an inner `keeping` has it already
            raise
        path = write_report(w, label, x)
        stop(w)
        kept = os.path.join(os.path.dirname(path), "world")
        try:
            os.rename(w["base"], kept)                       # both under /tmp; works on locked (0000) folders too
        except (OSError, KeyError) as y:
            kept = f"not kept: {y!r}"
        err = AssertionError(f"{label}: {str(x)[:1500]}\n  evidence: {path}\n  sandbox kept: {kept}")
        err.kept_evidence = path
        raise err from x
    finally:
        if not (good and leave_running):
            stop(w)
