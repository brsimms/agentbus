"""Read-only activity aggregates for the Explore page, and the `delivery` stream frame.

Who sent to whom in a window: a message with a `to_identity` is an edge to that identity; a
plain thread reply (no `to_identity`) is an edge to every other participant of its thread who
had joined by then. Participants who left since are gone from `participants`, so a reply's
recipients are approximated by who is still a participant (documented).

Unread is per recipient and live only: messages in its threads, from others, with no receipt
(not yet acked), and of those, how many are leased right now. Humans never ack (they read in
the UI), so their unread would only grow: it's null for them, and no frame is published.
"""

import threading
from datetime import timedelta
from typing import Any

from agentbus.clock import from_iso, to_iso
from agentbus.hub.errors import ApiError
from agentbus.hub.identity import Caller, admin_viewer, list_agents
from agentbus.hub.repo import THREAD_REV, in_window
from agentbus.hub.state import Hub

MAX_WINDOW_DAYS = 366  # beyond this, use a narrower window (cost grows with the window)
MAX_BUCKETS = 300  # the hub picks a bucket size so a series has at most this many
BUCKET_SIZES = (60, 300, 900, 3600, 3 * 3600, 6 * 3600, 86400, 7 * 86400, 30 * 86400)
PREVIEW_CHARS = 140
RECENT_MAX = 200  # the window's latest messages, for ticks and drill-downs
UNTAGGED = ""  # the key for messages without a kind


def _ts(value: str | None, what: str) -> str | None:
    if value is None:
        return None
    try:
        return to_iso(from_iso(value))
    except ValueError:
        raise ApiError(422, "invalid_time", f"{what} must be an ISO 8601 time") from None


def time_range(since: str | None, until: str | None, now: str) -> tuple[str | None, str | None]:
    """Normalized `since`/`until`; a `since` alone runs to `now`, and an `until` alone stays
    open-ended at the start. 422 if unparseable or empty. The thread list's time filter
    takes these as given; `_window` adds the activity limits."""
    since_ts, until_ts = _ts(since, "since"), _ts(until, "until")
    if since_ts is not None and until_ts is None:
        until_ts = now
    if since_ts is not None and until_ts is not None and since_ts >= until_ts:
        raise ApiError(422, "invalid_window", "since must be before until")
    return since_ts, until_ts


def _window(hub: Hub, since: str | None, until: str | None) -> tuple[str | None, str]:
    now = hub.repo.now()
    since_ts, until_ts = time_range(since, until, now)
    until_ts = until_ts or now
    if since_ts is not None and from_iso(until_ts) - from_iso(since_ts) > timedelta(
        days=MAX_WINDOW_DAYS
    ):
        raise ApiError(422, "window_too_large", f"at most {MAX_WINDOW_DAYS} days")
    return since_ts, until_ts


# The window's messages, then one row per (message, recipient): see the module docstring.
_EDGES = f"""
WITH win AS (
  SELECT * FROM messages WHERE group_id = :g AND {in_window()}
), edges AS (
  SELECT w.seq, w.thread_id, w.kind, w.created_at, w.from_identity AS src, w.to_identity AS dst
  FROM win w WHERE w.to_identity IS NOT NULL
  UNION ALL
  SELECT w.seq, w.thread_id, w.kind, w.created_at, w.from_identity, p.identity_id
  FROM win w JOIN participants p ON p.thread_id = w.thread_id
  WHERE w.to_identity IS NULL AND p.identity_id != w.from_identity
    AND p.joined_at <= w.created_at
)
"""


def _watermark(c, group_id: str, until: str) -> int:
    """The newest message seq the snapshot's counts include: of the messages created by `until`.
    One committed after `until` was computed is in the snapshot but not counted, and
        must not be marked as counted."""
    return c.execute(
        "SELECT coalesce(max(seq), 0) FROM messages WHERE group_id = ? AND created_at <= ?",
        (group_id, until),
    ).fetchone()[0]


def _unread(c, identity_ids: list[str], now: str) -> dict[str, tuple[int, int]]:
    """identity id -> (unread, leased): messages in its threads from others with no receipt,
    and of those, how many sit in a live lease."""
    out: dict[str, tuple[int, int]] = {}
    for iid in identity_ids:
        row = c.execute(
            """
            SELECT count(*) AS unread,
              coalesce(sum(EXISTS (
                SELECT 1 FROM delivery_items di JOIN deliveries d ON d.id = di.delivery_id
                WHERE di.message_seq = m.seq AND d.identity_id = :i AND d.acked_at IS NULL
                  AND d.cancelled_at IS NULL AND d.lease_expires > :now)), 0) AS leased
            FROM messages m JOIN participants p ON p.thread_id = m.thread_id
            WHERE p.identity_id = :i AND m.from_identity != :i
              AND NOT EXISTS (SELECT 1 FROM receipts r
                              WHERE r.message_seq = m.seq AND r.identity_id = :i)
            """,
            {"i": iid, "now": now},
        ).fetchone()
        out[iid] = (row["unread"], row["leased"])
    return out


