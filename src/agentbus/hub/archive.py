"""Archiving old rows out of the operational database.

The data is the audit log, so nothing is pruned: rows older than a cutoff are written to JSONL
files and only then deleted. What moves out:

- events older than the cutoff;
- sessions that ended before the cutoff, with all their deliveries (settled by definition:
  ending a session cancels its open leases), delivery items, and idempotency records;
- **closed** threads idle since before the cutoff, with their participants, messages (the FTS
  triggers keep the index in step), receipts, and the delivery items pointing at them.

Never: receipts of messages that stay (deleting them would resurrect unread messages), open
threads, identities, groups, live sessions, or blobs (unreferenced ones are only listed).

Two phases, so the write lock is held only briefly: A selects the rows in a
read snapshot and writes them, with a manifest, to `<archive dir>/<ts>-<random>.partial/`
(fsynced, directory entry included); B is a short write transaction that runs the same selection
again and requires it to match the dump exactly, deletes exactly those rows, and records an
`admin` event. One archive runs at a time. Then the
directory is renamed to `<ts>/`. A `.partial` directory left behind holds rows that may already
be deleted: never remove one without checking.

Scopes share the same path: one group, named threads, or a whole group
(`delete_group`, which also takes identities, blobs and the group row), and `dump=False`, which
skips the files and records the removal as a delete.
"""

import contextlib
import hashlib
import json
import os
import secrets
import shutil
import sqlite3
import stat
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

from agentbus.clock import to_iso
from agentbus.hub.activity import publish_unread
from agentbus.hub.blobs import blob_path
from agentbus.hub.db import SCHEMA_VERSION
from agentbus.hub.errors import ApiError
from agentbus.hub.state import Hub

TABLES = (
    "events", "sessions", "deliveries", "delivery_items", "idempotency",
    "threads", "participants", "messages", "receipts",
)  # fmt: skip
# A group delete also takes what only a whole group can lose.
GROUP_TABLES = (*TABLES, "blobs", "identities", "groups")
THREADS_LISTED = 200  # threads named in a preview; `threads_truncated` says if there are more
# Columns a live agent's heartbeat changes. A forced group delete compares sessions and
# identities without them, or a busy group would `retry` forever.
_HEARTBEAT_COLUMNS = {"sessions": ("last_heartbeat", "last_call"), "identities": ("last_seen",)}


@dataclass(frozen=True)
class Scope:
    """What one archive or delete covers. Age only is the original hub-wide archive."""

    older_than_days: float | None = None
    group: str | None = None
    group_id: str | None = None
    threads: tuple[str, ...] = ()
    include_open: bool = False
    whole_group: bool = False

    def public(self) -> dict[str, Any]:
        return {
            "older_than_days": self.older_than_days, "group": self.group,
            "threads": list(self.threads), "include_open": self.include_open,
            "whole_group": self.whole_group,
        }  # fmt: skip

    def tables(self) -> tuple[str, ...]:
        return GROUP_TABLES if self.whole_group else TABLES


@dataclass
class Selection:
    rows: dict[str, list[dict[str, Any]]] = field(default_factory=dict)

    def counts(self, tables: tuple[str, ...] = TABLES) -> dict[str, int]:
        return {t: len(self.rows.get(t, [])) for t in tables}


def _rows(c: sqlite3.Connection, sql: str, params: Any = ()) -> list[dict[str, Any]]:
    return [dict(r) for r in c.execute(sql, params).fetchall()]


@dataclass(frozen=True)
class _Sql:
    """The selection as subqueries, not bound key lists: a backlog can exceed SQLite's variable
    limit (SQLITE_LIMIT_VARIABLE_NUMBER), and that's exactly when archiving is needed.
    Named threads travel as one JSON parameter for the same reason."""

    threads: str
    sessions: str
    events: str  # a WHERE condition on events

    @property
    def deliveries(self) -> str:
        return f"SELECT id FROM deliveries WHERE session_id IN ({self.sessions})"

    @property
    def messages(self) -> str:
        return f"SELECT seq FROM messages WHERE thread_id IN ({self.threads})"


_GROUP_IDENTITIES = "SELECT id FROM identities WHERE group_id = :group_id"


