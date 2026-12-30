"""File state machine, container state rule, and the write-ahead journal (txns + plan rows).

Invariant 1: the intent (txn + every plan row) is committed in ONE database commit, and a readable copy is
written to plans/<txn>.json, before any file is touched.
Invariant 3: a plan row is marked DONE only after the file is gone (callers mark after the delete).
"""
from __future__ import annotations

import json
import os
from typing import Iterable

from .db import Database
from .errors import IllegalTransition
from .faults import crashpoint
from .util import Clock, atomic_write

NEW, DIRTY, SYNCED, EVICTING, EVICTED, RESTORING, USER_DELETED, LOST = (
    "NEW", "DIRTY", "SYNCED", "EVICTING", "EVICTED", "RESTORING", "USER_DELETED", "LOST")
# B47: present locally, but its bytes are not proven equal to the recorded hash (a re-hash failed with the stat unchanged,
# a read error, or a repair that did not finish). Never uploaded, never evicted, never taken for an edit; the container
# stays locked with ATTENTION until a restore puts the Drive copy back (the local bytes are kept aside, D40).
UNVERIFIED = "UNVERIFIED"
FILE_STATES = (NEW, DIRTY, SYNCED, EVICTING, EVICTED, RESTORING, USER_DELETED, LOST, UNVERIFIED)

# D72: the note (`files.error`) of a SYNCED row whose Drive copy an offload found missing inside a LOCKED container. The
# row stays SYNCED there (nothing is ever synced inside a lock); the first scan of the open container makes it DIRTY.
MISSING_ON_DRIVE = "missing on Drive: will be uploaded again"

# state -> states it may move to. Anything else raises IllegalTransition.
ALLOWED: dict[str, frozenset[str]] = {
    NEW: frozenset({SYNCED, USER_DELETED}),                       # NEW deleted before upload simply loses its row
    DIRTY: frozenset({SYNCED, USER_DELETED}),
    SYNCED: frozenset({DIRTY, EVICTING, USER_DELETED, RESTORING, UNVERIFIED}),   # RESTORING: failed its re-hash
    EVICTING: frozenset({EVICTED, SYNCED, DIRTY, UNVERIFIED}),
    EVICTED: frozenset({RESTORING, LOST, USER_DELETED}),
    RESTORING: frozenset({SYNCED, EVICTED, LOST, DIRTY, USER_DELETED, UNVERIFIED}),  # DIRTY: the user's file wins
                                                                         # USER_DELETED: the path became unsafe
    USER_DELETED: frozenset({SYNCED, DIRTY, RESTORING}),
    LOST: frozenset({DIRTY, EVICTED, SYNCED, RESTORING}),   # RESTORING: B55, a later restore retries it
    # never DIRTY and never EVICTING: only a restore (or a re-hash that now matches) ends it; EVICTED when it is gone
    UNVERIFIED: frozenset({RESTORING, SYNCED, EVICTED, LOST}),
}
# self transitions are no-ops and always allowed (NEW->NEW after a content change, DIRTY->DIRTY ...)


def check_transition(old: str, new: str) -> None:
    """Raise unless the file state machine allows `old` to `new`."""
    if old == new:
        return
    if new not in ALLOWED.get(old, frozenset()):
        raise IllegalTransition(f"file state {old} -> {new} is not allowed", data={"from": old, "to": new})


def container_state(counts: dict[str, int], *, restoring: bool = False) -> str:
    """Container state from per-file counts (design: "Container states").

    LOCAL: nothing absent.  PARTIAL: some files EVICTED.  OFFLOADED: every file EVICTED.
    RESTORING wins while a restore runs. LOST / USER_DELETED are not "evicted": they raise ATTENTION
    separately (the `attention` column), the base state is still computed from the evicted files.
    """
    if restoring:
        return "RESTORING"
    total = sum(counts.values())
    absent = counts.get(EVICTED, 0) + counts.get(RESTORING, 0)
    if total == 0 or absent + counts.get(UNVERIFIED, 0) == 0:
        return "LOCAL"
    if absent == total:
        return "OFFLOADED"
    return "PARTIAL"            # an UNVERIFIED file makes the container incomplete: locked until a restore (B47)


