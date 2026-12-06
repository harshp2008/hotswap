"""Event stream for clients: progress, state changes, notices, job changes. Fan-out to subscriber queues."""
from __future__ import annotations

import queue
import threading
import time


class CancelToken:
    def __init__(self):
        self._e = threading.Event()

    def cancel(self) -> None:
        self._e.set()

    @property
    def cancelled(self) -> bool:
        return self._e.is_set()


class EventBus:
    def __init__(self):
        self._subs: list[queue.Queue] = []
        self._lock = threading.Lock()
        self.history: list[dict] = []          # last 200 events, for tests and `log`-style debugging

    def subscribe(self, maxsize: int = 2000) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=maxsize)
        with self._lock:
            self._subs.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._subs:
                self._subs.remove(q)

    def emit(self, event: str, /, **data) -> dict:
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