def _sql(scope: Scope) -> _Sql:
    if scope.whole_group:
        return _Sql(
            threads="SELECT id FROM threads WHERE group_id = :group_id",
            sessions=f"SELECT id FROM sessions WHERE identity_id IN ({_GROUP_IDENTITIES})",
            events="group_id = :group_id",
        )
    conds = [] if scope.include_open else ["status = 'closed'"]
    if scope.threads:
        conds.append("id IN (SELECT value FROM json_each(:threads))")
    else:
        conds.append("last_activity < :cutoff")
    if scope.group_id:
        conds.append("group_id = :group_id")
    threads = "SELECT id FROM threads WHERE " + " AND ".join(conds)
    if scope.threads:  # exactly those threads: no events, no sessions
        return _Sql(threads=threads, sessions="SELECT id FROM sessions WHERE 0", events="0")
    sessions = "SELECT id FROM sessions WHERE ended_at IS NOT NULL AND ended_at < :cutoff"
    events = "ts < :cutoff"
    if scope.group_id:
        sessions += f" AND identity_id IN ({_GROUP_IDENTITIES})"
        events += " AND group_id = :group_id"
    return _Sql(threads=threads, sessions=sessions, events=events)


def select(c: sqlite3.Connection, scope: Scope, p: dict[str, Any]) -> Selection:
    """Everything that would move out (call inside one snapshot or transaction)."""
    q = _sql(scope)
    sel = Selection()
    sel.rows["events"] = _rows(c, f"SELECT * FROM events WHERE {q.events} ORDER BY seq", p)
    sel.rows["sessions"] = _rows(
        c, f"SELECT * FROM sessions WHERE id IN ({q.sessions}) ORDER BY id", p
    )
    sel.rows["deliveries"] = _rows(
        c, f"SELECT * FROM deliveries WHERE id IN ({q.deliveries}) ORDER BY id", p
    )
    scopes = q.sessions
    if scope.whole_group:  # admin-as-human sends are keyed per identity (`admin:<id>`)
        scopes += f" UNION SELECT 'admin:' || id FROM ({_GROUP_IDENTITIES})"
    sel.rows["idempotency"] = _rows(
        c,
        f"SELECT * FROM idempotency WHERE session_id IN ({scopes}) ORDER BY session_id, key",
        p,
    )
    sel.rows["threads"] = _rows(
        c, f"SELECT * FROM threads WHERE id IN ({q.threads}) ORDER BY id", p
    )
    sel.rows["participants"] = _rows(
        c,
        f"SELECT * FROM participants WHERE thread_id IN ({q.threads}) "
        "ORDER BY thread_id, identity_id",
        p,
    )
    sel.rows["messages"] = _rows(
        c, f"SELECT * FROM messages WHERE seq IN ({q.messages}) ORDER BY seq", p
    )
    sel.rows["receipts"] = _rows(
        c,
        f"SELECT * FROM receipts WHERE message_seq IN ({q.messages}) "
        "ORDER BY message_seq, identity_id",
        p,
    )
    sel.rows["delivery_items"] = _rows(
        c,
        f"SELECT * FROM delivery_items WHERE delivery_id IN ({q.deliveries}) "
        f"OR message_seq IN ({q.messages}) ORDER BY delivery_id, message_seq",
        p,
    )
    if scope.whole_group:
        sel.rows["blobs"] = _rows(
            c, "SELECT * FROM blobs WHERE group_id = :group_id ORDER BY id", p
        )
        sel.rows["identities"] = _rows(
            c, "SELECT * FROM identities WHERE group_id = :group_id ORDER BY id", p
        )
        sel.rows["groups"] = _rows(c, "SELECT * FROM groups WHERE id = :group_id", p)
    return sel


def _comparable(sel: Selection, scope: Scope) -> dict[str, list[dict[str, Any]]]:
    if not scope.whole_group:
        return sel.rows  # exact, row for row
    out = dict(sel.rows)
    for table, columns in _HEARTBEAT_COLUMNS.items():
        out[table] = [{k: v for k, v in r.items() if k not in columns} for r in sel.rows[table]]
    return out


