"""SQLite access: one connection per thread, explicit transactions, schema migration.

The hub runs repository calls in a threadpool, so each worker thread gets its own connection.
Connections are in autocommit mode; writes go through `transaction()`, which takes the write
lock up front (BEGIN IMMEDIATE) so read-modify-write sequences can't interleave.
"""

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from importlib import resources
from pathlib import Path

# schema.sql creates version 1; each later version is one step in MIGRATIONS.
MIGRATIONS: dict[int, str] = {
    2: "ALTER TABLE blobs ADD COLUMN name TEXT;",  # optional X-Blob-Name
    3: "ALTER TABLE deliveries ADD COLUMN expiry_reported INTEGER NOT NULL DEFAULT 0;",
    # The client's wake-up mode, and the last request that wasn't a heartbeat/stream
    4: "ALTER TABLE sessions ADD COLUMN push TEXT;\n"
    "ALTER TABLE sessions ADD COLUMN last_call TEXT;",
}
SCHEMA_VERSION = max(MIGRATIONS)
BUSY_TIMEOUT_MS = 5000


class Database:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._local = threading.local()
        self._all: list[sqlite3.Connection] = []
        self._lock = threading.Lock()

    def conn(self) -> sqlite3.Connection:
        c: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if c is None:
            c = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
            c.row_factory = sqlite3.Row
            c.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
            c.execute("PRAGMA foreign_keys=ON")
            c.execute("PRAGMA synchronous=NORMAL")
            self._local.conn = c
            with self._lock:
                self._all.append(c)
        return c

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        c = self.conn()
        if c.in_transaction:  # nested use joins the outer transaction
            yield c
            return
        c.execute("BEGIN IMMEDIATE")
        try:
            yield c
        except BaseException:
            c.execute("ROLLBACK")
            raise
        else:
            c.execute("COMMIT")

    @contextmanager
    def snapshot(self) -> Iterator[sqlite3.Connection]:
        """A read transaction: every query inside sees one consistent state (WAL), without
        taking the write lock, so writers carry on meanwhile."""
        c = self.conn()
        c.execute("BEGIN")
        try:
            yield c
        finally:
            c.execute("COMMIT")

    def checkpoint(self) -> bool:
        """Fold the WAL into the main file and truncate it (keeps the on-disk shape tidy for
        backups). Returns False if a reader kept it from completing, which is harmless."""
        busy, _, _ = self.conn().execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        return busy == 0

    def migrate(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        c = self.conn()
        c.execute("PRAGMA journal_mode=WAL")
        version = c.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"database {self.path} has schema version {version}; this hub supports "
                f"up to {SCHEMA_VERSION}"
            )
        # Each step runs in its own transaction (DDL is transactional in SQLite), so a failure
        # leaves the database at the last completed version.
        if version == 0:
            schema = resources.files("agentbus.hub").joinpath("schema.sql").read_text()
            c.executescript(f"BEGIN;\n{schema}\nPRAGMA user_version=1;\nCOMMIT;")
            version = 1
        for target in range(version + 1, SCHEMA_VERSION + 1):
            c.executescript(f"BEGIN;\n{MIGRATIONS[target]}\nPRAGMA user_version={target};\nCOMMIT;")

    def close(self) -> None:
        with self._lock:
            for c in self._all:
                c.close()
            self._all.clear()
        self._local = threading.local()
