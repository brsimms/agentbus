"""Group-scoped viewing beyond history: search, events, thread export."""

import json
import sqlite3
from typing import Any

from agentbus.hub.blobs import blob_path, meta_dict
from agentbus.hub.errors import ApiError
from agentbus.hub.identity import Caller
from agentbus.hub.repo import in_window, pending_counts
from agentbus.hub.state import Hub
from agentbus.mime import is_text

SEARCH_DEFAULT, SEARCH_MAX = 50, 200
TITLE_MATCHES_MAX = 20
EVENTS_DEFAULT, EVENTS_MAX = 100, 500
INLINE_BLOB_MAX_BYTES = 32 * 1024
THREAD_PAGE_SIZE = 100


def _range(name: str, value: int, maximum: int) -> None:
    if not 1 <= value <= maximum:
        raise ApiError(422, f"invalid_{name}", f"{name} must be between 1 and {maximum}")


def _paging(
    last_n: int | None, after: int | None, limit: int | None, default: int, maximum: int
) -> tuple[int, int | None]:
    """History-style modes: latest `last_n` (or `limit`), or `limit` after a cursor."""
    if after is not None and last_n is not None:
        raise ApiError(422, "conflicting_params", "use either last_n or after, not both")
    if after is not None and after < 0:
        raise ApiError(422, "invalid_after", "after must be a non-negative seq")
    n = last_n if last_n is not None else (limit if limit is not None else default)
    _range("last_n" if last_n is not None else "limit", n, maximum)
    return n, after


def _page(rows: list[sqlite3.Row], n: int, after: int | None) -> tuple[list[sqlite3.Row], bool]:
    """Rows came back newest-first (latest mode) or oldest-first (after mode), n+1 of them."""
    has_more = len(rows) > n
    rows = rows[:n]
    if after is None:
        rows.reverse()
    return rows, has_more


def _thread_scope(hub: Hub, c: sqlite3.Connection, caller: Caller, thread_id: str | None) -> None:
    if thread_id is None:
        return
    row = hub.repo.get_thread(c, thread_id)
    if row is None or row["group_id"] != caller.group_id:
        raise ApiError(404, "thread_not_found", thread_id)


# search


def search(
    hub: Hub,
    caller: Caller,
    *,
    q: str,
    raw: bool,
    thread_id: str | None,
    agent: str | None,
    after: int | None,
    last_n: int | None,
    limit: int | None,
) -> dict[str, Any]:
    if not q.strip():
        raise ApiError(422, "empty_query", None)
    n, after = _paging(last_n, after, limit, SEARCH_DEFAULT, SEARCH_MAX)
    match = q if raw else '"' + q.replace('"', '""') + '"'
    c = hub.db.conn()
    _thread_scope(hub, c, caller, thread_id)
    order = "DESC" if after is None else "ASC"
    try:
        rows = c.execute(
            f"""
            SELECT m.*, f.name AS from_name, t.name AS to_name, g.name AS group_name,
                   snippet(messages_fts, 0, '[', ']', '…', 12) AS snippet
            FROM messages_fts
            JOIN messages m ON m.seq = messages_fts.rowid
            JOIN identities f ON f.id = m.from_identity
            LEFT JOIN identities t ON t.id = m.to_identity
            JOIN groups g ON g.id = m.group_id
            WHERE messages_fts MATCH :match AND m.group_id = :group
              AND (:thread IS NULL OR m.thread_id = :thread)
              AND (:agent IS NULL OR f.name = :agent)
              AND m.seq > :after
            ORDER BY m.seq {order}
            LIMIT :n
            """,
            {
                "match": match,
                "group": caller.group_id,
                "thread": thread_id,
                "agent": agent,
                "after": after or 0,
                "n": n + 1,
            },
        ).fetchall()
    except sqlite3.OperationalError as e:
        raise ApiError(400, "bad_query", str(e)) from None
    rows, has_more = _page(rows, n, after)
    out: dict[str, Any] = {
        "results": [{"message": hub.repo.message_dict(r), "snippet": r["snippet"]} for r in rows],
        "has_more": has_more,
    }
    if after is not None:
        out["next_cursor"] = rows[-1]["seq"] if rows else after
    else:
        # Thread titles aren't in the message index: match them separately (first page only,
        # and only for group-wide searches, since a title belongs to no sender).
        out["threads"] = [] if thread_id or agent else _title_matches(hub, c, caller, q)
    return out