def activity(hub: Hub, group: str, since: str | None, until: str | None) -> dict[str, Any]:
    viewer: Caller = admin_viewer(hub, group)
    since_ts, until_ts = _window(hub, since, until)
    p = {"g": viewer.group_id, "since": since_ts, "until": until_ts}
    with hub.db.snapshot() as c:
        idents = c.execute(
            "SELECT id, name, origin, created_at, retired_at FROM identities WHERE group_id = ?",
            (viewer.group_id,),
        ).fetchall()
        names = {r["id"]: r["name"] for r in idents}
        # Explore keys agents by name, and a retired identity's name can be taken again: the
        # two are one agent, spoken for by the live identity, else the newest.
        current: dict[str, Any] = {}
        for r in idents:
            cur = current.get(r["name"])
            if cur is None or (cur["retired_at"] is not None and (
                    r["retired_at"] is None or r["created_at"] > cur["created_at"])):  # fmt: skip
                current[r["name"]] = r
        sent: dict[str, int] = {}
        last_sent: dict[str, str] = {}
        for r in c.execute(
            f"""SELECT from_identity AS f, count(*) AS n, max(created_at) AS last FROM messages
                WHERE group_id = :g AND {in_window()} GROUP BY from_identity""",
            p,
        ):
            name = names[r["f"]]
            sent[name] = sent.get(name, 0) + r["n"]
            last_sent[name] = max(last_sent.get(name, ""), r["last"])
        # Undirected: a thread is a back-and-forth, so one entry per pair of names, a < b,
        # with each direction's count.
        pairs: dict[tuple[str, str], dict[str, Any]] = {}
        received: dict[str, int] = {}
        last_received: dict[str, str] = {}
        for r in c.execute(
            _EDGES
            + """
            SELECT src, dst, kind, count(*) AS n, min(created_at) AS first,
                   max(created_at) AS last FROM edges
            GROUP BY src, dst, kind""",
            p,
        ):
            src, dst, n = names[r["src"]], names[r["dst"]], r["n"]
            received[dst] = received.get(dst, 0) + n
            last_received[dst] = max(last_received.get(dst, ""), r["last"])
            if src == dst:
                continue  # a retired name and its successor: counted, but not a pair
            a, b = sorted((src, dst))
            pair = pairs.setdefault((a, b), {
                "a": a, "b": b, "count": 0, "from_a": 0, "from_b": 0, "threads": set(),
                "kinds": {}, "first_at": r["first"], "last_at": r["last"]})  # fmt: skip
            pair["first_at"] = min(pair["first_at"], r["first"])
            pair["last_at"] = max(pair["last_at"], r["last"])
            pair["count"] += n
            pair["from_a" if src == a else "from_b"] += n
            kind = r["kind"] if r["kind"] is not None else UNTAGGED
            pair["kinds"][kind] = pair["kinds"].get(kind, 0) + n
        for r in c.execute(_EDGES + "SELECT DISTINCT src, dst, thread_id FROM edges", p):
            src, dst = names[r["src"]], names[r["dst"]]
            if src != dst:
                pairs[tuple(sorted((src, dst)))]["threads"].add(r["thread_id"])
        kinds = {
            (r["kind"] if r["kind"] is not None else UNTAGGED): r["n"]
            for r in c.execute(
                f"SELECT kind, count(*) AS n FROM messages WHERE group_id = :g AND {in_window()} "
                "GROUP BY kind ORDER BY n DESC", p)
        }  # fmt: skip
        # Per kind, for the kind panel: who sent it, which threads, and when last.
        kind_stats: dict[str, dict[str, Any]] = {}
        for r in c.execute(
            f"""SELECT kind, from_identity AS f, thread_id, count(*) AS n,
                       max(created_at) AS last FROM messages
                WHERE group_id = :g AND {in_window()} GROUP BY kind, from_identity, thread_id""",
            p,
        ):
            k = kind_stats.setdefault(
                r["kind"] if r["kind"] is not None else UNTAGGED,
                {"by_sender": {}, "threads": set(), "last_at": r["last"]},
            )
            name = names[r["f"]]
            k["by_sender"][name] = k["by_sender"].get(name, 0) + r["n"]
            k["threads"].add(r["thread_id"])
            k["last_at"] = max(k["last_at"], r["last"])
        threads = [dict(r) for r in c.execute(
            f"""SELECT t.id, t.title, t.status, count(m.seq) AS count, t.last_activity
                FROM threads t JOIN messages m ON m.thread_id = t.id
                WHERE t.group_id = :g AND {in_window("m")}
                GROUP BY t.id ORDER BY max(m.seq) DESC""", p)]  # fmt: skip
        for t in threads:  # so the page can derive an agent's threads
            t["participants"] = hub.repo.participant_names(c, t["id"])
        last = c.execute(
            f"""SELECT m.id, m.seq, m.thread_id, t.title, m.from_identity, m.to_identity, m.kind,
                       m.body, m.created_at
                FROM messages m JOIN threads t ON t.id = m.thread_id
                WHERE m.group_id = :g AND {in_window("m")}
                ORDER BY m.seq DESC LIMIT 1""", p).fetchone()  # fmt: skip
        # In the same snapshot: the newest message seq it reflects (frames with a higher seq are
        # new to it), and the window's latest messages for the timeline and drill-downs.
        seq = _watermark(c, viewer.group_id, until_ts)
        open_threads = [r[0] for r in c.execute(
            "SELECT id FROM threads WHERE group_id = ? AND status = 'open' ORDER BY id",
            (viewer.group_id,))]  # fmt: skip
        # The revision of every thread of the group in this snapshot, so a live thread frame
        # older than it is ignored: the open count covers threads outside the window too, and
        # a quiet closed one must not be reopened by a stale summary.
        thread_revs = dict(c.execute(
            f"SELECT t.id, {THREAD_REV.format(t='t.id')} FROM threads t WHERE t.group_id = ?",
            (viewer.group_id,)).fetchall())  # fmt: skip
        recent = [
            {"id": r["id"], "seq": r["seq"], "thread": r["thread_id"], "from": names.get(r["f"]),
             "to": names.get(r["t"]), "kind": r["kind"], "created_at": r["created_at"],
             "preview": (r["body"].splitlines() or [""])[0][:PREVIEW_CHARS]}
            for r in reversed(c.execute(
                f"""SELECT id, seq, thread_id, from_identity AS f, to_identity AS t, kind, body,
                           created_at FROM messages
                    WHERE group_id = :g AND {in_window()}
                    ORDER BY seq DESC LIMIT :n""", p | {"n": RECENT_MAX}).fetchall())
        ]  # fmt: skip
        unread = _unread(
            c, [r["id"] for r in current.values() if r["origin"] != "human"], hub.repo.now()
        )
    presence = {a["name"]: a for a in list_agents(hub, viewer.group_id)}
    agents = []
    for name in sorted(current):
        a, iid = presence.get(name), current[name]["id"]
        if a is None and not sent.get(name) and not received.get(name):
            continue  # retired and silent in this window
        agents.append({
            "name": name, "origin": a["origin"] if a else current[name]["origin"],
            "sent": sent.get(name, 0), "received": received.get(name, 0),
            "active": bool(a and a["active"]), "listening": bool(a and a.get("listening")),
            "unread": unread[iid][0] if iid in unread else None,
            "leased": unread[iid][1] if iid in unread else None,
            "joined_at": current[name]["created_at"],
            "last_sent": last_sent.get(name), "last_received": last_received.get(name),
            "threads": sum(name in t["participants"] for t in threads),
        })  # fmt: skip
    return {
        "group": group,
        "window": {"since": since_ts, "until": until_ts},
        "seq": seq,
        "open_threads": open_threads,
        "thread_revs": thread_revs,
        "total": sum(sent.values()),
        "recent": recent,
        "agents": agents,
        "pairs": [
            v | {"threads": sorted(v["threads"])}
            for v in sorted(pairs.values(), key=lambda v: (-v["count"], v["a"], v["b"]))
        ],
        "threads": threads,
        "kinds": kinds,
        "kind_stats": {k: v | {"threads": sorted(v["threads"])} for k, v in kind_stats.items()},
        "last_message": None
        if last is None
        else {
            "id": last["id"],
            "seq": last["seq"],
            "thread": last["thread_id"],
            "thread_title": last["title"],
            "from": names.get(last["from_identity"]),
            "to": names.get(last["to_identity"]),
            "kind": last["kind"],
            "created_at": last["created_at"],
            "preview": (last["body"].splitlines() or [""])[0][:PREVIEW_CHARS],
        },
    }