def _details(hub: Hub, c: sqlite3.Connection, scope: Scope, p: dict[str, Any]) -> dict[str, Any]:
    """What the preview shows beyond counts: which threads, what's unread in them, live leases,
    and what stays."""
    q = _sql(scope)
    out: dict[str, Any] = {}
    unread: dict[str, int] = {}
    for r in c.execute(
        f"""SELECT i.name, count(*) AS n FROM messages m
            JOIN participants pa ON pa.thread_id = m.thread_id
            JOIN identities i ON i.id = pa.identity_id
            WHERE m.thread_id IN ({q.threads}) AND m.from_identity != pa.identity_id
              AND NOT EXISTS (SELECT 1 FROM receipts r
                              WHERE r.message_seq = m.seq AND r.identity_id = pa.identity_id)
            GROUP BY i.name ORDER BY i.name""",
        p,
    ):
        unread[r["name"]] = r["n"]
    out["unread_in_selected_threads"] = unread
    listed = _rows(
        c,
        f"""SELECT t.id, g.name AS "group", t.title, t.status, t.last_activity,
                   (SELECT count(*) FROM messages m WHERE m.thread_id = t.id) AS message_count
            FROM threads t JOIN groups g ON g.id = t.group_id
            WHERE t.id IN ({q.threads})
            ORDER BY t.last_activity DESC, t.id DESC LIMIT {THREADS_LISTED + 1}""",
        p,
    )
    out["threads"] = listed[:THREADS_LISTED]
    out["threads_truncated"] = len(listed) > THREADS_LISTED
    out["live_leases"] = c.execute(
        f"""SELECT count(DISTINCT d.id) FROM deliveries d
            JOIN delivery_items di ON di.delivery_id = d.id
            WHERE di.message_seq IN ({q.messages}) AND d.acked_at IS NULL
              AND d.cancelled_at IS NULL AND d.lease_expires > :now""",
        p | {"now": hub.repo.now()},
    ).fetchone()[0]
    out["skipped_open_threads"] = (
        [r["id"] for r in c.execute(
            "SELECT id FROM threads WHERE status = 'open' "
            "AND id IN (SELECT value FROM json_each(:threads)) ORDER BY id", p)]
        if scope.threads and not scope.include_open else []
    )  # fmt: skip
    out["idle_open_threads"] = (
        c.execute(
            "SELECT count(*) FROM threads WHERE status = 'open' AND last_activity < :cutoff "
            "AND (:group_id IS NULL OR group_id = :group_id)",
            p,
        ).fetchone()[0]
        if scope.older_than_days is not None and not scope.include_open else 0
    )  # fmt: skip
    if scope.whole_group:
        out["unreferenced_blobs"] = []  # the group's blobs go with it
        out["blob_bytes"] = c.execute(
            "SELECT coalesce(sum(size), 0) FROM blobs WHERE group_id = :group_id", p
        ).fetchone()[0]
    else:
        still_referenced: set[str] = set()
        for m in c.execute(f"SELECT refs FROM messages WHERE seq NOT IN ({q.messages})", p):
            still_referenced.update(json.loads(m["refs"]))
        out["unreferenced_blobs"] = [
            b["id"] for b in c.execute("SELECT id FROM blobs ORDER BY created_at")
            if b["id"] not in still_referenced
        ]  # fmt: skip
    return out


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_file(path: Path, data: bytes) -> str:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    return hashlib.sha256(data).hexdigest()


def _write_files(
    partial: Path, sel: Selection, manifest: dict[str, Any], hub: Hub, scope: Scope
) -> None:
    """Write the dump into `partial` (created by the caller) and fsync it. A group delete also
    copies the group's blob files: they're removed after the commit either way."""
    hashes = {}
    for table in scope.tables():
        data = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in sel.rows[table])
        hashes[f"{table}.jsonl"] = _write_file(partial / f"{table}.jsonl", data.encode())
    if scope.whole_group:
        (partial / "blobs").mkdir(mode=0o700)
        missing = []
        for b in sel.rows["blobs"]:
            src = blob_path(hub, b["group_id"], b["id"])
            try:
                data = src.read_bytes()
            except FileNotFoundError:
                missing.append(b["id"])
                continue
            hashes[f"blobs/{b['id']}"] = _write_file(partial / "blobs" / b["id"], data)
        manifest["missing_blob_files"] = missing
        _fsync_dir(partial / "blobs")
    manifest["files"] = hashes
    _write_file(partial / "manifest.json", (json.dumps(manifest, indent=2) + "\n").encode())
    _fsync_dir(partial)


def _delete(c: sqlite3.Connection, sel: Selection) -> None:
    """In foreign-key order (schema.sql): what points at a row goes before the row."""
    rows = sel.rows
    c.executemany(
        "DELETE FROM delivery_items WHERE delivery_id = ? AND message_seq = ?",
        [(r["delivery_id"], r["message_seq"]) for r in rows["delivery_items"]],
    )
    c.executemany(
        "DELETE FROM receipts WHERE message_seq = ? AND identity_id = ?",
        [(r["message_seq"], r["identity_id"]) for r in rows["receipts"]],
    )
    c.executemany("DELETE FROM deliveries WHERE id = ?", [(r["id"],) for r in rows["deliveries"]])
    c.executemany(
        "DELETE FROM idempotency WHERE session_id = ? AND key = ?",
        [(r["session_id"], r["key"]) for r in rows["idempotency"]],
    )
    c.executemany("DELETE FROM sessions WHERE id = ?", [(r["id"],) for r in rows["sessions"]])
    c.executemany(
        "DELETE FROM participants WHERE thread_id = ? AND identity_id = ?",
        [(r["thread_id"], r["identity_id"]) for r in rows["participants"]],
    )
    c.executemany("DELETE FROM messages WHERE seq = ?", [(r["seq"],) for r in rows["messages"]])
    c.executemany("DELETE FROM threads WHERE id = ?", [(r["id"],) for r in rows["threads"]])
    c.executemany("DELETE FROM events WHERE seq = ?", [(r["seq"],) for r in rows["events"]])
    for table in ("blobs", "identities", "groups"):  # a group delete only
        ids = [(r["id"],) for r in rows.get(table, [])]
        c.executemany(f"DELETE FROM {table} WHERE id = ?", ids)