def _title_matches(hub: Hub, c: sqlite3.Connection, caller: Caller, q: str) -> list[dict]:
    """Threads whose title contains `q` (case-insensitive), most recently active first."""
    escaped = q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    rows = c.execute(
        "SELECT * FROM threads WHERE group_id = ? AND title LIKE ? ESCAPE '\\' "
        "ORDER BY last_activity DESC LIMIT ?",
        (caller.group_id, f"%{escaped}%", TITLE_MATCHES_MAX),
    ).fetchall()
    return [hub.repo.thread_dict(c, r) for r in rows]


# events


def _event_dict(row: sqlite3.Row, names: dict[str, str], groups: dict[str, str]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "seq": row["seq"],
        "ts": row["ts"],
        "group": groups.get(row["group_id"]),
        "type": row["type"],
        "agent": names.get(row["identity_id"]),
        "session": row["session_id"],
        "thread": row["thread_id"],
        "payload": json.loads(row["payload"]),
    }


def _lookup(c: sqlite3.Connection, group_id: str | None) -> tuple[dict[str, str], dict[str, str]]:
    """Identity and group id -> name maps (one group, or all when group_id is None)."""
    names = {
        r["id"]: r["name"]
        for r in c.execute(
            "SELECT id, name FROM identities WHERE (:g IS NULL OR group_id = :g)", {"g": group_id}
        )
    }
    groups = {r["id"]: r["name"] for r in c.execute("SELECT id, name FROM groups")}
    return names, groups


def events_for(
    hub: Hub,
    group_id: str | None,
    *,
    thread_id: str | None,
    agent: str | None,
    type: str | None,
    after: int | None,
    last_n: int | None,
    limit: int | None,
) -> dict[str, Any]:
    """Events in one group, or in every group when group_id is None (admin only)."""
    n, after = _paging(last_n, after, limit, EVENTS_DEFAULT, EVENTS_MAX)
    c = hub.db.conn()
    order = "DESC" if after is None else "ASC"
    rows = c.execute(
        f"""
        SELECT e.* FROM events e
        LEFT JOIN identities i ON i.id = e.identity_id
        WHERE (:group IS NULL OR e.group_id = :group)
          AND (:thread IS NULL OR e.thread_id = :thread)
          AND (:agent IS NULL OR i.name = :agent)
          AND (:type IS NULL OR e.type = :type)
          AND e.seq > :after
        ORDER BY e.seq {order}
        LIMIT :n
        """,
        {
            "group": group_id,
            "thread": thread_id,
            "agent": agent,
            "type": type,
            "after": after or 0,
            "n": n + 1,
        },
    ).fetchall()
    rows, has_more = _page(rows, n, after)
    names, groups = _lookup(c, group_id)
    out: dict[str, Any] = {
        "events": [_event_dict(r, names, groups) for r in rows],
        "has_more": has_more,
    }
    if after is not None:
        out["next_cursor"] = rows[-1]["seq"] if rows else after
    return out


def events(
    hub: Hub,
    caller: Caller,
    *,
    thread_id: str | None,
    agent: str | None,
    type: str | None,
    after: int | None,
    last_n: int | None,
    limit: int | None,
) -> dict[str, Any]:
    _thread_scope(hub, hub.db.conn(), caller, thread_id)
    return events_for(
        hub, caller.group_id, thread_id=thread_id, agent=agent, type=type, after=after,
        last_n=last_n, limit=limit,
    )  # fmt: skip


