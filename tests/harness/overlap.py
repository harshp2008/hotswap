"""Two syncs of one container at the same time: the daemon's own (a job on the worker) and one typed by hand. Or, with
`typed=`, another command typed by hand beside the daemon's sync: `history-restore` (B84).

`Pair` runs both on real threads of one service. The first is held at a crash point; meanwhile the file is edited and the
second is started; then the first goes on. It records how many syncs of one container ever ran at once, and everything
that was ever live on Drive.

Drive is the fake one with one thing added, as Google Drive has it: a name is not unique. An upload that found the name free
when it began, and finds it taken when it ends, leaves TWO objects of that name (hotswap then stops: `duplicate_names`).
"""
from __future__ import annotations

import os
import threading

from hotswap import faults
from hotswap.errors import Refused
from hotswap.util import md5_file

AUTO, TYPED = "auto", "typed"
# every step of a sync, in order; drive.upload_started is the moment between "is the name free?" and the transfer
POINTS = ["sync.before_upload", "history.after_op_planned", "history.after_move", "upload.after_planned",
          "drive.upload_started", "upload.after_transfer", "sync.after_upload", "manifest.after_tmp_written",
          "manifest.after_history_move", "manifest.after_rename"]
# the steps of a history-restore; drive.copy_started is the moment between "is the name free?" and the copy
RESTORE_POINTS = ["history.after_op_planned", "history.after_move", "history_restore.after_move", "drive.copy_started",
                  "manifest.after_tmp_written", "manifest.after_history_move", "manifest.after_rename"]
PATIENCE_S = 0.7          # how long the second sync gets to overtake the held one (it needs about 0.05 s)
STUCK_S = 30.0


def count_syncs(svc) -> dict:
    """Watch `sync_container`: how many run at once for one container, and the most that ever did."""
    seen = {"now": {}, "most": 0, "runs": 0}
    lock = threading.Lock()
    real = svc.sync.sync_container

    def counted(cid, **kw):
        with lock:
            seen["now"][cid] = seen["now"].get(cid, 0) + 1
            seen["most"] = max(seen["most"], seen["now"][cid])
            seen["runs"] += 1
        try:
            return real(cid, **kw)
        finally:
            with lock:
                seen["now"][cid] -= 1
    svc.sync.sync_container = counted
    return seen


def drive_like_google(fd) -> dict:
    """Names are not unique on Drive; everything that was ever live is remembered: {path: {md5}}."""
    live: dict[str, set] = {}
    upload, moveto, copyto = fd.upload, fd.moveto, fd.copyto

    def note(path):
        if not fd._exempt(path) and os.path.isfile(fd._p(path)):
            live.setdefault(path, set()).add(md5_file(fd._p(path)))

    def upload_(local, path):
        free = not fd.exists(path)
        faults.crashpoint("drive.upload_started")
        if free and fd.exists(path):
            fd.duplicates.add(path.strip("/"))
        upload(local, path)
        note(path)

    def moveto_(src, dst):
        moveto(src, dst)
        note(dst)

    def copyto_(src, dst):
        free = not fd.exists(dst)
        faults.crashpoint("drive.copy_started")
        if free and fd.exists(dst):
            fd.duplicates.add(dst.strip("/"))
        copyto(src, dst)
        note(dst)
    fd.upload, fd.moveto, fd.copyto = upload_, moveto_, copyto_
    return live


class Pair:
    """Two actions on one container, the second started while the first is stopped at a chosen point."""
    def __init__(self, e, cid: str, *, first: str, point: str, patience: float = PATIENCE_S, typed=None):
        self.typed = typed or (lambda: next(iter(e.svc.handle("sync", {"container": cid})["synced"].values())))
        self.e, self.cid, self.first, self.point, self.patience = e, cid, first, point, patience
        self.own = {o: dict(vars(o)) for o in (e.svc.sync, e.fd)}      # for undo()
        self.held, self.go = threading.Event(), threading.Event()
        self.was_held = False
        self.out: dict = {}
        self.syncs = count_syncs(e.svc)
        self.live = drive_like_google(e.fd)

    def _hook(self, name):
        if name == self.point and threading.current_thread().name == self.first and not self.was_held:
            self.was_held = True
            self.held.set()
            self.go.wait(STUCK_S)

    def _auto(self):
        """The daemon's own sync: a job, run by the worker's loop."""
        try:
            job = self.e.svc._submit("sync", self.cid, "auto", {"force": True})
        except Refused:                                       # one is waiting already (in the campaign): that one then
            self.e.svc.run_jobs()
            return
        self.e.svc.run_jobs()
        self.out[AUTO] = {"state": job.state, "result": job.result, "error": job.error}

    def _typed(self):
        try:
            self.out[TYPED] = self.typed()
        except Exception as x:                                # noqa: BLE001 - what the user would see
            self.out[TYPED] = {"raised": repr(x)}

    def run(self, between, then=None) -> "Pair":
        """`between()` is what the user does while the first sync is held (edit the file, then type `sync`); `then()` is
        what they do once the second sync is done, or is waiting, with the first one still held."""
        second = TYPED if self.first == AUTO else AUTO
        t = {n: threading.Thread(target={AUTO: self._auto, TYPED: self._typed}[n], name=n, daemon=True)
             for n in (AUTO, TYPED)}
        faults.set_hook(self._hook)
        try:
            t[self.first].start()
            while t[self.first].is_alive() and not self.held.wait(0.01):
                pass                                          # it is held, or it ended without passing the point
            between()
            t[second].start()
            t[second].join(self.patience)
            self.overtook = not t[second].is_alive()
            if then:
                then()
            self.go.set()
            for x in t.values():
                x.join(STUCK_S)
                assert not x.is_alive(), f"{x.name} is stuck: {self.out}"
        finally:
            self.go.set()
            faults.set_hook(None)
        return self

    def undo(self) -> None:
        """Take the watchers off again (the campaign goes on with the same service and Drive)."""
        for o, was in self.own.items():
            for name in ("sync_container", "upload", "moveto", "copyto"):
                if name in was:
                    setattr(o, name, was[name])
                elif name in vars(o):
                    delattr(o, name)


def in_child(e, cid: str, *, first: str, edit: dict, restore: dict | None = None) -> dict:
    """For the crash runner: both syncs under way (the first one held right after its transfer until the second has
    started), an edit in between so that the second has work too, and HOTSWAP_CRASH_AT killing the process at
    some later step of either of them. `restore`: the typed one is a history-restore with these arguments."""
    def between():
        for path, text in edit.items():
            with open(path, "w") as fh:
                fh.write(text)
        e.clock.advance(seconds=1)
    typed = (lambda: e.svc.handle("history-restore", restore)) if restore else None
    point = "history_restore.after_move" if restore and first == TYPED else "upload.after_transfer"
    p = Pair(e, cid, first=first, point=point, typed=typed).run(between)
    return {"held": p.was_held, "most": p.syncs["most"], "out": p.out}
