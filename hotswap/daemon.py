"""hotswapd: the single writer. Loads config, takes the daemon lock, runs recovery, serves the socket, runs the worker.

Default mode is dry-run (config `mode.mode`); live needs the `go_live` flag in the database (D11).
`HOTSWAP_REMOTE_BASE` overrides `area.drive_remote` (used to point the rclone adapter at a local folder in tests).
"""
from __future__ import annotations

import argparse
import logging
import os
import signal
import socket
import sys
import threading

from . import heartbeat
from .api import ApiServer
from .config import default_config_path, load_config, resolve_paths
from .errors import HotswapError
from .lock import DaemonLock
from .rclone import RcloneRemote
from .service import Service

log = logging.getLogger("hotswapd")


def build_remote(cfg, paths):
    """The rclone remote the config describes."""
    base = os.environ.get("HOTSWAP_REMOTE_BASE") or cfg.area.drive_remote
    return RcloneRemote(base, binary=paths.rclone_binary, config=paths.rclone_config, tpslimit=cfg.sync.tpslimit,
                        transfers=cfg.sync.transfers, checkers=cfg.sync.checkers,
                        bwlimit=cfg.sync.bwlimit_while_active, probe_timeout_s=cfg.sync.probe_timeout_s,
                        contimeout_s=cfg.sync.contimeout_s, io_timeout_s=cfg.sync.io_timeout_s, retries=cfg.sync.retries,
                        low_level_retries=cfg.sync.low_level_retries, watch_after_s=cfg.sync.watch_after_s)


def wire_bwlimit(remote, svc) -> None:
    """B100: the rclone remote asks the service for the cap before every transfer (`Service.transfer_bwlimit`), so the
    cap holds only while a program runs in the area. Any other remote (the tests' fake Drive) is left as it is."""
    if isinstance(remote, RcloneRemote):
        remote.bwlimit = svc.transfer_bwlimit


def sd_notify(msg: str) -> None:
    """Send a state message to systemd when it started us (`NOTIFY_SOCKET`)."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        s.connect(addr)
        s.send(msg.encode())
        s.close()
    except OSError:
        pass


class Daemon:
    """The `hotswapd` process: locks, database, service, control socket, worker and ticks."""
    def __init__(self, config_path: str | None = None, *, remote=None, service_kwargs: dict | None = None):
        self.config_path = config_path or default_config_path()
        # live mode is only honoured when the DB carries go_live; the first load is permissive and Service re-checks
        cfg = load_config(self.config_path, live_allowed=True)
        self.paths = resolve_paths(cfg)
        self.lock = DaemonLock(self.paths.lock_file)
        # B59: the runtime-dir lock alone let a second daemon with another $XDG_RUNTIME_DIR (or lock_file) run on the
        # same database and area. A second lock beside the database itself; never on the area (an open file there
        # would make `umount` fail with "target is busy").
        self.db_lock = DaemonLock(self.paths.db + ".daemon.lock")
        self.stop_ev = threading.Event()
        self.remote = remote if remote is not None else build_remote(cfg, self.paths)
        self.cfg = cfg
        self.svc: Service | None = None
        self.api: ApiServer | None = None
        self.worker: threading.Thread | None = None
        self.beater: threading.Thread | None = None
        self.service_kwargs = service_kwargs or {}

    def start(self) -> None:
        """Take the locks, recover, and start the socket and threads."""
        self.lock.acquire()
        try:
            os.makedirs(os.path.dirname(self.paths.db), exist_ok=True)
            self.db_lock.acquire()
        except BaseException:
            self.lock.release()
            raise
        try:
            os.makedirs(os.path.dirname(self.paths.db), exist_ok=True)
            os.makedirs(self.paths.state_dir, exist_ok=True)
            self.svc = Service(self.cfg, self.paths, self.remote, config_path=self.config_path, **self.service_kwargs)
            wire_bwlimit(self.remote, self.svc)
            # D11/D33/D34: live without a fitting go-live record falls back to the safe default, and says so
            why = self.svc.ctx.check_live()
            if why:
                log.error("mode = live requested but %s: running in dry-run", why)
            # Q2: claim the area first (this refuses when another database's daemon is on it), then keep the claim
            # fresh from a thread of its own: recovery and long transfers leave no time for ticks
            self.svc.claim_area()
            self.beater = threading.Thread(target=self._beat, name="heartbeat", daemon=True)
            self.beater.start()
            self.svc.start()
            self.api = ApiServer(self.svc, self.paths.socket)
            self.api.start()
            self.worker = threading.Thread(target=self.svc.serve_jobs, args=(self.stop_ev,), name="worker", daemon=True)
            self.worker.start()
        except Exception:
            self._stop_beater()
            self.db_lock.release()
            self.lock.release()
            raise
        sd_notify("READY=1")

    def _beat(self) -> None:
        while not self.stop_ev.wait(heartbeat.BEAT_EVERY_S):
            try:
                self.svc.ctx.heartbeat.beat()
            except Exception:                                # never let the heartbeat die with a passing error
                log.exception("heartbeat failed")

    def _stop_beater(self) -> None:
        if self.beater:
            self.stop_ev.set()
            self.beater.join(10)

    def run(self) -> int:
        """Run until SIGTERM or SIGINT."""
        self.start()
        signal.signal(signal.SIGTERM, lambda *a: self.stop_ev.set())
        signal.signal(signal.SIGINT, lambda *a: self.stop_ev.set())
        self.stop_ev.wait()
        self.stop()
        return 0

    def stop(self) -> None:
        """Stop the socket and threads and release the locks."""
        self.stop_ev.set()
        if self.api:
            self.api.stop()
        if self.worker:
            self.worker.join(10)
        self._stop_beater()
        if self.svc:
            self.svc.close()
        self.db_lock.release()
        self.lock.release()


def main(argv: list[str] | None = None) -> int:
    """Entry point of the `hotswapd` command."""
    ap = argparse.ArgumentParser(prog="hotswapd", description="hotswap daemon (default mode: dry-run)")
    ap.add_argument("--config", help="config.toml path (default: $HOTSWAP_CONFIG or ~/.config/hotswap/config.toml)")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        return Daemon(a.config).run()
    except HotswapError as e:
        print(f"hotswapd: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