# the Participants pane


def thread_participants(hub: Hub, caller: Caller, thread_id: str) -> dict[str, Any]:
    """Everyone in a thread with stats relative to it: the export's people (current
    participants, plus anyone who wrote or was addressed), current ones first by when they
    joined, then former ones by name. Unread is activity's definition (no receipt yet; the
    `delivery` frames carry the same), for current agent participants only. Live state, not a
    document: call it inside a snapshot, so `rev` describes exactly these rows."""
    c = hub.db.conn()
    _thread_scope(hub, c, caller, thread_id)
    rows = c.execute(
        """
        SELECT i.id, i.name, i.origin, i.retired_at, p.joined_at,
          (SELECT count(*) FROM messages m
           WHERE m.thread_id = :t AND m.from_identity = i.id) AS sent,
          (SELECT max(created_at) FROM messages m
           WHERE m.thread_id = :t AND m.from_identity = i.id) AS last_sent,
          (SELECT max(ts) FROM events e WHERE e.thread_id = :t AND e.identity_id = i.id
             AND e.type = 'thread_leave') AS left_at
        FROM identities i
        LEFT JOIN participants p ON p.thread_id = :t AND p.identity_id = i.id
        WHERE i.id IN (SELECT identity_id FROM participants WHERE thread_id = :t)
           OR i.id IN (SELECT from_identity FROM messages WHERE thread_id = :t)
           OR i.id IN (SELECT to_identity FROM messages WHERE thread_id = :t)
        ORDER BY p.joined_at IS NULL, p.joined_at, i.name, i.created_at
        """,
        {"t": thread_id},
    ).fetchall()
    out = []
    for r in rows:
        current = r["joined_at"] is not None
        unread = leased = None
        if current and r["origin"] == "agent":
            unread, leased = pending_counts(c, r["id"], hub.repo.now(), thread_id)
        # For a former participant: when it left (its last leave), or, retired without leaving,
        # when it was retired. Its join time went with the participations row.
        left_at = None if current else (r["left_at"] or r["retired_at"])
        out.append({
            "name": r["name"], "origin": r["origin"], "current": current,
            "retired": r["retired_at"] is not None, "joined_at": r["joined_at"],
            "left_at": left_at,
            "sent": r["sent"], "last_sent": r["last_sent"], "unread": unread, "leased": leased,
        })  # fmt: skip
    return {"thread": thread_id, "participants": out}


# thread view and export


_THREAD_MESSAGES = """
    SELECT m.*, f.name AS from_name, t.name AS to_name, g.name AS group_name
    FROM messages m
    JOIN identities f ON f.id = m.from_identity
    LEFT JOIN identities t ON t.id = m.to_identity
    JOIN groups g ON g.id = m.group_id
    WHERE m.thread_id = ?
"""


