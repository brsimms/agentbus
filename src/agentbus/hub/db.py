"""SQLite access: one connection per thread, explicit transactions, schema migration.

The hub runs repository calls in a threadpool, so each worker thread gets its own connection.
The pool stops workers that sit idle and starts new ones under load, so a new connection first
closes those whose thread has exited; otherwise each one (and its page cache) would be kept.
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
    5: """
    CREATE INDEX messages_group_created ON messages(group_id, created_at);

    CREATE TABLE pending_unacked (
        identity_id TEXT NOT NULL,
        thread_id TEXT NOT NULL,
        message_seq INTEGER NOT NULL REFERENCES messages(seq) ON DELETE CASCADE,
        PRIMARY KEY(identity_id, message_seq),
        FOREIGN KEY(thread_id, identity_id) REFERENCES participants(thread_id, identity_id)
            ON DELETE CASCADE
    ) WITHOUT ROWID;
    CREATE INDEX pending_unacked_thread ON pending_unacked(thread_id, identity_id);
    CREATE INDEX pending_unacked_message ON pending_unacked(message_seq);

    INSERT INTO pending_unacked (identity_id, thread_id, message_seq)
    SELECT p.identity_id, m.thread_id, m.seq
    FROM messages m JOIN participants p ON p.thread_id = m.thread_id
    WHERE m.from_identity != p.identity_id
      AND NOT EXISTS (SELECT 1 FROM receipts r
                      WHERE r.message_seq = m.seq AND r.identity_id = p.identity_id);

    CREATE TRIGGER pending_unacked_message_insert AFTER INSERT ON messages BEGIN
        INSERT INTO pending_unacked (identity_id, thread_id, message_seq)
        SELECT identity_id, new.thread_id, new.seq FROM participants
        WHERE thread_id = new.thread_id AND identity_id != new.from_identity;
    END;

    -- Joining includes the thread's history, while receipts still apply after a rejoin.
    CREATE TRIGGER pending_unacked_participant_insert AFTER INSERT ON participants BEGIN
        INSERT INTO pending_unacked (identity_id, thread_id, message_seq)
        SELECT new.identity_id, new.thread_id, m.seq FROM messages m
        WHERE m.thread_id = new.thread_id AND m.from_identity != new.identity_id
          AND NOT EXISTS (SELECT 1 FROM receipts r
                          WHERE r.message_seq = m.seq AND r.identity_id = new.identity_id);
    END;

    -- Only archive/delete removes receipts; it also removes the matching messages.
    CREATE TRIGGER pending_unacked_receipt_insert AFTER INSERT ON receipts BEGIN
        DELETE FROM pending_unacked WHERE identity_id = new.identity_id
                                     AND message_seq = new.message_seq;
    END;
    """,
}
SCHEMA_VERSION = max(MIGRATIONS)
BUSY_TIMEOUT_MS = 5000


class Database:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._local = threading.local()
        # Every open connection with the thread that owns it, so close() and pruning can reach it
        self._all: list[tuple[threading.Thread, sqlite3.Connection]] = []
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
                self._prune_dead()
                self._all.append((threading.current_thread(), c))
        return c

    def _prune_dead(self) -> None:
        """Close the connections of threads that have exited. Nothing else can use them: a
        connection is only handed out to the thread that opened it."""
        live = []
        for owner, c in self._all:
            if owner.is_alive():
                live.append((owner, c))
            else:
                c.close()
        self._all = live

    def connection_count(self) -> int:
        """Open connections, including those of exited threads not yet pruned."""
        with self._lock:
            return len(self._all)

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
            for _, c in self._all:
                c.close()
            self._all.clear()
        self._local = threading.local()
