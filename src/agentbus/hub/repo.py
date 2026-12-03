"""Repository layer: all SQL lives here.

Methods are synchronous and run in the threadpool. Most take a connection `c` so callers can
compose several of them inside one `db.transaction()`.
"""

import json
import sqlite3
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from agentbus.clock import Clock, to_iso
from agentbus.hub.db import Database
from agentbus.ids import new_id

# A thread's revision, for ordering its frames and list rows. Every change to a
# thread writes a message or a thread event (a rename or status change is `thread_update`;
# join, leave and close have their own). Both maxima are non-decreasing per thread: rows are
# only added, and an archive removes whole threads (announced by `threads_removed`). So the sum
# is non-decreasing across snapshots, and an equal sum means neither moved: the same state.
# That makes "apply only if rev > the row's rev" safe. Read it in the same snapshot as the
# state it describes.
THREAD_REV = """(SELECT coalesce(max(seq), 0) FROM messages WHERE thread_id = {t})
  + (SELECT coalesce(max(seq), 0) FROM events WHERE thread_id = {t})"""


def in_window(alias: str = "") -> str:
    """SQL: the message (`alias`.created_at) is in the window given by the `:since` and
    `:until` parameters, either of which may be null for open-ended. Shared by the activity
    aggregates and the thread list's time filter, so the two agree on what "a thread
    active in the window" means."""
    col = f"{alias}.created_at" if alias else "created_at"
    return f"(:since IS NULL OR {col} >= :since) AND (:until IS NULL OR {col} <= :until)"


@dataclass(frozen=True)
class Group:
    id: str
    name: str
    locked: bool
    created_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Group":
        return cls(row["id"], row["name"], bool(row["locked"]), row["created_at"])


@dataclass(frozen=True)
class Identity:
    id: str
    group_id: str
    name: str
    proof_hash: str | None
    origin: str
    read_only: bool
    created_at: str
    last_seen: str | None
    released_at: str | None
    retired_at: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Identity":
        return cls(
            row["id"],
            row["group_id"],
            row["name"],
            row["proof_hash"],
            row["origin"],
            bool(row["read_only"]),
            row["created_at"],
            row["last_seen"],
            row["released_at"],
            row["retired_at"],
        )


@dataclass(frozen=True)
class Session:
    id: str
    identity_id: str
    read_only: bool
    created_at: str
    last_heartbeat: str
    ended_at: str | None
    end_reason: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Session":
        return cls(
            row["id"],
            row["identity_id"],
            bool(row["read_only"]),
            row["created_at"],
            row["last_heartbeat"],
            row["ended_at"],
            row["end_reason"],
        )