class Journal:
    """The write-ahead journal: transactions, their per-file plans, file states and space reservations."""
    def __init__(self, db: Database, clock: Clock, plans_dir: str):
        self.db = db
        self.clock = clock
        self.plans_dir = plans_dir

    # ---- file states ----------------------------------------------------------------------------------------
    def set_file_state(self, file_id: int, new: str, **cols) -> None:
        """Change a file's state, checked against the state machine."""
        row = self.db.one("SELECT state FROM files WHERE id=?", (file_id,))
        if row is None:
            raise KeyError(file_id)
        check_transition(row["state"], new)
        self.db.update("files", "id", file_id, state=new, **cols)

    def file_counts(self, container_id: str) -> dict[str, int]:
        """How many files of a container are in each state."""
        return {r["state"]: r["n"] for r in
                self.db.q("SELECT state, COUNT(*) n FROM files WHERE container_id=? GROUP BY state", (container_id,))}

    def state_counts(self, container_id: str) -> dict[str, int]:
        """D24: like file_counts, without our own root markers (.hotswap-id, .hotswap-keep). The container state is
        decided from the database rows of the user's files only, so a marker that is (or is not) on disk never makes
        a container PARTIAL."""
        return {r["state"]: r["n"] for r in self.db.q(
            "SELECT f.state, COUNT(*) n FROM files f JOIN containers c ON c.id=f.container_id WHERE f.container_id=? "
            "AND NOT (c.kind='dir' AND f.rel IN ('.hotswap-id','.hotswap-keep')) GROUP BY f.state", (container_id,))}

    def recompute_container_state(self, container_id: str) -> str:
        """Derive the container's state from its files and store it."""
        c = self.db.one("SELECT state FROM containers WHERE id=?", (container_id,))
        restoring = c["state"] == "RESTORING" and bool(self.db.one(
            "SELECT 1 FROM txns WHERE container_id=? AND kind='RESTORE' AND status='PLANNED'", (container_id,)))
        st = container_state(self.state_counts(container_id), restoring=restoring)
        self.db.update("containers", "id", container_id, state=st)
        return st

    # ---- transactions ----------------------------------------------------------------------------------------
    def begin_txn(self, kind: str, container_id: str | None, *, who: str, reason: str, rules: str,
                  rows: Iterable[tuple[str, int, str | None]], dry_run: bool = False,
                  due_at: float | None = None, params: dict | None = None) -> int:
        """Invariant 1: txn + plan rows in one commit; readable plan file written right after, before any action."""
        rows = list(rows)
        planned = sum(r[1] for r in rows)
        with self.db.tx():
            cur = self.db.exec(
                "INSERT INTO txns(kind,container_id,who,reason,rules,planned_bytes,status,created_at,due_at,params_json)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (kind, container_id, who, reason, rules, planned, "DRYRUN" if dry_run else "PLANNED",
                 self.clock.now(), due_at, json.dumps(params) if params else None))
            tid = cur.lastrowid
            self.db.conn.executemany(
                "INSERT INTO plan(txn_id,rel,size,md5,status) VALUES(?,?,?,?,'PLANNED')",
                [(tid, rel, size, md5) for rel, size, md5 in rows])
        crashpoint(f"{kind.lower()}.plan_committed")
        self._write_plan_file(tid, kind, container_id, who, reason, rules, rows, dry_run)
        crashpoint(f"{kind.lower()}.plan_file_written")
        return tid

    def _write_plan_file(self, tid, kind, container_id, who, reason, rules, rows, dry_run) -> None:
        try:
            os.makedirs(self.plans_dir, exist_ok=True)
            doc = {"txn": tid, "kind": kind, "container": container_id, "who": who, "reason": reason, "rules": rules,
                   "dry_run": dry_run, "created_at": self.clock.now(),
                   "files": [{"path": r, "size": s, "md5": m} for r, s, m in rows]}
            atomic_write(os.path.join(self.plans_dir, f"{tid}.json"), json.dumps(doc, indent=1).encode())
        except OSError:
            pass  # the DB row is the authority; the file is a readable copy

    def mark_done(self, txn_id: int, rels: list[str]) -> None:
        """Invariant 3: call only after the files are gone (offload) / in place (restore)."""
        with self.db.tx():
            self.db.conn.executemany(
                "UPDATE plan SET status='DONE', done_at=? WHERE txn_id=? AND rel=? AND status='PLANNED'",
                [(self.clock.now(), txn_id, r) for r in rels])

    def cancel_rows(self, txn_id: int, rels: list[str], note: str) -> None:
        """Mark planned rows as cancelled, with the reason."""
        with self.db.tx():
            self.db.conn.executemany(
                "UPDATE plan SET status='CANCELLED', note=? WHERE txn_id=? AND rel=? AND status='PLANNED'",
                [(note, txn_id, r) for r in rels])

    def pending_rows(self, txn_id: int) -> list:
        """The rows of a transaction still to be done."""
        return self.db.q("SELECT * FROM plan WHERE txn_id=? AND status='PLANNED' ORDER BY id", (txn_id,))

    def finish(self, txn_id: int, status: str, summary: str) -> None:
        """Close a transaction and drop its reservation."""
        assert status in ("DONE", "CANCELLED", "FAILED")
        self.db.update("txns", "id", txn_id, status=status, finished_at=self.clock.now(), summary=summary)
        self.db.exec("DELETE FROM reservations WHERE txn_id=?", (txn_id,))

    def unfinished(self, kind: str | None = None) -> list:
        """Transactions left open, for recovery."""
        q = "SELECT * FROM txns WHERE status='PLANNED'"
        a: tuple = ()
        if kind:
            q += " AND kind=?"
            a = (kind,)
        return self.db.q(q + " ORDER BY id", a)

    def reserve(self, txn_id: int, nbytes: int) -> None:
        """Hold space in the area for a transaction."""
        self.db.exec("INSERT OR REPLACE INTO reservations(txn_id,bytes) VALUES(?,?)", (txn_id, nbytes))

    def reserved_bytes(self) -> int:
        """Space held by all open transactions."""
        return int(self.db.scalar("SELECT COALESCE(SUM(bytes),0) FROM reservations", default=0))
