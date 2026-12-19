import asyncio
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

import pytest
from anyio._backends import _asyncio as anyio_asyncio
from starlette.concurrency import run_in_threadpool

from agentbus.clock import FakeClock
from agentbus.hub import db as db_module
from agentbus.hub.db import SCHEMA_VERSION, Database
from agentbus.hub.repo import Repo

TABLES = {
    "groups", "identities", "sessions", "threads", "participants", "messages", "deliveries",
    "delivery_items", "receipts", "idempotency", "blobs", "events", "messages_fts",
}  # fmt: skip


@pytest.fixture
def db(db_path: Path):
    d = Database(db_path)
    d.migrate()
    yield d
    d.close()


def test_migrate_creates_schema(db: Database):
    c = db.conn()
    names = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert names >= TABLES
    assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert c.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert c.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_migrate_is_idempotent(db_path: Path):
    for _ in range(2):
        d = Database(db_path)
        d.migrate()
        d.close()
    d = Database(db_path)
    assert d.conn().execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    d.close()


def test_migrate_refuses_unknown_version(db_path: Path):
    c = sqlite3.connect(db_path)
    c.execute("PRAGMA user_version=99")
    c.close()
    with pytest.raises(RuntimeError, match="schema version 99"):
        Database(db_path).migrate()


def _add_identity(c: sqlite3.Connection, iid: str, gid: str, name: str = "a") -> None:
    c.execute(
        "INSERT INTO identities (id, group_id, name, created_at) VALUES (?, ?, ?, 't')",
        (iid, gid, name),
    )


def _seed_thread(db: Database) -> None:
    with db.transaction() as c:
        c.execute("INSERT INTO groups VALUES ('g_1', 'default', 0, 't')")
        _add_identity(c, "i_1", "g_1")
        c.execute(
            "INSERT INTO threads (id, group_id, created_by, created_at, last_activity) "
            "VALUES ('t_1', 'g_1', 'i_1', 't', 't')"
        )


def _insert_message(db: Database, mid: str, body: str) -> int:
    with db.transaction() as c:
        cur = c.execute(
            "INSERT INTO messages (id, thread_id, group_id, from_identity, body, created_at) "
            "VALUES (?, 't_1', 'g_1', 'i_1', ?, 't')",
            (mid, body),
        )
        return cur.lastrowid


def test_migrate_backfills_pending_projection(db_path: Path, clock: FakeClock, monkeypatch):
    db = Database(db_path)
    with monkeypatch.context() as old:
        old.setattr(db_module, "SCHEMA_VERSION", 4)
        db.migrate()
    _seed_thread(db)
    acked = _insert_message(db, "m_acked", "acknowledged")
    leased = _insert_message(db, "m_leased", "leased")
    available = _insert_message(db, "m_available", "available")
    repo = Repo(db, clock)
    with db.transaction() as c:
        _add_identity(c, "i_2", "g_1", "recipient")
        _add_identity(c, "i_3", "g_1", "nonparticipant")
        c.executemany("INSERT INTO participants VALUES ('t_1', ?, 'z')", [("i_1",), ("i_2",)])
        c.execute(
            "INSERT INTO sessions (id, identity_id, token_hash, created_at, last_heartbeat) "
            "VALUES ('s_1', 'i_2', 'token', 't', 't')"
        )
        delivery = repo.create_delivery(c, "s_1", "i_2", [acked], 10)
        repo.ack_delivery(c, delivery, "i_2")
        repo.create_delivery(c, "s_1", "i_2", [leased], 10)
    db.close()

    for _ in range(2):
        db.migrate()
        assert [
            tuple(r)
            for r in db.conn().execute(
                "SELECT identity_id, thread_id, message_seq FROM pending_unacked "
                "ORDER BY message_seq"
            )
        ] == [("i_2", "t_1", leased), ("i_2", "t_1", available)]
        db.close()
    c = db.conn()
    assert [r["seq"] for r in repo.inbox(c, "i_2", None, 10)] == [available]
    clock.advance(10)
    assert [r["seq"] for r in repo.inbox(c, "i_2", "t_1", 10)] == [leased, available]
    db.close()


def test_pending_migration_rolls_back_and_retries_after_failure(db_path: Path, monkeypatch):
    db = Database(db_path)
    with monkeypatch.context() as old:
        old.setattr(db_module, "SCHEMA_VERSION", 4)
        db.migrate()
    _seed_thread(db)
    seq = _insert_message(db, "m_1", "unread while upgrading")
    with db.transaction() as c:
        _add_identity(c, "i_2", "g_1", "recipient")
        c.execute("INSERT INTO participants VALUES ('t_1', 'i_2', 'z')")
    with monkeypatch.context() as broken:
        broken.setitem(
            db_module.MIGRATIONS, 5,
            db_module.MIGRATIONS[5] + "SELECT * FROM forced_migration_failure;",
        )  # fmt: skip
        with pytest.raises(sqlite3.OperationalError, match="forced_migration_failure"):
            db.migrate()

    with closing(sqlite3.connect(db_path)) as observer:
        assert observer.execute("PRAGMA user_version").fetchone()[0] == 4
        names = {r[0] for r in observer.execute("SELECT name FROM sqlite_master")}
        assert "pending_unacked" not in names and "messages_group_created" not in names
    db.close()

    db.migrate()
    c = db.conn()
    assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert tuple(c.execute("SELECT * FROM pending_unacked").fetchone()) == ("i_2", "t_1", seq)
    db.close()


