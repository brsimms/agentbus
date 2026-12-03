"""Periodic bookkeeping: presence transitions and lease-expiry events.

Presence is computed on read; the sweeper only *records* changes:
- `heartbeat_lapse` once per active→inactive transition caused by missing heartbeats;
- a live-stream `presence` event on every transition (joins and session ends publish theirs
  immediately through `PresenceTracker.refresh`; the sweeper catches lapses and resumptions);
- `delivery_expired` once per lease that ran out without ack or cancel.

The tracker's notion of "who was active" is in memory: after a hub restart the first sweep
adopts the current state silently rather than reporting transitions it didn't observe.
"""

import logging
import threading
from typing import Any

from agentbus.hub.activity import publish_unread
from agentbus.hub.state import Hub

log = logging.getLogger("agentbus.hub")

_ACTIVE = """
    SELECT i.id, i.group_id, i.name, i.last_seen FROM identities i
    WHERE i.origin = 'agent' AND i.retired_at IS NULL AND EXISTS (
        SELECT 1 FROM sessions s
        WHERE s.identity_id = i.id AND s.ended_at IS NULL AND s.last_heartbeat >= :cutoff)
"""


class PresenceTracker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active: dict[str, tuple[str, str]] | None = None  # identity -> (group_id, name)

    def _current(self, hub: Hub, only: list[str] | None = None) -> dict[str, dict[str, Any]]:
        c = hub.db.conn()
        sql = _ACTIVE
        params: dict[str, Any] = {"cutoff": hub.repo.ago(hub.repo.presence_window_s)}
        if only is not None:
            sql += f" AND i.id IN ({','.join('?' * len(only))})"
            rows = c.execute(sql.replace(":cutoff", "?"), (params["cutoff"], *only)).fetchall()
        else:
            rows = c.execute(sql, params).fetchall()
        return {r["id"]: dict(r) for r in rows}

    def _publish(self, hub: Hub, group_id: str, name: str, active: bool, last_seen: str | None):
        hub.publish(group_id, "presence", {"name": name, "active": active, "last_seen": last_seen})

    def refresh(self, hub: Hub, identity_ids: list[str]) -> None:
        """Re-evaluate specific identities after a join or session end (no lapse events)."""
        if not identity_ids:
            return
        c = hub.db.conn()
        # Query, state update, and publication all happen under the lock, so an older snapshot
        # (e.g. a sweep that read before this change committed) can never overwrite a newer one.
        with self._lock:
            if self._active is None:
                return  # not started yet; the first sweep adopts the state
            now_active = self._current(hub, identity_ids)
            for iid in identity_ids:
                was, now = iid in self._active, iid in now_active
                if was == now:
                    continue
                row = c.execute(
                    "SELECT group_id, name, last_seen FROM identities WHERE id = ?", (iid,)
                ).fetchone()
                if row is None:
                    continue
                if now:
                    self._active[iid] = (row["group_id"], row["name"])
                else:
                    self._active.pop(iid, None)
                self._publish(hub, row["group_id"], row["name"], now, row["last_seen"])

    def sweep(self, hub: Hub) -> None:
        c = hub.db.conn()
        with self._lock:
            now_active = self._current(hub)
            if self._active is None:  # first sweep: adopt, report nothing
                self._active = {i: (r["group_id"], r["name"]) for i, r in now_active.items()}
                return
            lapsed = [i for i in self._active if i not in now_active]
            resumed = [i for i in now_active if i not in self._active]
            previous = self._active
            self._active = {i: (r["group_id"], r["name"]) for i, r in now_active.items()}
            for iid in lapsed:
                group_id, name = previous[iid]
                row = c.execute("SELECT last_seen FROM identities WHERE id = ?", (iid,)).fetchone()
                last_seen = row["last_seen"] if row else None
                # A lapse means a session is still open but its heartbeats stopped. No open
                # session means an explicit end (recorded as session_ended); a fresh open session
                # means the identity is back. Neither is a lapse, in any interleaving.
                with hub.db.transaction() as tx:
                    # Re-checked in the recording transaction: a stale open session, and no
                    # fresh one (a rejoin may have committed since this sweep's snapshot).
                    lapse = tx.execute(
                        """
                        SELECT EXISTS (SELECT 1 FROM sessions WHERE identity_id = :i
                                       AND ended_at IS NULL AND last_heartbeat < :cutoff)
                           AND NOT EXISTS (SELECT 1 FROM sessions WHERE identity_id = :i
                                           AND ended_at IS NULL AND last_heartbeat >= :cutoff)
                        """,
                        {"i": iid, "cutoff": hub.repo.ago(hub.repo.presence_window_s)},
                    ).fetchone()[0]
                    if lapse:
                        hub.repo.add_event(
                            tx,
                            "heartbeat_lapse",
                            group_id=group_id,
                            identity_id=iid,
                            payload={"last_seen": last_seen},
                        )
                self._publish(hub, group_id, name, False, last_seen)
            for iid in resumed:
                r = now_active[iid]
                self._publish(hub, r["group_id"], r["name"], True, r["last_seen"])


def report_expired_deliveries(hub: Hub) -> int:
    """Record `delivery_expired` once per lapsed lease. Returns how many were reported."""
    with hub.db.transaction() as c:
        rows = c.execute(
            """
            SELECT d.id, d.identity_id, d.session_id, i.group_id,
                   (SELECT count(*) FROM delivery_items di WHERE di.delivery_id = d.id) AS n
            FROM deliveries d JOIN identities i ON i.id = d.identity_id
            WHERE d.acked_at IS NULL AND d.cancelled_at IS NULL AND d.expiry_reported = 0
              AND d.lease_expires <= ?
            """,
            (hub.repo.now(),),
        ).fetchall()
        for r in rows:
            hub.repo.add_event(
                c,
                "delivery_expired",
                group_id=r["group_id"],
                identity_id=r["identity_id"],
                session_id=r["session_id"],
                payload={"delivery_id": r["id"], "count": r["n"]},
            )
            c.execute("UPDATE deliveries SET expiry_reported = 1 WHERE id = ?", (r["id"],))
    publish_unread(hub, [r["identity_id"] for r in rows])  # after commit
    return len(rows)


CHECKPOINT_EVERY_S = 3600  # fold the WAL into the main file hourly


def sweep_once(hub: Hub) -> None:
    hub.presence.sweep(hub)
    report_expired_deliveries(hub)
    now = hub.clock.now().timestamp()
    if now - hub.last_checkpoint >= CHECKPOINT_EVERY_S:
        hub.last_checkpoint = now
        if not hub.db.checkpoint():
            log.info("wal checkpoint deferred: a reader is active")
