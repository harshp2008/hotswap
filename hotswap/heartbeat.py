"""The area heartbeat (Q2, D49): `<area>/.hotswap-daemon` says which database is working on this area.

The one-daemon lock (B59) is a file beside the database, so it cannot see a second daemon that uses ANOTHER database on
the same area. The heartbeat can: it lives on the area, holds the database path, pid, host and time, and is rewritten
at every tick and, while the worker is busy, by a thread every BEAT_EVERY_S. Nothing is ever kept open or locked on the
area (`umount` keeps working): each write is a temporary file renamed over the old one.

Rules:
  - a daemon refuses to start while a heartbeat of a different database is younger than FRESH_S;
  - before any local delete of an offload the file is read again: a fresh one of another database stops the offload;
  - another database's fresh heartbeat is never overwritten, so the daemon that took over keeps the area and the other
    one backs off (if both overwrote, whichever wrote last would delete).

Age: CLOCK_BOOTTIME on the same boot (a wall clock change cannot make a live heartbeat look stale), else the wall clock.
Observe mode writes no heartbeat (D8), and nothing is written into an area that is not mounted and identified.
"""
from __future__ import annotations

import json
import logging
import os
import socket
import stat
import threading

NAME = ".hotswap-daemon"
FRESH_S = 180.0
BEAT_EVERY_S = 20.0

log = logging.getLogger("hotswapd")


class Heartbeat:
    """A file in the area that tells a second daemon with another database that the area is in use."""
    def __init__(self, ctx):
        self.ctx = ctx
        self._lock = threading.Lock()          # the tick and the daemon's heartbeat thread

    @property
    def path(self) -> str:
        """The heartbeat file."""
        return os.path.join(self.ctx.mount, NAME)

    def _db(self) -> str:
        return os.path.realpath(self.ctx.paths.db)

    # ---- reading ---------------------------------------------------------------------------------------------------
    def other(self) -> dict | None:
        """What stands in the way of a local delete: a fresh heartbeat of another database ({"db", "pid", "host",
        "age_s"}), or a heartbeat that cannot be read ({"problem"}). None: no one else, or only a stale one."""
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        except OSError as e:
            return {"problem": e.strerror or str(e)}
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                return {"problem": "it is not a regular file"}
            data = os.read(fd, 65536)
        except OSError as e:
            return {"problem": e.strerror or str(e)}
        finally:
            os.close(fd)
        try:
            info = json.loads(data)
            db, ts = info["db"], float(info["ts"])
            if not isinstance(db, str):
                raise TypeError("db is not a path")
        except (ValueError, KeyError, TypeError):
            # not written by us (we rename a complete file into place): block only while someone is writing it
            if abs(self.ctx.clock.now() - st.st_mtime) < FRESH_S:
                return {"problem": "its content cannot be read and it was written just now"}
            return None
        if db == self._db():
            return None
        age = self._age(info, ts)
        if age >= FRESH_S:
            return None
        return {"db": db, "pid": info.get("pid"), "host": info.get("host"), "age_s": round(age, 1)}

    def _age(self, info: dict, ts: float) -> float:
        clock = self.ctx.clock
        now_up, then_up = clock.boottime(), info.get("boottime")
        if now_up is not None and isinstance(then_up, (int, float)) and info.get("boot_id") \
                and info["boot_id"] == clock.boot_id():
            return abs(now_up - then_up)
        return abs(clock.now() - ts)           # far in the future counts as old: it cannot block for ever

    def describe(self, other: dict) -> str:
        """Who holds the area, for a message."""
        if "problem" in other:
            return f"{self.path}: {other['problem']}"
        return (f"database {other['db']}, pid {other['pid']} on {other['host']}, heartbeat "
                f"{other['age_s']:.0f} s old")

    # ---- writing ---------------------------------------------------------------------------------------------------
    def beat(self) -> dict | None:
        """Rewrite our heartbeat, unless something stands there that must not be overwritten (returned). Writes nothing
        in observe mode or when the area is not the real one."""
        with self._lock:
            if not self.ctx.area.check().ok:
                return None
            other = self.other()
            if other is None and not self.ctx.observe:
                try:
                    self._write()
                except OSError as e:                # a full or read-only area: offloads must still be able to free it
                    log.warning("heartbeat %s not written: %s", self.path, e)
            return other

    def _write(self) -> None:
        clock = self.ctx.clock
        data = json.dumps({"version": 1, "db": self._db(), "pid": os.getpid(), "host": socket.gethostname(),
                           "ts": clock.now(), "boot_id": clock.boot_id(), "boottime": clock.boottime()}).encode()
        tmp = f"{self.path}.tmp{os.getpid()}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        try:
            try:
                os.write(fd, data)
            finally:
                os.close(fd)
            os.replace(tmp, self.path)             # no fsync: after a power cut any old or empty one just ages out
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