def _fts(db: Database, q: str) -> list[int]:
    rows = db.conn().execute("SELECT rowid FROM messages_fts WHERE messages_fts MATCH ?", (q,))
    return [r[0] for r in rows]


def test_fts_triggers_track_insert_update_delete(db: Database):
    _seed_thread(db)
    s1 = _insert_message(db, "m_1", "the parser drops trailing commas")
    s2 = _insert_message(db, "m_2", "looks good to me")
    assert _fts(db, "parser") == [s1]
    assert _fts(db, "good") == [s2]
    with db.transaction() as c:
        c.execute("UPDATE messages SET body = 'rewritten text' WHERE seq = ?", (s1,))
    assert _fts(db, "parser") == []
    assert _fts(db, "rewritten") == [s1]
    with db.transaction() as c:
        c.execute("DELETE FROM messages WHERE seq = ?", (s2,))
    assert _fts(db, "good") == []


def test_seq_is_monotonic_and_never_reused(db: Database):
    _seed_thread(db)
    a = _insert_message(db, "m_1", "a")
    b = _insert_message(db, "m_2", "b")
    with db.transaction() as c:
        c.execute("DELETE FROM messages WHERE seq = ?", (b,))
    assert _insert_message(db, "m_3", "c") > b > a


def test_foreign_keys_enforced(db: Database):
    with pytest.raises(sqlite3.IntegrityError), db.transaction() as c:
        _add_identity(c, "i_x", "nope")


def test_transaction_rolls_back_on_error(db: Database):
    with pytest.raises(ZeroDivisionError), db.transaction() as c:
        c.execute("INSERT INTO groups VALUES ('g_1', 'x', 0, 't')")
        1 / 0  # noqa: B018
    assert db.conn().execute("SELECT count(*) FROM groups").fetchone()[0] == 0


def test_live_name_unique_but_retired_names_reusable(db: Database):
    _seed_thread(db)
    with pytest.raises(sqlite3.IntegrityError), db.transaction() as c:
        _add_identity(c, "i_2", "g_1")
    with db.transaction() as c:
        c.execute("UPDATE identities SET retired_at = 't' WHERE id = 'i_1'")
        _add_identity(c, "i_2", "g_1")


def _conn_in_thread(db: Database) -> sqlite3.Connection:
    """Open a connection on a thread that then exits, as an idle threadpool worker does."""
    box: list[sqlite3.Connection] = []
    t = threading.Thread(target=lambda: box.append(db.conn()))
    t.start()
    t.join()
    return box[0]


def test_dead_threads_connections_are_closed(db: Database):
    # The hub's threadpool retires idle workers; their connections must not pile up, while a
    # live worker's connection, mid-transaction, is left alone.
    in_txn, pruned, done = threading.Event(), threading.Event(), threading.Event()
    seen: list[int] = []

    def live_worker() -> None:
        with db.snapshot() as c:
            seen.append(c.execute("SELECT count(*) FROM messages").fetchone()[0])
            in_txn.set()
            pruned.wait(5)
            assert c.in_transaction
            seen.append(c.execute("SELECT count(*) FROM messages").fetchone()[0])
        done.set()

    worker = threading.Thread(target=live_worker)
    worker.start()
    assert in_txn.wait(5)
    exited = [_conn_in_thread(db) for _ in range(5)]
    last = _conn_in_thread(db)  # opening it pruned the previous exited threads' connections
    pruned.set()
    worker.join(5)
    assert done.is_set() and seen == [0, 0]
    for c in exited:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            c.execute("SELECT 1")
    assert last.execute("SELECT 1").fetchone()[0] == 1  # not pruned until the next opening
    main = db.conn()  # this thread's own connection from the fixture's migrate()
    assert main.execute("SELECT 1").fetchone()[0] == 1
    assert db.connection_count() == 3  # this thread's, the worker's, and `last`


async def test_threadpool_churn_keeps_connections_bounded(db: Database, monkeypatch):
    # Concurrent calls start extra anyio workers; once idle they are stopped and replaced.
    monkeypatch.setattr(anyio_asyncio.WorkerThread, "MAX_IDLE_TIME", 0.05)

    def query() -> None:
        db.conn().execute("SELECT count(*) FROM messages").fetchone()
        time.sleep(0.01)

    for _ in range(10):
        await asyncio.gather(*(run_in_threadpool(query) for _ in range(5)))
        await asyncio.sleep(0.1)
        await run_in_threadpool(query)  # reuses one worker and stops the idle others
    # One per live worker plus at most the batch of exited ones not yet pruned.
    assert db.connection_count() <= threading.active_count() + 5
