"""Event stream for clients: progress, state changes, notices, job changes. Fan-out to subscriber queues."""
from __future__ import annotations

import contextlib
import queue
import threading
import time


class Stopped(Exception):
    """A running transfer was ended because the one who started it asked for that."""


_stop = threading.local()


@contextlib.contextmanager
def stop_when(requested):
    """Transfers made by THIS thread inside the block end with `Stopped` once `requested()` is true (asked about once a
    second). Per thread, so that other API calls using the same remote are not affected."""
    before = getattr(_stop, "requested", None)
    _stop.requested = requested
    try:
        yield
    finally:
        _stop.requested = before


def check_stop() -> None:
    """Raise `Stopped` if this thread has been asked to stop."""
    requested = getattr(_stop, "requested", None)
    if requested is not None and requested():
        raise Stopped()


class Asker:
    """Who waits for the answer of a command. `gone()`: it went away; `started`: the command had its first turn (B94)."""

    def __init__(self, gone=None):
        self._gone = gone
        self.started = False

    def gone(self) -> bool:
        """Did the client leave before its command started?"""
        return not self.started and self._gone is not None and self._gone()


_asker = threading.local()


@contextlib.contextmanager
def asked_by(who: Asker):
    """Commands run by THIS thread inside the block were asked for by `who`."""
    before = getattr(_asker, "who", None)
    _asker.who = who
    try:
        yield who
    finally:
        _asker.who = before


def asker() -> Asker:
    """The one this thread works for; one who never goes away when nobody said (the daemon itself, a test)."""
    return getattr(_asker, "who", None) or Asker()


class CancelToken:
    """A flag that asks a running job to stop."""
    def __init__(self):
        self._e = threading.Event()

    def cancel(self) -> None:
        """Ask the job to stop."""
        self._e.set()

    @property
    def cancelled(self) -> bool:
        """Has a stop been asked for?"""
        return self._e.is_set()


class EventBus:
    """Fans daemon events out to subscribers and keeps the last few."""
    def __init__(self):
        self._subs: list[queue.Queue] = []
        self._lock = threading.Lock()
        self.history: list[dict] = []          # last 200 events, for tests and `log`-style debugging

    def subscribe(self, maxsize: int = 2000) -> queue.Queue:
        """A new queue that receives every later event."""
        q: queue.Queue = queue.Queue(maxsize=maxsize)
        with self._lock:
            self._subs.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        """Stop delivering to a queue."""
        with self._lock:
            if q in self._subs:
                self._subs.remove(q)

    def emit(self, event: str, /, **data) -> dict:
        """Send one event to every subscriber."""
        ev = {"event": event, "ts": time.time(), **data}
        with self._lock:
            self.history.append(ev)
            del self.history[:-200]
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(ev)
            except queue.Full:
                try:
                    q.get_nowait()          # slow client: drop its oldest event, never block the daemon
                    q.put_nowait(ev)
                except (queue.Empty, queue.Full):
                    pass
        return ev
