"""Layer 1: the operation log. Readable history of every action with who / what / before / after / undo recipe.

`who` is `user` (CLI), `app` (GUI) or `auto` (the evictor). The undo recipe is a small JSON document
{"op": ..., ...args}; `Service.undo` executes it and records the undo as a new entry whose own recipe is the
inverse, so undo is itself logged and undoable. Entries are kept `log_keep_days` (365).
"""
from __future__ import annotations

import json

from .db import Database
from .util import DAY, Clock

# Kinds written to the log: register_collection mark unmark pin unpin rename move offload restore auto_offload
# quota_offload user_delete undo history_restore touch rebuild resolve hook unheard
UNDOABLE_OPS = ("rename", "move", "mark", "unmark", "pin", "unpin", "offload", "restore")


class OpLog:
    """The readable log of who did what, with the recipe to undo it."""
    def __init__(self, db: Database, clock: Clock):
        self.db = db
        self.clock = clock

    def record(self, who: str, kind: str, summary: str, *, container_id: str | None = None, subject: str | None = None,
               before=None, after=None, undo: dict | None = None, undoes: int | None = None,
               txn_id: int | None = None) -> int:
        """Add an entry and return its id."""
        cur = self.db.exec(
            "INSERT INTO oplog(ts,who,kind,container_id,subject,summary,before_json,after_json,undo_json,undoes,txn_id)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (self.clock.now(), who, kind, container_id, subject, summary,
             None if before is None else json.dumps(before), None if after is None else json.dumps(after),
             None if undo is None else json.dumps(undo), undoes, txn_id))
        return cur.lastrowid

    def get(self, entry_id: int):
        """The row of one entry, or None."""
        return self.db.one("SELECT * FROM oplog WHERE id=?", (entry_id,))

    def to_dict(self, r) -> dict:
        """An entry as the API reports it."""
        undo = json.loads(r["undo_json"]) if r["undo_json"] else None
        return {"id": r["id"], "ts": r["ts"], "who": r["who"], "kind": r["kind"], "container_id": r["container_id"],
                "subject": r["subject"], "summary": r["summary"],
                "before": json.loads(r["before_json"]) if r["before_json"] else None,
                "after": json.loads(r["after_json"]) if r["after_json"] else None,
                "undo": undo, "undoable": bool(undo) and r["undone_by"] is None,
                "undoes": r["undoes"], "undone_by": r["undone_by"], "txn_id": r["txn_id"]}

    def list(self, *, since: float | None = None, container_id: str | None = None, kind: str | None = None,
             who: str | None = None, limit: int = 200) -> list[dict]:
        """Entries, newest first, filtered by age, container, kind and who."""
        q, a = "SELECT * FROM oplog WHERE 1=1", []
        if since is not None:
            q += " AND ts>=?"
            a.append(since)
        if container_id:
            q += " AND container_id=?"
            a.append(container_id)
        if kind:
            q += " AND kind=?"
            a.append(kind)
        if who:
            q += " AND who=?"
            a.append(who)
        q += " ORDER BY id DESC LIMIT ?"
        a.append(int(limit))
        return [self.to_dict(r) for r in self.db.q(q, tuple(a))]

    def prune(self, keep_days: float) -> int:
        """Forget entries older than `keep_days`."""
        cur = self.db.exec("DELETE FROM oplog WHERE ts < ?", (self.clock.now() - keep_days * DAY,))
        return cur.rowcount
