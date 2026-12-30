"""The control API: a Unix socket at $XDG_RUNTIME_DIR/hotswap.sock (mode 0600), JSON lines.

Request  : {"id": 1, "cmd": "status", "args": {...}, "who": "user"|"app"}
Response : {"id": 1, "ok": true, "result": {...}}  or  {"id": 1, "ok": false, "error": {"code","message","data"}}
Events   : after {"cmd": "subscribe"} the server also pushes {"event": "progress"|"state"|"notice"|"job", ...}

Commands: `COMMANDS` below, plus `subscribe`.
Clients never write the database, touch Drive or change locks: they only send these requests.
"""
from __future__ import annotations

import json
import os
import select
import socket
import threading

from .errors import HotswapError
from .events import Asker, asked_by

COMMANDS = ("status", "list", "tree", "register", "unregister", "keep", "unkeep", "offload", "restore", "cancel",
            "preflight", "log", "undo", "history-list", "history-restore", "rebuild",
            "touch", "resolve", "make-room", "sync", "scan", "jobs", "job", "detail", "notices", "reload", "doctor", "launch", "verify",
            "tick", "hook", "go-live")
# which `who` values a client may claim
WHO = ("user", "app", "auto")


def hung_up(conn: socket.socket) -> bool:
    """The other end is closed altogether (the program ended, or was killed). Reads nothing. A client that only finished
    sending and still listens has not hung up."""
    p = select.poll()
    p.register(conn, 0)                                     # POLLHUP and POLLERR are always reported
    return bool(p.poll(0))


class ApiServer:
    """The daemon's end of the control socket: one JSON request per line, answered by `Service.handle`."""
    def __init__(self, service, path: str):
        self.svc = service
        self.path = path
        self.sock: socket.socket | None = None
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._thread: threading.Thread | None = None

    # ---- lifecycle ----------------------------------------------------------------------------------------------
    def start(self) -> None:
        """Bind the socket (mode 0600, replacing a dead daemon's) and accept clients on a thread."""
        d = os.path.dirname(self.path)
        os.makedirs(d, exist_ok=True)
        if os.path.exists(self.path):
            # a stale socket from a dead daemon: only remove it if nobody answers
            try:
                probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                probe.settimeout(1)
                probe.connect(self.path)
                probe.close()
                raise RuntimeError(f"a daemon already listens on {self.path}")
            except (ConnectionRefusedError, FileNotFoundError, socket.timeout):
                os.unlink(self.path)
        old = os.umask(0o177)                       # the socket is created 0600 from the start
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.bind(self.path)
        finally:
            os.umask(old)
        os.chmod(self.path, 0o600)
        s.listen(16)
        s.settimeout(0.3)
        self.sock = s
        self._thread = threading.Thread(target=self._accept_loop, name="api-accept", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Stop accepting and remove the socket."""
        self._stop.set()
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
        try:
            os.unlink(self.path)
        except OSError:
            pass
        if self._thread:
            self._thread.join(2)

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            t = threading.Thread(target=self._serve, args=(conn,), name="api-conn", daemon=True)
            t.start()

    # ---- one client -----------------------------------------------------------------------------------------------
    def _serve(self, conn: socket.socket) -> None:
        f = conn.makefile("rwb", buffering=0)
        wlock = threading.Lock()
        sub = None
        pump = None

        def send(obj: dict) -> bool:
            data = (json.dumps(obj, default=str) + "\n").encode()
            with wlock:
                try:
                    f.write(data)
                    return True
                except (OSError, ValueError):
                    return False

        try:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    req = json.loads(line)
                    cmd = req["cmd"]
                except (ValueError, KeyError, TypeError):
                    send({"ok": False, "error": {"code": "bad_request", "message": "not a JSON request with a cmd", "data": {}}})
                    continue
                rid = req.get("id")
                if cmd == "subscribe":
                    if sub is None:
                        sub = self.svc.events.subscribe()
                        pump = threading.Thread(target=self._pump, args=(sub, send), daemon=True)
                        pump.start()
                    send({"id": rid, "ok": True, "result": {"subscribed": True}})
                    continue
                if cmd == "unsubscribe":
                    if sub is not None:
                        self.svc.events.unsubscribe(sub)
                        sub = None
                    send({"id": rid, "ok": True, "result": {"subscribed": False}})
                    continue
                if cmd not in COMMANDS:
                    send({"id": rid, "ok": False, "error": {"code": "unknown_command", "message": f"unknown command '{cmd}'", "data": {}}})
                    continue
                who = req.get("who", "user")
                if who not in WHO:
                    who = "user"
                if who == "auto" and not req.get("_internal"):
                    who = "user"                               # only the daemon itself acts as "auto"
                args = req.get("args") or {}
                with asked_by(Asker(lambda: hung_up(conn))) as asker:
                    try:
                        reply = {"ok": True, "result": self.svc.handle(cmd, args, who)}
                    except HotswapError as e:
                        reply = {"ok": False, "error": e.to_dict()}
                    except Exception as e:                     # never let a request kill the connection thread
                        reply = {"ok": False, "error": {"code": "internal_error", "message": repr(e), "data": {}}}
                if not send({"id": rid, **reply}) and asker.started:
                    try:
                        self.svc.note_unheard(cmd, args, who, reply)
                    except Exception:                          # the daemon is stopping: its database is closed
                        pass
        except (ConnectionError, OSError):
            pass                                              # the client went away
        finally:
            if sub is not None:
                self.svc.events.unsubscribe(sub)
            try:
                f.close()
                conn.close()
            except OSError:
                pass

    def _pump(self, q, send) -> None:
        import queue
        while not self._stop.is_set():
            try:
                ev = q.get(timeout=0.3)
            except queue.Empty:
                continue
            if not send(ev):
                break


class Client:
    """Minimal client used by the CLI and the tests."""

    def __init__(self, path: str, timeout: float = 120.0):
        self.path = path
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.s.settimeout(timeout)
        self.s.connect(path)
        self.f = self.s.makefile("rwb", buffering=0)
        self._id = 0
        self.events: list[dict] = []

    def close(self) -> None:
        """Close the connection."""
        try:
            self.f.close()
            self.s.close()
        except OSError:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    def request(self, cmd: str, args: dict | None = None, who: str = "user") -> dict:
        """Returns the response dict; events that arrive meanwhile are kept in self.events."""
        self._id += 1
        rid = self._id
        self.f.write((json.dumps({"id": rid, "cmd": cmd, "args": args or {}, "who": who}) + "\n").encode())
        while True:
            line = self.f.readline()
            if not line:
                raise ConnectionError("daemon closed the connection")
            msg = json.loads(line)
            if "event" in msg:
                self.events.append(msg)
                continue
            if msg.get("id") == rid:
                return msg

    def call(self, cmd: str, args: dict | None = None, who: str = "user"):
        """Send one command and return its result; a failed one raises `HotswapError`."""
        r = self.request(cmd, args, who)
        if not r["ok"]:
            raise HotswapError(r["error"]["message"], code=r["error"]["code"], data=r["error"].get("data"))
        return r["result"]

    def next_event(self) -> dict | None:
        """The next event of a subscription, or None when the daemon closed the connection."""
        if self.events:
            return self.events.pop(0)
        line = self.f.readline()
        return json.loads(line) if line else None
