"""SQLite state database. WAL, synchronous=FULL, one writer (the daemon). Clients never open this file."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager

SCHEMA_VERSION = 2   # 2: file state UNVERIFIED (B47), columns xattrs and sparse (integrity campaign)

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS collections(
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  path TEXT NOT NULL UNIQUE,
  mode TEXT NOT NULL CHECK(mode IN ('dir','file')),
  created_at REAL NOT NULL,
  active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS containers(
  id TEXT PRIMARY KEY,
  collection_id INTEGER REFERENCES collections(id),
  name TEXT NOT NULL,
  path TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'dir' CHECK(kind IN ('dir','file')),
  inode INTEGER, dev INTEGER,
  drive_path TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'LOCAL' CHECK(state IN ('LOCAL','PARTIAL','OFFLOADED','RESTORING')),
  attention TEXT,
  managed INTEGER NOT NULL DEFAULT 1,
  locked INTEGER NOT NULL DEFAULT 0,
  saved_mode INTEGER,
  pinned INTEGER NOT NULL DEFAULT 0,
  pin_source TEXT,
  marker_dirty INTEGER NOT NULL DEFAULT 0,
  generation INTEGER NOT NULL DEFAULT 0,
  manifest_gen INTEGER NOT NULL DEFAULT 0,
  registered_at REAL NOT NULL,
  last_launch REAL, last_active REAL, last_restore_end REAL, restore_progress_at REAL,
  last_touch REAL, last_edit REAL, last_git REAL,
  last_change_seen REAL, last_verified REAL,
  idle_override_days REAL,
  dirs_json TEXT NOT NULL DEFAULT '[]',
  root_mtime_ns INTEGER,                              -- the container folder's own time, given back by a restore
  disp_bytes INTEGER NOT NULL DEFAULT 0,
  disp_json TEXT NOT NULL DEFAULT '[]',
  local_cfg_json TEXT NOT NULL DEFAULT '{}',
  scanned_at REAL,
  next_retry_at REAL, retry_count INTEGER NOT NULL DEFAULT 0, last_error TEXT,
  UNIQUE(path)
);

CREATE TABLE IF NOT EXISTS files(
  id INTEGER PRIMARY KEY,
  container_id TEXT NOT NULL REFERENCES containers(id) ON DELETE CASCADE,
  rel TEXT NOT NULL,
  type TEXT NOT NULL DEFAULT 'file' CHECK(type IN ('file','symlink')),
  size INTEGER NOT NULL DEFAULT 0,
  mtime_ns INTEGER NOT NULL DEFAULT 0,
  inode INTEGER NOT NULL DEFAULT 0,
  mode INTEGER NOT NULL DEFAULT 420,
  local_md5 TEXT, drive_md5 TEXT, link_target TEXT,
  state TEXT NOT NULL CHECK(state IN ('NEW','DIRTY','SYNCED','EVICTING','EVICTED','RESTORING','USER_DELETED','LOST',
                                       'UNVERIFIED')),
  verified_at REAL, deleted_at REAL, error TEXT,
  xattrs TEXT,                                        -- JSON {name: hex value} of the kept extended attributes
  sparse INTEGER NOT NULL DEFAULT 0,                  -- 1: fewer blocks than its size, restored with holes again
  UNIQUE(container_id, rel)
);
CREATE INDEX IF NOT EXISTS files_state ON files(container_id, state);

CREATE TABLE IF NOT EXISTS txns(
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL CHECK(kind IN ('EVICT','RESTORE','REMOTE_DELETE')),
  container_id TEXT,
  who TEXT NOT NULL DEFAULT 'auto',
  reason TEXT NOT NULL,
  rules TEXT NOT NULL DEFAULT '',
  planned_bytes INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL CHECK(status IN ('PLANNED','DONE','CANCELLED','FAILED','DRYRUN')),
  created_at REAL NOT NULL, finished_at REAL,
  summary TEXT, due_at REAL, params_json TEXT
);

CREATE TABLE IF NOT EXISTS plan(
  id INTEGER PRIMARY KEY,
  txn_id INTEGER NOT NULL REFERENCES txns(id) ON DELETE CASCADE,
  rel TEXT NOT NULL,
  size INTEGER NOT NULL DEFAULT 0,
  md5 TEXT,
  status TEXT NOT NULL CHECK(status IN ('PLANNED','DONE','CANCELLED')),
  note TEXT, done_at REAL
);
CREATE INDEX IF NOT EXISTS plan_txn ON plan(txn_id, status);

CREATE TABLE IF NOT EXISTS remote_ops(
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL,           -- REPLACE | REMOVE | LEFTOVER
  container_id TEXT,
  rel TEXT NOT NULL,            -- path under the area folder on the remote
  history_rel TEXT,             -- where the old copy was (or will be) moved
  status TEXT NOT NULL CHECK(status IN ('PLANNED','MOVED','DONE','CANCELLED')),
  created_at REAL NOT NULL
);

-- D70: an object hotswap is about to create on Drive, committed BEFORE the transfer and struck out in the commit that
-- records the file as SYNCED. What is left here after a crash names the only objects recovery may call its own leftovers.
CREATE TABLE IF NOT EXISTS uploads(
  rel TEXT PRIMARY KEY,         -- path under the area folder on the remote
  container_id TEXT NOT NULL,
  md5 TEXT NOT NULL,
  size INTEGER NOT NULL,
  created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS reservations(txn_id INTEGER PRIMARY KEY, bytes INTEGER NOT NULL);

CREATE TABLE IF NOT EXISTS oplog(
  id INTEGER PRIMARY KEY,
  ts REAL NOT NULL,
  who TEXT NOT NULL,
  kind TEXT NOT NULL,
  container_id TEXT,
  subject TEXT,
  summary TEXT NOT NULL,
  before_json TEXT, after_json TEXT,
  undo_json TEXT,
  undoes INTEGER,
  undone_by INTEGER,
  txn_id INTEGER
);
CREATE INDEX IF NOT EXISTS oplog_ts ON oplog(ts);

CREATE TABLE IF NOT EXISTS hooks(
  container_id TEXT PRIMARY KEY,
  enabled INTEGER NOT NULL DEFAULT 1,
  approved_onboard TEXT, approved_offboard TEXT,      -- SHA-256 of the script bytes the user approved (or the form wrote)
  applied TEXT,                                       -- 'onboard' | 'offboard': the state the reconciler last reached
  fail_count INTEGER NOT NULL DEFAULT 0, next_retry_at REAL, last_error TEXT, last_run_at REAL,
  meta_dirty INTEGER NOT NULL DEFAULT 0               -- the Drive copy under .meta/<id>/ is out of date
);

CREATE TABLE IF NOT EXISTS hook_artifacts(            -- everything the `hotswap hook` commands created, so removal never
  id INTEGER PRIMARY KEY,                             -- needs a file inside the container
  container_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN ('desktop_entry','bin_link')),
  name TEXT NOT NULL,
  path TEXT NOT NULL,
  spec_json TEXT NOT NULL DEFAULT '{}',
  on_offload TEXT NOT NULL DEFAULT 'remove',
  source TEXT NOT NULL DEFAULT 'script',              -- script | adopted
  state TEXT NOT NULL DEFAULT 'present' CHECK(state IN ('present','removed','parked','lazy')),
  parked_path TEXT,
  created_at REAL NOT NULL,
  UNIQUE(container_id, kind, name)
);

CREATE TABLE IF NOT EXISTS hook_runs(
  id INTEGER PRIMARY KEY,
  ts REAL NOT NULL, container_id TEXT NOT NULL, event TEXT NOT NULL, reason TEXT NOT NULL,
  rc INTEGER, seconds REAL, timed_out INTEGER NOT NULL DEFAULT 0, skipped TEXT, output TEXT
);

CREATE TABLE IF NOT EXISTS hook_offers(               -- launchers an installer wrote into a container: offered, never auto-adopted
  path TEXT PRIMARY KEY, container_id TEXT, state TEXT NOT NULL DEFAULT 'offered', first_seen REAL NOT NULL, mtime REAL
);

CREATE TABLE IF NOT EXISTS clock_ledger(        -- D58: steps of the wall clock that were not time passing
  id INTEGER PRIMARY KEY,
  detected_at REAL NOT NULL,
  old_time REAL NOT NULL, new_time REAL NOT NULL,  -- the clock at the last tick, and when the step was seen
  amount REAL NOT NULL,                            -- the step (negative: set back)
  counted REAL NOT NULL,                           -- what idle times use of it (0: could not be classified)
  open REAL NOT NULL,                              -- of a forward step: what no later step back has undone yet
  before_hi REAL NOT NULL, after_lo REAL NOT NULL, -- where the stretch before it ends and the one after it begins
  reason TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notices(
  id INTEGER PRIMARY KEY,
  ts REAL NOT NULL,
  kind TEXT NOT NULL,
  severity TEXT NOT NULL,
  message TEXT NOT NULL,
  container_id TEXT,
  data_json TEXT,
  delivered INTEGER NOT NULL DEFAULT 0
);
"""