def thread_view(
    hub: Hub,
    caller: Caller,
    thread_id: str,
    *,
    before: int | None,
    after: int | None,
    around: str | None,
    since: str | None,
    until: str | None,
    focus_range: bool,
) -> dict[str, Any]:
    if sum(x is not None for x in (before, after, around)) + focus_range > 1:
        raise ApiError(422, "conflicting_params", "choose one of before, after, around or focus")
    if focus_range and since is None and until is None:
        raise ApiError(422, "missing_range", "focus=range requires since or until")
    c = hub.db.conn()
    _thread_scope(hub, c, caller, thread_id)
    first, latest = c.execute(
        """SELECT (SELECT min(seq) FROM messages WHERE thread_id = :t),
                  (SELECT coalesce(max(seq), 0) FROM messages WHERE thread_id = :t)""",
        {"t": thread_id},
    ).fetchone()
    range_stats = None
    if since is not None or until is not None:
        count, start, total = c.execute(
            f"""SELECT count(*), min(seq), (SELECT count(*) FROM messages WHERE thread_id = :t)
                FROM messages WHERE thread_id = :t AND {in_window(since, until)}""",
            {"t": thread_id, "since": since, "until": until},
        ).fetchone()
        range_stats = {"count": count, "total": total, "first_seq": start}

    focus = range_stats["first_seq"] if focus_range and range_stats else None
    if around is not None:
        row = c.execute(
            "SELECT seq FROM messages WHERE id = ? AND thread_id = ?", (around, thread_id)
        ).fetchone()
        if row is None:
            raise ApiError(404, "message_not_found", around)
        focus = row["seq"]

    def older(seq: int | None, limit: int) -> list[sqlite3.Row]:
        if seq is None:
            rows = c.execute(
                f"{_THREAD_MESSAGES} ORDER BY m.seq DESC LIMIT ?", (thread_id, limit)
            ).fetchall()
        else:
            rows = c.execute(
                f"{_THREAD_MESSAGES} AND m.seq < ? ORDER BY m.seq DESC LIMIT ?",
                (thread_id, seq, limit),
            ).fetchall()
        rows.reverse()
        return rows

    def newer(seq: int, limit: int) -> list[sqlite3.Row]:
        return c.execute(
            f"{_THREAD_MESSAGES} AND m.seq > ? ORDER BY m.seq LIMIT ?",
            (thread_id, seq, limit),
        ).fetchall()

    n = THREAD_PAGE_SIZE
    if focus is not None:
        right = newer(focus - 1, n - (20 if focus_range else n // 2))
        left = older(focus, n - len(right))
        spare = n - len(left) - len(right)
        rows = left + right
        if spare:
            rows += newer(rows[-1]["seq"], spare)
    elif after is not None:
        rows = newer(after, n)
    else:
        rows = older(before, n)

    return _thread_data(hub, caller, thread_id, rows, inline_blobs=False) | {
        "has_older": first is not None and (first < rows[0]["seq"] if rows else after is not None),
        "has_newer": latest > rows[-1]["seq"] if rows else before is not None and latest > 0,
        "latest_seq": latest,
        "focus_seq": focus,
        "range": range_stats,
    }


def export_thread(
    hub: Hub, caller: Caller, thread_id: str, *, inline_blobs: bool, with_events: bool
) -> dict[str, Any]:
    """Everything needed to render a thread, as JSON-ready data."""
    c = hub.db.conn()
    _thread_scope(hub, c, caller, thread_id)
    msg_rows = c.execute(f"{_THREAD_MESSAGES} ORDER BY m.seq", (thread_id,)).fetchall()
    out = _thread_data(hub, caller, thread_id, msg_rows, inline_blobs=inline_blobs)
    if with_events:
        rows = c.execute(
            # Group-scoped: another group's failed send can name this thread's id.
            "SELECT * FROM events WHERE thread_id = ? AND group_id = ? ORDER BY seq",
            (thread_id, caller.group_id),
        ).fetchall()
        names, groups = _lookup(c, caller.group_id)
        out["events"] = [_event_dict(r, names, groups) for r in rows]
    return out


def _thread_data(
    hub: Hub, caller: Caller, thread_id: str, msg_rows: list[sqlite3.Row], *, inline_blobs: bool
) -> dict[str, Any]:
    c = hub.db.conn()
    thread = hub.repo.get_thread(c, thread_id)
    # Current participants plus everyone who wrote or was addressed, so retired
    # identities (removed from participants) still appear.
    people = c.execute(
        """
        SELECT i.*, EXISTS (SELECT 1 FROM participants p
                            WHERE p.thread_id = :t AND p.identity_id = i.id) AS current
        FROM identities i
        WHERE i.id IN (SELECT identity_id FROM participants WHERE thread_id = :t)
           OR i.id IN (SELECT from_identity FROM messages WHERE thread_id = :t)
           OR i.id IN (SELECT to_identity FROM messages WHERE thread_id = :t)
        ORDER BY i.name
        """,
        {"t": thread_id},
    ).fetchall()
    participants = [
        {
            "name": p["name"],
            "origin": p["origin"],
            "current": bool(p["current"]),
            "retired": p["retired_at"] is not None,
            "retired_at": p["retired_at"],
        }
        for p in people
    ]
    retired = {p["id"]: p["retired_at"] for p in people if p["retired_at"]}
    names = {p["id"]: p["name"] for p in people}

    blob_ids = sorted({b for m in msg_rows for b in json.loads(m["refs"])})
    blobs: dict[str, dict[str, Any]] = {}
    for bid in blob_ids:
        row = c.execute("SELECT * FROM blobs WHERE id = ?", (bid,)).fetchone()
        if row is None:
            continue
        creator = names.get(row["created_by"]) or hub.repo.get_identity(c, row["created_by"]).name
        info = meta_dict(row, creator)
        if inline_blobs and is_text(row["mime"]) and row["size"] <= INLINE_BLOB_MAX_BYTES:
            path = blob_path(hub, row["group_id"], row["id"])
            try:
                info["content"] = path.read_bytes().decode("utf-8", errors="replace")
            except FileNotFoundError:
                info["content"] = None
        blobs[bid] = info

    messages = []
    for m in msg_rows:
        d = hub.repo.message_dict(m)
        d["from_retired"] = m["from_identity"] in retired
        d["to_retired"] = m["to_identity"] in retired
        messages.append(d)

    creator = hub.repo.get_identity(c, thread["created_by"])
    return {
        "thread": {
            "id": thread["id"],
            "group": caller.group,
            "title": thread["title"],
            "status": thread["status"],
            "created_by": creator.name,
            "created_at": thread["created_at"],
            "last_activity": thread["last_activity"],
        },
        "participants": participants,
        "messages": messages,
        "blobs": blobs,
    }


def _who(name: str | None, retired: bool) -> str:
    return f"{name}†" if retired and name else (name or "")


def render_markdown(data: dict[str, Any]) -> str:
    t = data["thread"]
    lines = [f"# {t['title'] or 'Untitled thread'}", ""]
    lines.append(
        f"Thread `{t['id']}` in group `{t['group']}` · status {t['status']} · "
        f"started {t['created_at']} by {t['created_by']}"
    )
    parts = []
    for p in data["participants"]:
        label = _who(p["name"], p["retired"])
        if p["origin"] == "human":
            label += " (human)"
        if not p["current"] and not p["retired"]:
            label += " (left)"
        parts.append(label)
    lines += ["", f"**Participants:** {', '.join(parts)}"]
    if any(p["retired"] for p in data["participants"]):
        retired = [
            f"{p['name']} {p['retired_at'][:10]}" for p in data["participants"] if p["retired"]
        ]
        lines.append(f"† retired: {', '.join(retired)}")
    for m in data["messages"]:
        head = f"**{_who(m['from'], m['from_retired'])}"
        if m["to"]:
            head += f" → {_who(m['to'], m['to_retired'])}"
        head += "**"
        if m["kind"]:
            head += f" · {m['kind']}"
        head += f" · {m['created_at']} · `{m['id']}`"
        lines += ["", "---", "", head, "", m["body"]]
        for bid in m["refs"]:
            b = data["blobs"].get(bid)
            if b is None:
                lines += ["", f"- blob `{bid}` (missing)"]
                continue
            label = f"{b['name'] or bid} ({b['mime']}, {b['size']} bytes)"
            if "content" in b and b["content"] is not None:
                lines += ["", f"`{bid}` {label}:", "", "````", b["content"].rstrip("\n"), "````"]
            else:
                lines += ["", f"- blob `{bid}`: {label}"]
    if "events" in data:
        lines += ["", "---", "", "## Events", ""]
        for e in data["events"]:
            payload = " ".join(f"{k}={v}" for k, v in e["payload"].items())
            lines.append(f"- {e['ts']} {e['type']} {e['agent'] or '-'} {payload}".rstrip())
    return "\n".join(lines) + "\n"