def _buckets(start: float, end: float, size: int) -> int:
    """How many epoch-aligned buckets cover [start, end], both ends included."""
    return int(end // size) - int(start // size) + 1


def _bucket_size(start: float, end: float, requested: int | None) -> int:
    if requested is not None:
        if requested < 1:
            raise ApiError(422, "invalid_bucket", "bucket must be at least 1 second")
        if _buckets(start, end, requested) > MAX_BUCKETS:
            raise ApiError(422, "too_many_buckets", f"at most {MAX_BUCKETS} buckets; widen it")
        return requested
    for size in BUCKET_SIZES:
        if _buckets(start, end, size) <= MAX_BUCKETS:
            return size
    # Longer than 300 x 30 days (only possible without `since`): whole days, as many as needed.
    size = BUCKET_SIZES[-1]
    while _buckets(start, end, size) > MAX_BUCKETS:
        size += 86400
    return size


def series(
    hub: Hub, group: str, since: str | None, until: str | None, bucket: int | None
) -> dict[str, Any]:
    """Message counts per time bucket, per thread and per sender. Buckets are aligned to the
    epoch, cover the whole window (zeros included) and are oldest first."""
    viewer = admin_viewer(hub, group)
    since_ts, until_ts = _window(hub, since, until)
    with hub.db.snapshot() as c:
        if since_ts is None:  # "all": from the group's first message (or an empty hour)
            first = c.execute(
                "SELECT min(created_at) FROM messages WHERE group_id = ?", (viewer.group_id,)
            ).fetchone()[0]
            since_ts = first or to_iso(from_iso(until_ts) - timedelta(hours=1))
        start, end = from_iso(since_ts).timestamp(), from_iso(until_ts).timestamp()
        size = _bucket_size(start, end, bucket)
        first_bucket = int(start // size) * size
        n = _buckets(start, end, size)  # at most MAX_BUCKETS, always
        seq = _watermark(c, viewer.group_id, until_ts)
        rows = c.execute(
            f"""SELECT m.created_at, m.thread_id, i.name AS sender FROM messages m
                JOIN identities i ON i.id = m.from_identity
                WHERE m.group_id = :g AND {in_window("m")}""",
            {"g": viewer.group_id, "since": since_ts, "until": until_ts},
        ).fetchall()
    epoch = from_iso("1970-01-01T00:00:00Z")
    buckets: list[dict[str, Any]] = [
        {"ts": to_iso(epoch + timedelta(seconds=first_bucket + k * size)), "total": 0,
         "by_thread": {}, "by_sender": {}}
        for k in range(n)
    ]  # fmt: skip
    for r in rows:
        k = int((from_iso(r["created_at"]).timestamp() - first_bucket) // size)
        b = buckets[k]
        b["total"] += 1
        b["by_thread"][r["thread_id"]] = b["by_thread"].get(r["thread_id"], 0) + 1
        b["by_sender"][r["sender"]] = b["by_sender"].get(r["sender"], 0) + 1
    return {
        "group": group, "window": {"since": since_ts, "until": until_ts}, "seq": seq,
        "bucket_s": size,
        "buckets": buckets,
    }  # fmt: skip


# Counting and publishing happen under one lock, so frames go out in the order their counts were
# read: a count read after a later commit can never be overtaken by one read before it
# Each caller has already committed, so this never holds up a transaction.
_publish_lock = threading.Lock()


def publish_unread(hub: Hub, identity_ids: list[str]) -> None:
    """After commit: each identity's current unread and leased counts, as a `delivery` frame on
    its group's stream. Called wherever they change: a send (recipients and sender), a
    lease, an ack, a cancel, an expiry, a session end that cancelled leases, joining or leaving
    a thread, and an archive or delete that removed threads."""
    ids = list(dict.fromkeys(i for i in identity_ids if i))
    if not ids:
        return
    with _publish_lock:
        _publish_unread(hub, ids)


def _publish_unread(hub: Hub, ids: list[str]) -> None:
    c = hub.db.conn()
    marks = ",".join("?" * len(ids))
    rows = {  # humans never ack, so they have no unread count
        r["id"]: (r["group_id"], r["name"])
        for r in c.execute(
            f"SELECT id, group_id, name FROM identities WHERE origin = 'agent' AND id IN ({marks})",
            ids,
        )
    }
    counts = _unread(c, list(rows), hub.repo.now())
    for iid in ids:  # in the caller's order (recipients first)
        if iid not in rows:
            continue
        group_id, name = rows[iid]
        unread, leased = counts[iid]
        hub.publish(group_id, "delivery", {"identity": name, "unread": unread, "leased": leased})