class Database:
    """The one SQLite database (WAL, synchronous=FULL), shared by all threads behind a lock."""
    def __init__(self, path: str):
        self.path = path
        if path != ":memory:":
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self._depth = 0
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=5000")
        with self.tx():
            for stmt in SCHEMA.split(";"):
                if stmt.strip():
                    self.conn.execute(stmt)
            if self.get_meta("schema_version") is None:
                self.set_meta("schema_version", str(SCHEMA_VERSION))
        self._migrate()

    def _migrate(self) -> None:
        """v1 -> v2: SQLite cannot change a CHECK, so the files table is copied into the new shape in one transaction.
        Every row and id is kept; the new columns start empty."""
        if int(self.get_meta("schema_version") or SCHEMA_VERSION) >= 2:
            return
        sql = self.scalar("SELECT sql FROM sqlite_master WHERE type='table' AND name='files'", default="")
        if "UNVERIFIED" not in sql:
            create = SCHEMA[SCHEMA.index("CREATE TABLE IF NOT EXISTS files("):]
            create = create[:create.index(");") + 2].replace("IF NOT EXISTS files(", "files_v2(")
            old_cols = [r[1] for r in self.conn.execute("PRAGMA table_info(files)").fetchall()]
            cols = ",".join(old_cols)
            self.conn.execute("PRAGMA foreign_keys=OFF")
            try:
                with self.tx():
                    self.conn.execute(create)
                    self.conn.execute(f"INSERT INTO files_v2({cols}) SELECT {cols} FROM files")
                    self.conn.execute("DROP TABLE files")
                    self.conn.execute("ALTER TABLE files_v2 RENAME TO files")
                    self.conn.execute("CREATE INDEX IF NOT EXISTS files_state ON files(container_id, state)")
                    self._add_v2_container_cols()
                    self.set_meta("schema_version", "2")
            finally:
                self.conn.execute("PRAGMA foreign_keys=ON")
        else:
            with self.tx():
                self._add_v2_container_cols()
                self.set_meta("schema_version", "2")

    def _add_v2_container_cols(self) -> None:
        have = {r[1] for r in self.conn.execute("PRAGMA table_info(containers)").fetchall()}
        if "root_mtime_ns" not in have:
            self.conn.execute("ALTER TABLE containers ADD COLUMN root_mtime_ns INTEGER")

    # ---- basics ----------------------------------------------------------------------------------------------
    @contextmanager
    def tx(self):
        """One commit for everything inside (nested calls join the outer transaction)."""
        with self.lock:
            outer = self._depth == 0
            if outer:
                self.conn.execute("BEGIN IMMEDIATE")
            self._depth += 1
            try:
                yield self
            except BaseException:
                self._depth -= 1
                if outer:
                    self.conn.execute("ROLLBACK")
                raise
            else:
                self._depth -= 1
                if outer:
                    self.conn.execute("COMMIT")

    def exec(self, sql: str, args=()) -> sqlite3.Cursor:
        """Run one statement."""
        with self.lock:
            return self.conn.execute(sql, args)

    def q(self, sql: str, args=()) -> list[sqlite3.Row]:
        """All rows of a query."""
        with self.lock:
            return self.conn.execute(sql, args).fetchall()

    def one(self, sql: str, args=()):
        """The first row of a query, or None."""
        with self.lock:
            return self.conn.execute(sql, args).fetchone()

    def scalar(self, sql: str, args=(), default=None):
        """The first column of the first row, or `default` when there is none or it is NULL."""
        r = self.one(sql, args)
        return default if r is None or r[0] is None else r[0]

    def close(self) -> None:
        """Close the connection."""
        with self.lock:
            try:
                self.conn.close()
            except sqlite3.Error:
                pass

    # ---- meta ------------------------------------------------------------------------------------------------
    def get_meta(self, key: str, default=None):
        """A value from the `meta` key/value table."""
        r = self.one("SELECT value FROM meta WHERE key=?", (key,))
        return default if r is None else r[0]

    def set_meta(self, key: str, value) -> None:
        """Write a value to the `meta` table."""
        self.exec("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (key, None if value is None else str(value)))

    def get_json(self, key: str, default=None):
        """A `meta` value decoded from JSON."""
        v = self.get_meta(key)
        return default if v is None else json.loads(v)

    def set_json(self, key: str, value) -> None:
        """Write a `meta` value as JSON."""
        self.set_meta(key, json.dumps(value))

    def update(self, table: str, where_col: str, where_val, **cols) -> None:
        """Set columns on the rows where one column equals a value."""
        if not cols:
            return
        sets = ", ".join(f"{k}=?" for k in cols)
        self.exec(f"UPDATE {table} SET {sets} WHERE {where_col}=?", (*cols.values(), where_val))