class Repo:
    def __init__(
        self,
        db: Database,
        clock: Clock,
        liveness_grace_s: float = 60,
        session_expiry_s: float = 604800,
    ) -> None:
        self.db = db
        self.clock = clock
        # A heartbeat older than either window means "not active": past the grace period the
        # agent is presumed gone, and past expiry its session is dead even if not yet marked so.
        self.presence_window_s = min(liveness_grace_s, session_expiry_s)

    def now(self) -> str:
        return to_iso(self.clock.now())

    def ago(self, seconds: float) -> str:
        """ISO timestamp `seconds` before now; ISO strings in our format compare correctly."""
        return to_iso(self.clock.now() - timedelta(seconds=seconds))

    def later(self, seconds: float) -> str:
        return to_iso(self.clock.now() + timedelta(seconds=seconds))

    # groups

    def get_group(self, name: str, c: sqlite3.Connection | None = None) -> Group | None:
        c = c or self.db.conn()
        row = c.execute("SELECT * FROM groups WHERE name = ?", (name,)).fetchone()
        return Group.from_row(row) if row else None

    def get_group_by_id(self, c: sqlite3.Connection, group_id: str) -> Group:
        return Group.from_row(
            c.execute("SELECT * FROM groups WHERE id = ?", (group_id,)).fetchone()
        )

    def get_group_by_id_or_none(self, group_id: str) -> Group | None:
        row = self.db.conn().execute("SELECT * FROM groups WHERE id = ?", (group_id,)).fetchone()
        return Group.from_row(row) if row else None

    def ensure_group(self, name: str) -> Group:
        """Get a group by name, creating it (unlocked) if absent."""
        with self.db.transaction() as c:
            c.execute(
                "INSERT INTO groups (id, name, locked, created_at) VALUES (?, ?, 0, ?) "
                "ON CONFLICT(name) DO NOTHING",
                (new_id("g"), name, self.now()),
            )
            row = c.execute("SELECT * FROM groups WHERE name = ?", (name,)).fetchone()
        return Group.from_row(row)

    def set_group_locked(self, c: sqlite3.Connection, group_id: str, locked: bool) -> None:
        c.execute("UPDATE groups SET locked = ? WHERE id = ?", (int(locked), group_id))

    def list_groups(self) -> list[Group]:
        rows = self.db.conn().execute("SELECT * FROM groups ORDER BY name").fetchall()
        return [Group.from_row(r) for r in rows]

    # identities

    def get_live_identity(self, c: sqlite3.Connection, group_id: str, name: str) -> Identity | None:
        row = c.execute(
            "SELECT * FROM identities WHERE group_id = ? AND name = ? AND retired_at IS NULL",
            (group_id, name),
        ).fetchone()
        return Identity.from_row(row) if row else None

    def find_identity(self, c: sqlite3.Connection, identity_id: str) -> Identity | None:
        row = c.execute("SELECT * FROM identities WHERE id = ?", (identity_id,)).fetchone()
        return Identity.from_row(row) if row else None

    def get_identity(self, c: sqlite3.Connection, identity_id: str) -> Identity:
        row = c.execute("SELECT * FROM identities WHERE id = ?", (identity_id,)).fetchone()
        return Identity.from_row(row)

    def create_identity(
        self,
        c: sqlite3.Connection,
        group_id: str,
        name: str,
        *,
        proof_hash: str | None,
        origin: str,
        read_only: bool = False,
    ) -> Identity:
        iid = new_id("i")
        now = self.now()
        c.execute(
            "INSERT INTO identities (id, group_id, name, proof_hash, origin, read_only, "
            "created_at, last_seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (iid, group_id, name, proof_hash, origin, int(read_only), now, now),
        )
        return self.get_identity(c, iid)

    def rebind_identity(self, c: sqlite3.Connection, identity_id: str, proof_hash: str) -> None:
        c.execute(
            "UPDATE identities SET proof_hash = ?, released_at = NULL WHERE id = ?",
            (proof_hash, identity_id),
        )

    def touch_identity(self, c: sqlite3.Connection, identity_id: str) -> None:
        c.execute("UPDATE identities SET last_seen = ? WHERE id = ?", (self.now(), identity_id))

    def set_identity_released(self, c: sqlite3.Connection, identity_id: str) -> None:
        c.execute("UPDATE identities SET released_at = ? WHERE id = ?", (self.now(), identity_id))

    def set_identity_retired(self, c: sqlite3.Connection, identity_id: str) -> None:
        c.execute("UPDATE identities SET retired_at = ? WHERE id = ?", (self.now(), identity_id))

    def set_identity_read_only(
        self, c: sqlite3.Connection, identity_id: str, read_only: bool
    ) -> None:
        c.execute("UPDATE identities SET read_only = ? WHERE id = ?", (int(read_only), identity_id))

    def remove_participations(self, c: sqlite3.Connection, identity_id: str) -> None:
        c.execute("DELETE FROM participants WHERE identity_id = ?", (identity_id,))

    def list_agents(self, group_id: str) -> list[dict[str, Any]]:
        """Live identities in a group with computed presence."""
        rows = (
            self.db.conn()
            .execute(
                f"""
                SELECT i.id, i.name, i.origin, i.last_seen, i.read_only,
                       i.released_at IS NOT NULL AS released, ({_ACTIVE_SQL}) AS active,
                       (SELECT s.push FROM sessions s
                        WHERE s.identity_id = i.id AND s.ended_at IS NULL
                        ORDER BY s.created_at DESC LIMIT 1) AS push,
                       (SELECT max(s.last_call) FROM sessions s
                        WHERE s.identity_id = i.id) AS last_call
                FROM identities i
                WHERE i.group_id = :group_id AND i.retired_at IS NULL
                ORDER BY i.name
                """,
                {"group_id": group_id, "cutoff": self.ago(self.presence_window_s)},
            )
            .fetchall()
        )
        return [
            {
                "identity_id": r["id"],
                "name": r["name"],
                "origin": r["origin"],
                "active": bool(r["active"]),
                "last_seen": r["last_seen"],
                "read_only": bool(r["read_only"]),
                "released": bool(r["released"]),
                # How it can be woken, and its last real request
                "push": r["push"] if r["active"] else None,
                "last_call": r["last_call"],
            }
            for r in rows
        ]

    def active_agent_names(self, c: sqlite3.Connection, group_id: str) -> list[str]:
        rows = c.execute(
            f"SELECT i.name FROM identities i WHERE i.group_id = :group_id "
            f"AND i.retired_at IS NULL AND ({_ACTIVE_SQL}) ORDER BY i.name",
            {"group_id": group_id, "cutoff": self.ago(self.presence_window_s)},
        ).fetchall()
        return [r["name"] for r in rows]

    def group_summaries(self) -> dict[str, dict[str, Any]]:
        """Per group name: what the Manage page lists. Blob bytes come from
        the rows, not the disk."""
        rows = (
            self.db.conn()
            .execute(
                f"""
            SELECT g.name,
              (SELECT count(*) FROM identities i WHERE i.group_id = g.id
                 AND i.retired_at IS NULL AND i.origin = 'agent') AS agents_total,
              (SELECT count(*) FROM identities i WHERE i.group_id = g.id
                 AND i.retired_at IS NULL AND ({_ACTIVE_SQL})) AS agents_active,
              (SELECT count(*) FROM identities i WHERE i.group_id = g.id
                 AND i.retired_at IS NULL AND i.origin = 'human') AS humans,
              (SELECT count(*) FROM threads t WHERE t.group_id = g.id
                 AND t.status = 'open') AS threads_open,
              (SELECT count(*) FROM threads t WHERE t.group_id = g.id
                 AND t.status = 'closed') AS threads_closed,
              (SELECT count(*) FROM messages m WHERE m.group_id = g.id) AS messages,
              (SELECT count(*) FROM blobs b WHERE b.group_id = g.id) AS blobs,
              (SELECT coalesce(sum(b.size), 0) FROM blobs b WHERE b.group_id = g.id)
                 AS blob_bytes,
              max(coalesce((SELECT max(t.last_activity) FROM threads t WHERE t.group_id = g.id),
                           ''),
                  coalesce((SELECT max(i.last_seen) FROM identities i WHERE i.group_id = g.id),
                           '')) AS last_activity
            FROM groups g
            """,
                {"cutoff": self.ago(self.presence_window_s)},
            )
            .fetchall()
        )
        return {
            r["name"]: {k: r[k] for k in r.keys() if k != "name"}  # noqa: SIM118 (sqlite3.Row)
            | {"last_activity": r["last_activity"] or None}
            for r in rows
        }

    def active_peers(
        self, c: sqlite3.Connection, group_id: str, exclude_identity_id: str | None
    ) -> list[str]:
        rows = c.execute(
            f"""
            SELECT i.name FROM identities i
            WHERE i.group_id = :group_id AND i.retired_at IS NULL
              AND i.id IS NOT :exclude AND ({_ACTIVE_SQL})
            ORDER BY i.name
            """,
            {
                "group_id": group_id,
                "exclude": exclude_identity_id,
                "cutoff": self.ago(self.presence_window_s),
            },
        ).fetchall()
        return [r["name"] for r in rows]

    # sessions

    def create_session(
        self,
        c: sqlite3.Connection,
        identity_id: str,
        token_hash: str,
        read_only: bool,
        push: str | None = None,
    ) -> Session:
        sid = new_id("s")
        now = self.now()
        c.execute(
            "INSERT INTO sessions (id, identity_id, token_hash, read_only, created_at, "
            "last_heartbeat, push, last_call) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (sid, identity_id, token_hash, int(read_only), now, now, push, now),
        )
        return self.get_session(c, sid)

    def get_session(self, c: sqlite3.Connection, session_id: str) -> Session:
        return Session.from_row(
            c.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
        )

    def find_session(self, c: sqlite3.Connection, session_id: str) -> Session | None:
        row = c.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
        return Session.from_row(row) if row else None

    def session_by_token_hash(self, c: sqlite3.Connection, token_hash: str) -> Session | None:
        row = c.execute("SELECT * FROM sessions WHERE token_hash = ?", (token_hash,)).fetchone()
        return Session.from_row(row) if row else None

    def live_session_ids(self, c: sqlite3.Connection, identity_id: str) -> list[str]:
        rows = c.execute(
            "SELECT id FROM sessions WHERE identity_id = ? AND ended_at IS NULL", (identity_id,)
        ).fetchall()
        return [r["id"] for r in rows]

    def end_session(self, c: sqlite3.Connection, session_id: str, reason: str) -> bool:
        cur = c.execute(
            "UPDATE sessions SET ended_at = ?, end_reason = ? WHERE id = ? AND ended_at IS NULL",
            (self.now(), reason, session_id),
        )
        return cur.rowcount == 1

    def heartbeat(self, c: sqlite3.Connection, session_id: str, *, call: bool = False) -> None:
        now = self.now()
        if call:
            c.execute(
                "UPDATE sessions SET last_heartbeat = ?, last_call = ? WHERE id = ?",
                (now, now, session_id),
            )
        else:
            c.execute("UPDATE sessions SET last_heartbeat = ? WHERE id = ?", (now, session_id))

    # deliveries

    def cancel_open_deliveries(self, c: sqlite3.Connection, session_id: str) -> list[str]:
        """Cancel unacked, uncancelled deliveries of a session; items return to the inbox."""
        rows = c.execute(
            "SELECT id FROM deliveries WHERE session_id = ? AND acked_at IS NULL "
            "AND cancelled_at IS NULL",
            (session_id,),
        ).fetchall()
        ids = [r["id"] for r in rows]
        if ids:
            c.execute(
                f"UPDATE deliveries SET cancelled_at = ? WHERE id IN ({','.join('?' * len(ids))})",
                (self.now(), *ids),
            )
        return ids

    def is_active(self, c: sqlite3.Connection, identity_id: str) -> bool:
        row = c.execute(
            f"SELECT ({_ACTIVE_SQL}) AS active FROM identities i WHERE i.id = :id",
            {"id": identity_id, "cutoff": self.ago(self.presence_window_s)},
        ).fetchone()
        return bool(row and row["active"])

    def broadcast_recipients(
        self, c: sqlite3.Connection, group_id: str, exclude_identity_id: str
    ) -> list[str]:
        """Identity ids eligible for `to="*"`: live humans plus active agents."""
        rows = c.execute(
            f"""
            SELECT i.id FROM identities i
            WHERE i.group_id = :group_id AND i.retired_at IS NULL AND i.id != :exclude
              AND (i.origin = 'human' OR ({_ACTIVE_SQL}))
            ORDER BY i.name
            """,
            {
                "group_id": group_id,
                "exclude": exclude_identity_id,
                "cutoff": self.ago(self.presence_window_s),
            },
        ).fetchall()
        return [r["id"] for r in rows]

    # threads and participants

    def create_thread(
        self, c: sqlite3.Connection, group_id: str, created_by: str, title: str | None = None
    ) -> str:
        tid = new_id("t")
        now = self.now()
        c.execute(
            "INSERT INTO threads (id, group_id, created_by, title, status, created_at, "
            "last_activity) VALUES (?, ?, ?, ?, 'open', ?, ?)",
            (tid, group_id, created_by, title, now, now),
        )
        return tid

    def get_thread(self, c: sqlite3.Connection, thread_id: str) -> sqlite3.Row | None:
        return c.execute("SELECT * FROM threads WHERE id = ?", (thread_id,)).fetchone()

    def update_thread(
        self, c: sqlite3.Connection, thread_id: str, *, title: str | None, status: str | None
    ) -> None:
        if title is not None:
            c.execute("UPDATE threads SET title = ? WHERE id = ?", (title, thread_id))
        if status is not None:
            c.execute("UPDATE threads SET status = ? WHERE id = ?", (status, thread_id))

    def touch_thread(self, c: sqlite3.Connection, thread_id: str, at: str) -> None:
        c.execute("UPDATE threads SET last_activity = ? WHERE id = ?", (at, thread_id))

    def is_participant(self, c: sqlite3.Connection, thread_id: str, identity_id: str) -> bool:
        row = c.execute(
            "SELECT 1 FROM participants WHERE thread_id = ? AND identity_id = ?",
            (thread_id, identity_id),
        ).fetchone()
        return row is not None

    def add_participant(self, c: sqlite3.Connection, thread_id: str, identity_id: str) -> bool:
        """Returns True if newly added."""
        cur = c.execute(
            "INSERT INTO participants (thread_id, identity_id, joined_at) VALUES (?, ?, ?) "
            "ON CONFLICT DO NOTHING",
            (thread_id, identity_id, self.now()),
        )
        return cur.rowcount == 1

    def remove_participant(self, c: sqlite3.Connection, thread_id: str, identity_id: str) -> bool:
        cur = c.execute(
            "DELETE FROM participants WHERE thread_id = ? AND identity_id = ?",
            (thread_id, identity_id),
        )
        return cur.rowcount == 1

    def participant_ids(self, c: sqlite3.Connection, thread_id: str) -> list[str]:
        rows = c.execute(
            "SELECT identity_id FROM participants WHERE thread_id = ?", (thread_id,)
        ).fetchall()
        return [r["identity_id"] for r in rows]

    def participant_names(self, c: sqlite3.Connection, thread_id: str) -> list[str]:
        rows = c.execute(
            "SELECT i.name FROM participants p JOIN identities i ON i.id = p.identity_id "
            "WHERE p.thread_id = ? ORDER BY p.joined_at, p.rowid",
            (thread_id,),
        ).fetchall()
        return [r["name"] for r in rows]

    def list_threads(
        self,
        group_id: str,
        viewer_id: str,
        *,
        mine: bool,
        status: str | None,
        idle_before: str | None = None,
        limit: int | None = None,
        before: tuple[str, str] | None = None,
        agents: list[str] | None = None,
        match_all: bool = False,
        since: str | None = None,
        until: str | None = None,
        kinds: list[str] | None = None,
        with_rev: bool = False,
    ) -> list[dict[str, Any]]:
        """`idle_before`, `limit`, `before` (a thread's (last_activity, id), for keyset
        paging), `agents` and the `since`/`until` range are admin filters: `limit` applies
        before the `mine` filter. `agents`: threads with any of the named participants, or all
        of them with `match_all`. A range keeps threads with a message in it and
        counts those messages as `in_range`. `kinds` ("" for untagged) keeps threads with a
        message of one of them; with a range, one message must match both."""
        names = sorted(set(agents or []))
        kind_set = sorted(set(kinds or []))
        ranged = since is not None or until is not None
        c = self.db.conn()
        rows = c.execute(
            f"""
            SELECT t.*, {THREAD_REV.format(t="t.id")} AS rev,
              CASE WHEN :ranged THEN (SELECT count(*) FROM messages m
                                      WHERE m.thread_id = t.id AND {in_window("m")})
              END AS in_range,
              (SELECT count(*) FROM messages m WHERE m.thread_id = t.id) AS message_count,
              EXISTS (SELECT 1 FROM participants p
                      WHERE p.thread_id = t.id AND p.identity_id = :viewer) AS mine,
              (SELECT count(*) FROM messages m
                 WHERE m.thread_id = t.id AND m.from_identity != :viewer
                   AND NOT EXISTS (SELECT 1 FROM receipts r
                                   WHERE r.message_seq = m.seq AND r.identity_id = :viewer)
                   AND NOT EXISTS (SELECT 1 FROM delivery_items di
                                   JOIN deliveries d ON d.id = di.delivery_id
                                   WHERE di.message_seq = m.seq AND d.identity_id = :viewer
                                     AND d.acked_at IS NULL AND d.cancelled_at IS NULL
                                     AND d.lease_expires > :now)
              ) AS unread  -- the inbox definition: no receipt and no live lease
            FROM threads t
            WHERE t.group_id = :group_id
              AND (:status IS NULL OR t.status = :status)
              AND (:idle_before IS NULL OR t.last_activity < :idle_before)
              AND (:before_at IS NULL OR (t.last_activity, t.id) < (:before_at, :before_id))
              AND (:n_agents = 0 OR (
                SELECT count(DISTINCT i.name) FROM participants p
                JOIN identities i ON i.id = p.identity_id
                WHERE p.thread_id = t.id AND i.name IN (SELECT value FROM json_each(:agents))
              ) >= :need)
              AND ((NOT :ranged AND :n_kinds = 0) OR EXISTS (
                SELECT 1 FROM messages m WHERE m.thread_id = t.id AND {in_window("m")}
                  AND (:n_kinds = 0
                       OR coalesce(m.kind, '') IN (SELECT value FROM json_each(:kinds)))))
            ORDER BY t.last_activity DESC, t.id DESC
            LIMIT :limit
            """,
            {
                "group_id": group_id,
                "viewer": viewer_id,
                "status": status,
                "now": self.now(),
                "idle_before": idle_before,
                "limit": -1 if limit is None else limit,
                "before_at": before[0] if before else None,
                "before_id": before[1] if before else None,
                "agents": json.dumps(names),
                "n_agents": len(names),
                "need": len(names) if match_all else 1,
                "ranged": ranged,
                "kinds": json.dumps(kind_set),
                "n_kinds": len(kind_set),
                "since": since,
                "until": until,
            },
        ).fetchall()
        out = []
        for r in rows:
            if mine and not r["mine"]:
                continue
            out.append(
                self.thread_dict(c, r)
                | {
                    "message_count": r["message_count"],
                    # unread is an inbox notion: only meaningful for participants
                    "unread_count": r["unread"] if r["mine"] else None,
                }
                | ({"rev": r["rev"]} if with_rev else {})
                | ({"in_range": r["in_range"]} if ranged else {})
            )
        return out

    def thread_dict(self, c: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        creator = self.get_identity(c, row["created_by"])
        return {
            "id": row["id"],
            "title": row["title"],
            "status": row["status"],
            "created_by": creator.name,
            "created_at": row["created_at"],
            "last_activity": row["last_activity"],
            "participants": self.participant_names(c, row["id"]),
        }

    # messages

    def insert_message(
        self,
        c: sqlite3.Connection,
        *,
        thread_id: str,
        group_id: str,
        from_identity: str,
        to_identity: str | None,
        kind: str | None,
        body: str,
        refs: list[str],
    ) -> sqlite3.Row:
        mid = new_id("m")
        c.execute(
            "INSERT INTO messages (id, thread_id, group_id, from_identity, to_identity, kind, "
            "body, refs, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                mid, thread_id, group_id, from_identity, to_identity, kind, body,
                json.dumps(refs), self.now(),
            ),
        )  # fmt: skip
        return self.get_message(c, mid)  # type: ignore[return-value]

    def get_message(self, c: sqlite3.Connection, message_id: str) -> sqlite3.Row | None:
        return c.execute(f"{_MESSAGE_SELECT} WHERE m.id = ?", (message_id,)).fetchone()

    @staticmethod
    def message_dict(row: sqlite3.Row) -> dict[str, Any]:
        """Public message shape from a `_MESSAGE_SELECT` row. Retired identities are
        still named; renderers mark them."""
        return {
            "id": row["id"],
            "seq": row["seq"],
            "thread": row["thread_id"],
            "group": row["group_name"],
            "from": row["from_name"],
            "to": row["to_name"],
            "kind": row["kind"],
            "body": row["body"],
            "refs": json.loads(row["refs"]),
            "created_at": row["created_at"],
        }

    # inbox and deliveries

    def inbox(
        self, c: sqlite3.Connection, identity_id: str, thread_id: str | None, limit: int
    ) -> list[sqlite3.Row]:
        """Oldest-first messages for `identity_id` that are unacked and not currently leased.

        Returns up to `limit + 1` rows so the caller can compute `has_more`.
        """
        return c.execute(
            f"""
            {_MESSAGE_SELECT}
            JOIN participants p ON p.thread_id = m.thread_id AND p.identity_id = :me
            WHERE m.from_identity != :me
              AND (:thread IS NULL OR m.thread_id = :thread)
              AND NOT EXISTS (SELECT 1 FROM receipts r
                              WHERE r.message_seq = m.seq AND r.identity_id = :me)
              AND NOT EXISTS (SELECT 1 FROM delivery_items di
                              JOIN deliveries d ON d.id = di.delivery_id
                              WHERE di.message_seq = m.seq AND d.identity_id = :me
                                AND d.acked_at IS NULL AND d.cancelled_at IS NULL
                                AND d.lease_expires > :now)
            ORDER BY m.seq
            LIMIT :limit
            """,
            {"me": identity_id, "thread": thread_id, "now": self.now(), "limit": limit + 1},
        ).fetchall()

    def unread_elsewhere(
        self, c: sqlite3.Connection, identity_id: str, thread_id: str | None
    ) -> int:
        """Inbox messages (unacked, not currently leased) outside `thread_id`; 0 if unfiltered.

        Tells an agent waiting on one thread that other threads have messages for it."""
        if thread_id is None:
            return 0
        row = c.execute(
            """
            SELECT count(*) FROM messages m
            JOIN participants p ON p.thread_id = m.thread_id AND p.identity_id = :me
            WHERE m.from_identity != :me AND m.thread_id != :thread
              AND NOT EXISTS (SELECT 1 FROM receipts r
                              WHERE r.message_seq = m.seq AND r.identity_id = :me)
              AND NOT EXISTS (SELECT 1 FROM delivery_items di
                              JOIN deliveries d ON d.id = di.delivery_id
                              WHERE di.message_seq = m.seq AND d.identity_id = :me
                                AND d.acked_at IS NULL AND d.cancelled_at IS NULL
                                AND d.lease_expires > :now)
            """,
            {"me": identity_id, "thread": thread_id, "now": self.now()},
        ).fetchone()
        return row[0]

    def create_delivery(
        self,
        c: sqlite3.Connection,
        session_id: str,
        identity_id: str,
        message_seqs: list[int],
        lease_s: float,
    ) -> str:
        did = new_id("d")
        c.execute(
            "INSERT INTO deliveries (id, session_id, identity_id, created_at, lease_expires) "
            "VALUES (?, ?, ?, ?, ?)",
            (did, session_id, identity_id, self.now(), self.later(lease_s)),
        )
        c.executemany(
            "INSERT INTO delivery_items (delivery_id, message_seq) VALUES (?, ?)",
            [(did, seq) for seq in message_seqs],
        )
        return did

    def get_delivery(self, c: sqlite3.Connection, delivery_id: str) -> sqlite3.Row | None:
        return c.execute("SELECT * FROM deliveries WHERE id = ?", (delivery_id,)).fetchone()

    def ack_delivery(self, c: sqlite3.Connection, delivery_id: str, identity_id: str) -> int:
        """Write receipts for a delivery's items; returns how many were new."""
        now = self.now()
        cur = c.execute(
            "INSERT OR IGNORE INTO receipts (message_seq, identity_id, acked_at, delivery_id) "
            "SELECT message_seq, ?, ?, delivery_id FROM delivery_items WHERE delivery_id = ?",
            (identity_id, now, delivery_id),
        )
        c.execute("UPDATE deliveries SET acked_at = ? WHERE id = ?", (now, delivery_id))
        return cur.rowcount

    def cancel_delivery(self, c: sqlite3.Connection, delivery_id: str) -> None:
        c.execute("UPDATE deliveries SET cancelled_at = ? WHERE id = ?", (self.now(), delivery_id))

    def pending_for(self, c: sqlite3.Connection, identity_id: str) -> list[sqlite3.Row]:
        """Admin view: messages not yet acked by `identity_id`, with `leased` set for those
        currently leased (the inbox query, minus the lease exclusion)."""
        return c.execute(
            f"""
            {_MESSAGE_SELECT_LEASED}
            JOIN participants p ON p.thread_id = m.thread_id AND p.identity_id = :me
            WHERE m.from_identity != :me
              AND NOT EXISTS (SELECT 1 FROM receipts r
                              WHERE r.message_seq = m.seq AND r.identity_id = :me)
            ORDER BY m.seq
            """,
            {"me": identity_id, "now": self.now()},
        ).fetchall()

    def thread_deliveries(self, c: sqlite3.Connection, thread_id: str) -> list[dict[str, Any]]:
        """Deliveries that carried messages from a thread, with their lease state (admin UI)."""
        rows = c.execute(
            """
            SELECT d.*, i.name AS identity_name, group_concat(m.id, ' ') AS message_ids
            FROM deliveries d
            JOIN delivery_items di ON di.delivery_id = d.id
            JOIN messages m ON m.seq = di.message_seq
            JOIN identities i ON i.id = d.identity_id
            WHERE m.thread_id = ?
            GROUP BY d.id
            ORDER BY d.created_at, d.id
            """,
            (thread_id,),
        ).fetchall()
        now = self.now()
        out = []
        for r in rows:
            if r["acked_at"]:
                state = "acked"
            elif r["cancelled_at"]:
                state = "cancelled"
            elif r["lease_expires"] <= now:
                state = "expired"
            else:
                state = "leased"
            out.append(
                {
                    "id": r["id"],
                    "agent": r["identity_name"],
                    "session": r["session_id"],
                    "created_at": r["created_at"],
                    "lease_expires": r["lease_expires"],
                    "acked_at": r["acked_at"],
                    "cancelled_at": r["cancelled_at"],
                    "state": state,
                    "messages": r["message_ids"].split(" "),
                }
            )
        return out

    # history

    def history_latest(
        self, c: sqlite3.Connection, group_id: str, thread_id: str | None, last_n: int
    ) -> tuple[list[sqlite3.Row], bool]:
        """The most recent `last_n` messages, chronological; and whether older ones exist."""
        rows = c.execute(
            f"""
            SELECT * FROM ({_MESSAGE_SELECT}
                           WHERE m.group_id = :group AND (:thread IS NULL OR m.thread_id = :thread)
                           ORDER BY m.seq DESC LIMIT :n)
            ORDER BY seq
            """,
            {"group": group_id, "thread": thread_id, "n": last_n + 1},
        ).fetchall()
        has_more = len(rows) > last_n
        return (rows[1:] if has_more else rows), has_more

    def history_after(
        self, c: sqlite3.Connection, group_id: str, thread_id: str | None, after: int, limit: int
    ) -> tuple[list[sqlite3.Row], bool]:
        rows = c.execute(
            f"""
            {_MESSAGE_SELECT}
            WHERE m.group_id = :group AND (:thread IS NULL OR m.thread_id = :thread)
              AND m.seq > :after
            ORDER BY m.seq LIMIT :n
            """,
            {"group": group_id, "thread": thread_id, "after": after, "n": limit + 1},
        ).fetchall()
        return rows[:limit], len(rows) > limit

    # blobs

    def missing_blobs(self, c: sqlite3.Connection, group_id: str, blob_ids: list[str]) -> list[str]:
        if not blob_ids:
            return []
        rows = c.execute(
            f"SELECT id FROM blobs WHERE group_id = ? AND id IN ({','.join('?' * len(blob_ids))})",
            (group_id, *blob_ids),
        ).fetchall()
        found = {r["id"] for r in rows}
        return [b for b in blob_ids if b not in found]

    # idempotency

    def get_idempotent(
        self, c: sqlite3.Connection, session_id: str, key: str, ttl_s: float
    ) -> dict[str, Any] | None:
        row = c.execute(
            "SELECT response FROM idempotency WHERE session_id = ? AND key = ? AND created_at >= ?",
            (session_id, key, self.ago(ttl_s)),
        ).fetchone()
        return json.loads(row["response"]) if row else None

    def put_idempotent(
        self, c: sqlite3.Connection, session_id: str, key: str, response: dict, ttl_s: float
    ) -> None:
        c.execute("DELETE FROM idempotency WHERE created_at < ?", (self.ago(ttl_s),))
        c.execute(
            "INSERT OR REPLACE INTO idempotency (key, session_id, response, created_at) "
            "VALUES (?, ?, ?, ?)",
            (key, session_id, json.dumps(response), self.now()),
        )

    # events

    def add_event(
        self,
        c: sqlite3.Connection,
        type: str,
        *,
        group_id: str | None = None,
        identity_id: str | None = None,
        session_id: str | None = None,
        thread_id: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> None:
        c.execute(
            "INSERT INTO events (id, ts, group_id, identity_id, session_id, thread_id, type, "
            "payload) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                new_id("e"),
                self.now(),
                group_id,
                identity_id,
                session_id,
                thread_id,
                type,
                json.dumps(payload or {}),
            ),
        )

    def list_events(self, **filters: str) -> list[dict[str, Any]]:
        """Events in insertion order, filtered by exact column values (tests/admin)."""
        if unknown := set(filters) - _EVENT_FILTERS:
            raise ValueError(f"unknown event filters: {sorted(unknown)}")
        where = " AND ".join(f"{k} = :{k}" for k in filters) or "1"
        rows = self.db.conn().execute(f"SELECT * FROM events WHERE {where} ORDER BY seq", filters)
        return [dict(r) | {"payload": json.loads(r["payload"])} for r in rows]