_archive_lock = threading.Lock()  # one archive (or delete) at a time per hub


def _locked(run: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    if not _archive_lock.acquire(blocking=False):
        raise ApiError(409, "archive_in_progress", "another archive is running; try again later")
    try:
        return run()
    finally:
        _archive_lock.release()


def make_scope(
    hub: Hub,
    *,
    older_than_days: float | None,
    group: str | None,
    threads: list[str] | None,
    include_open: bool,
) -> Scope:
    if threads is not None and not threads:
        raise ApiError(422, "invalid_scope", "threads is empty")
    if older_than_days is None and not threads:
        raise ApiError(422, "invalid_scope", "give older_than_days or threads")
    if older_than_days is not None and threads:
        raise ApiError(422, "invalid_scope", "give older_than_days or threads, not both")
    if older_than_days is not None and not older_than_days > 0:
        raise ApiError(422, "invalid_older_than", "older_than_days must be positive")
    if include_open and not (group or threads):
        raise ApiError(
            422, "invalid_scope", "include_open needs a group or threads (never hub-wide)"
        )
    group_id = None
    if group is not None:
        g = hub.repo.get_group(group)
        if g is None:
            raise ApiError(404, "group_not_found", group)
        group_id = g.id
    if threads:
        found = {
            r["id"]: r["group_id"]
            for r in hub.db.conn().execute(
                "SELECT id, group_id FROM threads WHERE id IN (SELECT value FROM json_each(?))",
                (json.dumps(threads),),
            )
        }
        unknown = [t for t in threads if t not in found or (group_id and found[t] != group_id)]
        if unknown:
            raise ApiError(422, "unknown_threads", {"threads": unknown})
    return Scope(
        older_than_days=older_than_days, group=group, group_id=group_id,
        threads=tuple(dict.fromkeys(threads or ())), include_open=include_open,
    )  # fmt: skip


def archive(
    hub: Hub,
    older_than_days: float | None = None,
    dry_run: bool = False,
    *,
    group: str | None = None,
    threads: list[str] | None = None,
    include_open: bool = False,
    dump: bool = True,
) -> dict[str, Any]:
    scope = make_scope(
        hub, older_than_days=older_than_days, group=group, threads=threads,
        include_open=include_open,
    )  # fmt: skip
    return _locked(lambda: _run(hub, scope, dry_run=dry_run, dump=dump))


def delete_group(hub: Hub, name: str, *, force: bool, dump: bool, dry_run: bool) -> dict[str, Any]:
    """Everything in the group, in any state, then the group row. Refused while it has
    active agents or open threads unless `force`; the guard is checked again under the write
    lock."""
    g = hub.repo.get_group(name)
    if g is None:
        raise ApiError(404, "group_not_found", name)
    scope = Scope(group=name, group_id=g.id, include_open=True, whole_group=True)
    return _locked(lambda: _run(hub, scope, dry_run=dry_run, dump=dump, force=force))


def _blockers(hub: Hub, c: sqlite3.Connection, group_id: str) -> dict[str, Any]:
    return {
        "active_agents": hub.repo.active_agent_names(c, group_id),
        "open_threads": c.execute(
            "SELECT count(*) FROM threads WHERE group_id = ? AND status = 'open'", (group_id,)
        ).fetchone()[0],
    }


def _group_in_use(blocked: dict[str, Any]) -> ApiError:
    return ApiError(
        409, "group_in_use",
        blocked | {"hint": "lock the group and end its sessions, or pass force"},
    )  # fmt: skip


def _make_dirs(path: Path) -> list[Path]:
    """mkdir -p with mode 700, returning the directories this call created (top down), so
    their entries can be made durable."""
    missing = []
    for d in (path, *path.parents):
        if d.exists():
            break
        missing.append(d)
    for d in reversed(missing):
        d.mkdir(mode=0o700)
    return list(reversed(missing))


def _run(
    hub: Hub, scope: Scope, *, dry_run: bool, dump: bool, force: bool = False
) -> dict[str, Any]:
    now = hub.clock.now()
    cutoff = (
        to_iso(now - timedelta(days=scope.older_than_days))
        if scope.older_than_days is not None else None
    )  # fmt: skip
    p = {"cutoff": cutoff, "group_id": scope.group_id, "threads": json.dumps(scope.threads)}
    tables = scope.tables()
    with hub.db.snapshot() as c:  # phase A: a consistent read, no write lock
        sel = select(c, scope, p)
        details = _details(hub, c, scope, p)
        blocked = _blockers(hub, c, scope.group_id) if scope.whole_group else None
    report: dict[str, Any] = {
        "scope": scope.public(), "cutoff": cutoff, "dry_run": dry_run, "dump": dump,
        "counts": sel.counts(tables), **details,
    }  # fmt: skip
    if blocked is not None:
        report["blocked_by"] = blocked
    in_use = blocked is not None and (blocked["active_agents"] or blocked["open_threads"])
    if dry_run:
        report["status"] = "dry_run"
        return report
    if in_use and not force:
        raise _group_in_use(blocked)  # type: ignore[arg-type]
    if not any(sel.counts(tables).values()):
        report["status"] = "nothing_to_archive"
        return report

    # Unique per run: a timestamp alone can collide.
    name = now.strftime("%Y%m%dT%H%M%S") + f"{now.microsecond // 1000:03d}Z-{secrets.token_hex(3)}"
    root = hub.config.archive_dir
    partial, final = root / f"{name}.partial", root / name
    owned = False  # this run created `partial` (only then may it remove it)
    deleting = False  # phase B's body finished: from here a failure may have committed
    live_sessions = [r["id"] for r in sel.rows["sessions"] if r["ended_at"] is None]
    try:
        if dump:
            created = _make_dirs(root)
            manifest = {
                "created_at": to_iso(now), "cutoff": cutoff, "schema_version": SCHEMA_VERSION,
                "counts": sel.counts(tables), "db_path": str(hub.config.db_path),
                "action": "delete_group" if scope.whole_group else "archive",
                "scope": scope.public(),
            }  # fmt: skip
            partial.mkdir(mode=0o700)  # exclusive: never adopt someone else's directory
            owned = True
            _write_files(partial, sel, manifest, hub, scope)
            # Make the dump's directory entry (and any directories just created for it)
            # durable before anything is deleted (fsync on a file doesn't persist its entry).
            _fsync_dir(root)
            for d in created:
                _fsync_dir(d.parent)
        with hub.db.transaction() as c:  # phase B: short, write-locked
            # The same selection again, now under the write lock: it must match the dump
            # exactly, row for row (a rename, a new message, a changed membership or receipt
            # all mean the dump is stale). A group delete ignores heartbeat columns only.
            if _comparable(select(c, scope, p), scope) != _comparable(sel, scope):
                raise _Retry
            if scope.whole_group:
                now_blocked = _blockers(hub, c, scope.group_id)  # type: ignore[arg-type]
                if not force and (now_blocked["active_agents"] or now_blocked["open_threads"]):
                    raise _group_in_use(now_blocked)
            _delete(c, sel)
            payload: dict[str, Any] = {
                "action": ("delete_group" if scope.whole_group
                           else "archive" if dump else "delete"),
                "scope": scope.public(), "cutoff": cutoff, "dir": name if dump else None,
                "counts": sel.counts(tables),
            }  # fmt: skip
            if scope.whole_group:
                payload |= {"group": scope.group, "dump": dump, "forced": bool(force and in_use)}
                if force and in_use:
                    payload["overrode"] = blocked
            hub.repo.add_event(
                c, "admin",
                # A group delete's own event outlives the group's events.
                group_id=None if scope.whole_group else scope.group_id,
                payload=payload,
            )  # fmt: skip
            deleting = True
        if not scope.whole_group:
            # Right after the commit, before the fallible rename: removed threads no
            # longer count towards their participants' unread.
            publish_unread(hub, [r["identity_id"] for r in sel.rows["participants"]])
            # ... and live views drop them: one frame per group touched.
            removed: dict[str, list[str]] = {}
            for t in sel.rows["threads"]:
                removed.setdefault(t["group_id"], []).append(t["id"])
            for group_id, ids in removed.items():
                hub.publish(group_id, "threads_removed", {"threads": ids, "dump": dump})
        if scope.whole_group:
            # Right after the commit, before any fallible or slow disk work: blocked
            # reads and agent streams of the deleted sessions answer now (401), not at their
            # timeout, and the group's admin streams close.
            hub.sessions_ended(live_sessions)
            hub.publish(scope.group_id, "group_deleted", {"group": scope.group})  # type: ignore[arg-type]
    except _Retry:
        if owned:
            shutil.rmtree(partial, ignore_errors=True)
        report["status"] = "retry"
        return report
    except BaseException:
        # Before phase B's body finished nothing was deleted, so this run's dump can go. If
        # the COMMIT itself failed, whether it committed is unknown: keep the dump.
        if owned and not deleting:
            shutil.rmtree(partial, ignore_errors=True)
        raise
    if dump:
        os.replace(partial, final)
        _fsync_dir(root)
        report["status"] = "archived"
        report["archive_dir"] = str(final)
    else:
        report["status"] = "deleted"
        report["written_to_disk"] = False
    if scope.whole_group:
        # After the commit: a crash before this leaves files without rows (harmless).
        shutil.rmtree(hub.config.blob_dir / scope.group_id, ignore_errors=True)  # type: ignore[operator]
    hub.db.checkpoint()
    return report


class _Retry(Exception):
    pass


# orphan blobs: archives never touch blobs, so archiving or deleting messages can leave
# blobs nothing refers to.

ORPHANS_LISTED = 500
_ORPHANS = """
    SELECT b.id, b.group_id, g.name AS "group", b.size, b.created_at, b.name
    FROM blobs b JOIN groups g ON g.id = b.group_id
    WHERE b.created_at < :before
      AND NOT EXISTS (SELECT 1 FROM messages m, json_each(m.refs) j
                      WHERE m.group_id = b.group_id AND j.value = b.id)
    ORDER BY b.id
"""


def _orphans(hub: Hub, c: sqlite3.Connection) -> list[dict[str, Any]]:
    before = hub.repo.ago(hub.config.blob_orphan_grace_s)
    return _rows(c, _ORPHANS, {"before": before})


@dataclass(frozen=True)
class _Stray:
    rel: str  # "<group dir>/<file>", always exactly two components under the blob root
    size: int
    ino: int
    mtime: float


def _stray_files(hub: Hub, c: sqlite3.Connection) -> list[_Stray]:
    """Files in the blob store with no blob row, untouched for the grace period: left by a
    failed unlink after an orphan or group delete, or a crash between the two. The
    store writes a blob's file just before its row, hence the age check (wall clock: mtimes).
    Only real directories and regular files directly under the blob root count: symlinks are
    never followed, so nothing outside the store can be selected."""
    root = hub.config.blob_dir
    if not root.is_dir():
        return []
    known = {(r["group_id"], r["id"]) for r in c.execute("SELECT id, group_id FROM blobs")}
    before = time.time() - hub.config.blob_orphan_grace_s
    out = []
    with os.scandir(root) as groups:
        for g in sorted(groups, key=lambda e: e.name):
            if not g.is_dir(follow_symlinks=False):
                continue
            try:
                with os.scandir(g.path) as entries:
                    for f in sorted(entries, key=lambda e: e.name):
                        st = f.stat(follow_symlinks=False)
                        if (
                            stat.S_ISREG(st.st_mode)
                            and (g.name, f.name) not in known
                            and st.st_mtime < before
                        ):
                            out.append(_Stray(f"{g.name}/{f.name}", st.st_size, st.st_ino,
                                              st.st_mtime))  # fmt: skip
            except OSError:
                continue  # gone or unreadable meanwhile
    return out


def _unlink_in_store(root: Path, rel: str) -> None:
    """Remove `<group>/<file>` beneath `root` without following any symlink on the way, so a
    directory swapped for a link after selection can't redirect the unlink."""
    group, name = rel.split("/")
    rfd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        gfd = os.open(group, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=rfd)
        try:
            st = os.stat(name, dir_fd=gfd, follow_symlinks=False)
            if not stat.S_ISREG(st.st_mode):
                raise OSError(f"{rel} is not a regular file")
            os.unlink(name, dir_fd=gfd)
        finally:
            os.close(gfd)
    finally:
        os.close(rfd)


def _unlink(root: Path, rels: list[str]) -> list[str]:
    """Best effort; what failed is reported, and the next run finds it as a stray file."""
    failed = []
    for rel in rels:
        try:
            _unlink_in_store(root, rel)
        except FileNotFoundError:
            continue
        except OSError:
            failed.append(rel)
    return failed


def _orphan_report(hub: Hub, rows: list[dict[str, Any]], files: list[_Stray]) -> dict[str, Any]:
    groups: dict[str, dict[str, int]] = {}
    for r in rows:
        g = groups.setdefault(r["group"], {"count": 0, "bytes": 0})
        g["count"] += 1
        g["bytes"] += r["size"]
    return {
        "grace_s": hub.config.blob_orphan_grace_s,
        "counts": {"blobs": len(rows), "files": len(files)},
        "blob_bytes": sum(r["size"] for r in rows),
        "groups": [{"group": k, **v} for k, v in sorted(groups.items())],
        "blobs": [{k: r[k] for k in ("id", "group", "size", "created_at", "name")}
                  for r in rows[:ORPHANS_LISTED]],
        "blobs_truncated": len(rows) > ORPHANS_LISTED,
        # files with no row at all (see _stray_files): nothing refers to them by definition
        "files": [f.rel for f in files[:ORPHANS_LISTED]],
        "file_bytes": sum(f.size for f in files),
    }  # fmt: skip


def orphan_blobs(hub: Hub) -> dict[str, Any]:
    """Blobs no remaining message in their group refers to, older than the grace period, plus
    stray files in the blob store that have no row."""
    with hub.db.snapshot() as c:
        return _orphan_report(hub, _orphans(hub, c), _stray_files(hub, c))


def delete_orphan_blobs(hub: Hub, *, dry_run: bool) -> dict[str, Any]:
    """Two phases like an archive (and under its lock): select in a snapshot, then re-select
    under the write lock and delete only if nothing changed (a send that now refers to one,
    or a stray file that gained its row, means `retry`). Stray files go under the write lock,
    blob files after the commit; a file that can't be removed is reported (`unlink_failed`)
    and found again by the next run as a stray file. Never dumped: the preview and the audit
    event (ids, files and bytes) are the record."""

    def run() -> dict[str, Any]:
        with hub.db.snapshot() as c:
            rows = _orphans(hub, c)
            files = _stray_files(hub, c)
        report = _orphan_report(hub, rows, files) | {"dry_run": dry_run, "dump": False}
        if dry_run:
            return report | {"status": "dry_run"}
        if not rows and not files:
            return report | {"status": "nothing_to_archive"}
        root = hub.config.blob_dir
        try:
            with hub.db.transaction() as c:
                # Both selections again under the write lock, files by identity too: a stray
                # file that gained its row (an upload that resumed late) must not go.
                if _orphans(hub, c) != rows or _stray_files(hub, c) != files:
                    raise _Retry
                # Stray files go while the lock is held: an upload registers its row under the
                # same lock and first checks its file still exists (blobs.store), so a file is
                # either registered first (and kept) or removed first (and the upload fails).
                stray_failed = _unlink(root, [f.rel for f in files])
                c.executemany("DELETE FROM blobs WHERE id = ?", [(r["id"],) for r in rows])
                hub.repo.add_event(c, "admin", payload={
                    "action": "delete_orphan_blobs", "ids": [r["id"] for r in rows],
                    "bytes": report["blob_bytes"], "counts": report["counts"],
                    "files": [f.rel for f in files], "file_bytes": report["file_bytes"],
                    "unlink_failed": stray_failed,
                })  # fmt: skip
        except _Retry:
            return report | {"status": "retry"}
        failed = stray_failed + _unlink(root, [f"{r['group_id']}/{r['id']}" for r in rows])
        for group in {f.rel.split("/")[0] for f in files}:  # a deleted group's dir, once empty
            if hub.repo.get_group_by_id_or_none(group) is None:
                with contextlib.suppress(OSError):
                    rfd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        os.rmdir(group, dir_fd=rfd)  # never follows a link; fails if not empty
                    finally:
                        os.close(rfd)
        hub.db.checkpoint()
        out = report | {"status": "deleted", "written_to_disk": False}
        if failed:
            out["unlink_failed"] = failed
        return out

    return _locked(run)


# Per table: the rows that belong to one group (`:g`), for `stats?group=`.
_GROUP_ROWS = {
    "groups": "id = :g",
    "identities": "group_id = :g",
    "sessions": "identity_id IN (SELECT id FROM identities WHERE group_id = :g)",
    "deliveries": "identity_id IN (SELECT id FROM identities WHERE group_id = :g)",
    "delivery_items": "delivery_id IN (SELECT d.id FROM deliveries d JOIN identities i "
    "ON i.id = d.identity_id WHERE i.group_id = :g)",
    "idempotency": "session_id IN (SELECT s.id FROM sessions s JOIN identities i "
    "ON i.id = s.identity_id WHERE i.group_id = :g "
    "UNION SELECT 'admin:' || id FROM identities WHERE group_id = :g)",
    "threads": "group_id = :g",
    "participants": "thread_id IN (SELECT id FROM threads WHERE group_id = :g)",
    "messages": "group_id = :g",
    "receipts": "identity_id IN (SELECT id FROM identities WHERE group_id = :g)",
    "blobs": "group_id = :g",
    "events": "group_id = :g",
}


def stats(hub: Hub, group: str | None = None) -> dict[str, Any]:
    """Row counts, sizes, the event span, archives, and delivery health (replaces peek.py).
    With `group`: the same, restricted to that group; database and disk sizes and archives
    are hub-wide, so the group view has blob bytes (from the rows) instead."""
    c = hub.db.conn()
    p: dict[str, Any] = {"now": hub.repo.now()}
    if group is not None:
        g = hub.repo.get_group(group)
        if g is None:
            raise ApiError(404, "group_not_found", group)
        p["g"] = g.id

    def where(table: str, alias: str = "") -> str:
        if group is None:
            return "1"
        cond = _GROUP_ROWS[table]
        return cond if not alias else cond.replace("identity_id", f"{alias}.identity_id")

    tables = {
        t: c.execute(f"SELECT count(*) FROM {t} WHERE {where(t)}", p).fetchone()[0]
        for t in ("groups", "identities", *TABLES, "blobs")
    }
    span = c.execute(f"SELECT min(ts), max(ts) FROM events WHERE {where('events')}", p).fetchone()
    deliveries = c.execute(
        f"""SELECT
             sum(acked_at IS NOT NULL) AS acked,
             sum(cancelled_at IS NOT NULL) AS cancelled,
             sum(acked_at IS NULL AND cancelled_at IS NULL AND lease_expires > :now) AS leased,
             sum(acked_at IS NULL AND cancelled_at IS NULL AND lease_expires <= :now) AS expired
           FROM deliveries WHERE {where("deliveries")}""",
        p,
    ).fetchone()
    # Delivered more than once *to the same recipient* (fan-out to several isn't redelivery).
    redelivered = c.execute(
        f"""SELECT count(DISTINCT message_seq) FROM (
             SELECT d.identity_id, di.message_seq FROM delivery_items di
             JOIN deliveries d ON d.id = di.delivery_id
             WHERE {where("deliveries", "d")}
             GROUP BY d.identity_id, di.message_seq HAVING count(*) > 1)""",
        p,
    ).fetchone()[0]
    late_acks = c.execute(
        "SELECT count(*) FROM deliveries WHERE acked_at IS NOT NULL AND acked_at > lease_expires "
        f"AND {where('deliveries')}",
        p,
    ).fetchone()[0]
    out: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "group": group,
        "tables": tables,
        "events": {"oldest": span[0], "newest": span[1]},
        "deliveries": {k: deliveries[k] or 0 for k in ("acked", "cancelled", "leased", "expired")}
        | {"redelivered_messages": redelivered, "late_acks": late_acks},
    }
    if group is not None:
        out["blob_bytes"] = c.execute(
            "SELECT coalesce(sum(size), 0) FROM blobs WHERE group_id = :g", p
        ).fetchone()[0]
        return out
    db = hub.config.db_path

    def size(path: Path) -> int:
        return path.stat().st_size if path.exists() else 0

    blob_dir = hub.config.blob_dir
    blob_files = [f for f in blob_dir.rglob("*") if f.is_file()] if blob_dir.exists() else []
    out["bytes"] = {
        "db": size(db),
        "wal": size(db.with_name(db.name + "-wal")),
        "shm": size(db.with_name(db.name + "-shm")),
        "blobs": sum(f.stat().st_size for f in blob_files),
    }
    out["archives"] = [{k: a[k] for k in ("name", "partial", "bytes")} for a in list_archives(hub)]
    return out


def _dir_bytes(d: Path) -> int:
    return sum(f.stat().st_size for f in d.rglob("*") if f.is_file())


def list_archives(hub: Hub) -> list[dict[str, Any]]:
    """One row per directory under the archive dir, described by its manifest.
    Older archives have no action or scope: they were hub-wide by age."""
    root = hub.config.archive_dir
    out: list[dict[str, Any]] = []
    if not root.exists():
        return out
    for d in sorted(root.iterdir()):
        if not d.is_dir():
            continue
        row: dict[str, Any] = {
            "name": d.name, "partial": d.name.endswith(".partial"), "bytes": _dir_bytes(d),
            "created_at": None, "action": None, "scope": None, "cutoff": None, "counts": None,
        }  # fmt: skip
        try:
            m = json.loads((d / "manifest.json").read_text())
            if not isinstance(m, dict):
                raise ValueError("not an object")
            row |= {
                "created_at": m.get("created_at"), "cutoff": m.get("cutoff"),
                "counts": m.get("counts"), "action": m.get("action", "archive"),
                "scope": m.get("scope") or {"older_than_days": None, "group": None,
                                            "threads": [], "include_open": False,
                                            "whole_group": False},
            }  # fmt: skip
        except (OSError, ValueError) as e:
            row["manifest_error"] = type(e).__name__
        out.append(row)
    return out