# Messages joined with the names the public shape needs; alias `m`.
_MESSAGE_SELECT = """
    SELECT m.*, f.name AS from_name, t.name AS to_name, g.name AS group_name
    FROM messages m
    JOIN identities f ON f.id = m.from_identity
    LEFT JOIN identities t ON t.id = m.to_identity
    JOIN groups g ON g.id = m.group_id
"""

_MESSAGE_SELECT_LEASED = """
    SELECT m.*, f.name AS from_name, t.name AS to_name, g.name AS group_name,
      EXISTS (SELECT 1 FROM delivery_items di JOIN deliveries d ON d.id = di.delivery_id
              WHERE di.message_seq = m.seq AND d.identity_id = :me AND d.acked_at IS NULL
                AND d.cancelled_at IS NULL AND d.lease_expires > :now) AS leased
    FROM messages m
    JOIN identities f ON f.id = m.from_identity
    LEFT JOIN identities t ON t.id = m.to_identity
    JOIN groups g ON g.id = m.group_id
"""

_EVENT_FILTERS = {"type", "group_id", "identity_id", "session_id", "thread_id"}

# An identity is active if it is agent-origin and has a live session heartbeating since :cutoff.
_ACTIVE_SQL = """
    i.origin = 'agent' AND EXISTS (
        SELECT 1 FROM sessions s
        WHERE s.identity_id = i.id AND s.ended_at IS NULL AND s.last_heartbeat >= :cutoff)
"""
