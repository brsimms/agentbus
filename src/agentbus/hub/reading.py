"""Inbox reads with lease → ack delivery and history/viewing."""

import asyncio
import functools
import sqlite3
import time
from collections.abc import Awaitable, Callable
from typing import Any

from starlette.concurrency import run_in_threadpool

from agentbus.hub.activity import publish_unread
from agentbus.hub.errors import ApiError
from agentbus.hub.identity import Caller, ending_expired, recheck
from agentbus.hub.state import Hub

INBOX_LIMIT_DEFAULT, INBOX_LIMIT_MAX = 20, 100
LAST_N_DEFAULT, HISTORY_MAX = 20, 200
AFTER_LIMIT_DEFAULT = 50


def _check_range(name: str, value: int, maximum: int) -> None:
    if not 1 <= value <= maximum:
        raise ApiError(422, f"invalid_{name}", f"{name} must be between 1 and {maximum}")


def _thread_scope(hub: Hub, c: sqlite3.Connection, caller: Caller, thread_id: str | None) -> None:
    if thread_id is None:
        return
    thread = hub.repo.get_thread(c, thread_id)
    if thread is None or thread["group_id"] != caller.group_id:
        raise ApiError(404, "thread_not_found", thread_id)


def _forbid_read_only(caller_read_only: bool) -> None:
    if caller_read_only:
        # A stateless inbox would return the same batch forever.
        raise ApiError(403, "read_only_use_history", "read-only sessions use history/search")


# inbox


def _hub_restarting() -> ApiError:
    return ApiError(
        503, "hub_restarting", "the hub is restarting; read again in a few seconds",
        headers={"Retry-After": "1"},
    )  # fmt: skip


def read_inbox(
    hub: Hub,
    caller: Caller,
    *,
    thread_id: str | None,
    limit: int,
    waited_ms: int = 0,
    refuse_during_shutdown: bool = False,
) -> dict[str, Any]:
    """One non-blocking inbox read: lease the oldest eligible messages, if any.

    Inbox selection and lease creation share one write transaction, so concurrent reads for the
    same identity can never lease the same message, and the session is re-verified
    in the transaction that inserts the delivery.
    """
    _check_range("limit", limit, INBOX_LIMIT_MAX)
    _forbid_read_only(caller.read_only)
    repo = hub.repo
    with ending_expired(hub), hub.db.transaction() as c:
        recheck(hub, c, caller, write=False)
        session = repo.get_session(c, caller.session_id)
        _forbid_read_only(repo.get_identity(c, caller.identity_id).read_only or session.read_only)
        _thread_scope(hub, c, caller, thread_id)

        rows = repo.inbox(c, caller.identity_id, thread_id, limit)
        has_more = len(rows) > limit
        rows = rows[:limit]
        if not rows:
            return {
                "delivery_id": None,
                "messages": [],
                "has_more": False,
                "timed_out": False,
                "unread_elsewhere": repo.unread_elsewhere(c, caller.identity_id, thread_id),
            }

        if refuse_during_shutdown and hub.shutting_down:
            # Checked in the leasing transaction itself: a blocking read that was
            # already past the loop's check when shutdown began still leases nothing.
            raise _hub_restarting()
        delivery_id = repo.create_delivery(
            c,
            caller.session_id,
            caller.identity_id,
            [r["seq"] for r in rows],
            hub.config.delivery_lease_s,
        )
        repo.add_event(
            c,
            "read_return",
            group_id=caller.group_id,
            identity_id=caller.identity_id,
            session_id=caller.session_id,
            thread_id=thread_id,
            payload={
                "delivery_id": delivery_id,
                "count": len(rows),
                "waited_ms": waited_ms,
                "has_more": has_more,
            },
        )
        result = {
            "delivery_id": delivery_id,
            "messages": [repo.message_dict(r) for r in rows],
            "has_more": has_more,
            "timed_out": False,
            "unread_elsewhere": repo.unread_elsewhere(c, caller.identity_id, thread_id),
        }
    publish_unread(hub, [caller.identity_id])  # after commit: now leased
    return result


def _own_delivery(hub: Hub, c: sqlite3.Connection, caller: Caller, delivery_id: str):
    delivery = hub.repo.get_delivery(c, delivery_id)
    # Deliveries are scoped to the session that leased them; others' are indistinguishable
    # from nonexistent.
    if delivery is None or delivery["session_id"] != caller.session_id:
        raise ApiError(404, "delivery_not_found", delivery_id)
    return delivery


def _delivery_event(hub: Hub, c: sqlite3.Connection, caller: Caller, type: str, **payload) -> None:
    hub.repo.add_event(
        c,
        type,
        group_id=caller.group_id,
        identity_id=caller.identity_id,
        session_id=caller.session_id,
        payload=payload,
    )


def ack(hub: Hub, caller: Caller, delivery_id: str) -> dict[str, Any]:
    """Write receipts for a delivery. Idempotent; accepted after lease expiry.

    Receipts permanently consume messages, so acking is a write: a session made read-only
    after leasing gets 403 and its lease simply expires.
    """
    with hub.db.transaction() as c:
        recheck(hub, c, caller, write=True)
        delivery = _own_delivery(hub, c, caller, delivery_id)
        if delivery["cancelled_at"] is not None:
            raise ApiError(409, "delivery_cancelled", delivery_id)
        if delivery["acked_at"] is not None:
            return {"ok": True, "acked": 0}
        acked = hub.repo.ack_delivery(c, delivery_id, caller.identity_id)
        expired = delivery["lease_expires"] <= hub.repo.now()
        _delivery_event(
            hub, c, caller, "delivery_acked", delivery_id=delivery_id, count=acked, late=expired
        )
    publish_unread(hub, [caller.identity_id])  # after commit
    return {"ok": True, "acked": acked}


def cancel(hub: Hub, caller: Caller, delivery_id: str) -> dict[str, Any]:
    """Return a delivery's messages to the inbox immediately (shim: MCP cancellation).

    Allowed for read-only sessions: it consumes nothing, only releases a lease.
    """
    with hub.db.transaction() as c:
        recheck(hub, c, caller, write=False)
        delivery = _own_delivery(hub, c, caller, delivery_id)
        if delivery["acked_at"] is not None:
            raise ApiError(409, "delivery_acked", delivery_id)
        cancelled = delivery["cancelled_at"] is None
        if cancelled:
            hub.repo.cancel_delivery(c, delivery_id)
            _delivery_event(
                hub, c, caller, "delivery_cancelled", delivery_id=delivery_id, reason="client"
            )
    if cancelled:
        publish_unread(hub, [caller.identity_id])  # after commit
    return {"ok": True}


# history and viewing


def history(
    hub: Hub,
    caller: Caller,
    *,
    thread_id: str | None,
    last_n: int | None,
    after: int | None,
    limit: int | None,
) -> dict[str, Any]:
    """Group-scoped, includes the caller's own messages, never touches receipts or leases."""
    repo = hub.repo
    c = hub.db.conn()
    if after is not None:
        if last_n is not None:
            raise ApiError(422, "conflicting_params", "use either last_n or after, not both")
        limit = AFTER_LIMIT_DEFAULT if limit is None else limit
        _check_range("limit", limit, HISTORY_MAX)
        if after < 0:
            raise ApiError(422, "invalid_after", "after must be a non-negative seq")
        _thread_scope(hub, c, caller, thread_id)
        rows, has_more = repo.history_after(c, caller.group_id, thread_id, after, limit)
        return {
            "messages": [repo.message_dict(r) for r in rows],
            "next_cursor": rows[-1]["seq"] if rows else after,
            "has_more": has_more,
        }
    # `limit` belongs to catch-up mode; refresh mode is sized by last_n alone.
    last_n = LAST_N_DEFAULT if last_n is None else last_n
    _check_range("last_n", last_n, HISTORY_MAX)
    _thread_scope(hub, c, caller, thread_id)
    rows, has_more = repo.history_latest(c, caller.group_id, thread_id, last_n)
    return {"messages": [repo.message_dict(r) for r in rows], "has_more": has_more}


def resolve(hub: Hub, caller: Caller, message_id: str) -> dict[str, int]:
    row = hub.repo.get_message(hub.db.conn(), message_id)
    if row is None or row["group_id"] != caller.group_id:
        raise ApiError(404, "message_not_found", message_id)
    return {"seq": row["seq"]}


# blocking reads


def clamp_timeout(hub: Hub, timeout_s: float) -> float:
    """[1, READ_HARD_CAP_S]: low values clamp up; above the cap is an error."""
    if timeout_s > hub.config.read_hard_cap_s:
        raise ApiError(
            422,
            "timeout_too_long",
            f"timeout_s must be at most {hub.config.read_hard_cap_s}",
        )
    return max(1.0, timeout_s)


async def read_blocking(
    hub: Hub,
    caller: Caller,
    *,
    thread_id: str | None,
    limit: int,
    timeout_s: float,
    is_disconnected: Callable[[], Awaitable[bool]] | None = None,
) -> dict[str, Any] | None:
    """Return immediately if the inbox has messages; otherwise wait for the first new one.

    Returns None if the client disconnected while waiting (nothing is leased). Raises 401 if the
    session ends while waiting: the wakeup leads to `read_inbox`, whose in-transaction recheck
    refuses to lease to a dead session.
    """
    _check_range("limit", limit, INBOX_LIMIT_MAX)
    _forbid_read_only(caller.read_only)
    timeout_s = clamp_timeout(hub, timeout_s)
    fallback = hub.config.read_poll_fallback_s
    started = time.monotonic()
    wall_started = hub.clock.now()

    def remaining_s() -> float:
        """Whichever clock says the wait is over. The monotonic clock can stop while the machine
        sleeps, and the client's doesn't; the wall clock can be set back."""
        wall = (hub.clock.now() - wall_started).total_seconds()
        return timeout_s - max(time.monotonic() - started, wall)

    def event(type: str, **payload: Any) -> Callable[[], None]:
        def write() -> None:
            with hub.db.transaction() as c:
                hub.repo.add_event(
                    c,
                    type,
                    group_id=caller.group_id,
                    identity_id=caller.identity_id,
                    session_id=caller.session_id,
                    thread_id=thread_id,
                    payload=payload,
                )

        return write

    await run_in_threadpool(event("read_start", timeout_s=timeout_s, limit=limit))
    waiter = hub.notifier.register(caller.identity_id, caller.session_id)
    try:
        woke = False
        while True:
            # Clear before computing: anything committed from here on re-sets the event.
            waiter.event.clear()
            if hub.shutting_down:
                # Answer before the server cancels us, and lease nothing (as for a client that
                # went away): the agent reads again once the hub is back.
                raise _hub_restarting()
            if woke and hub.after_wake_hook is not None:
                await run_in_threadpool(hub.after_wake_hook)
            if is_disconnected is not None and await is_disconnected():
                return None
            waited_ms = int((time.monotonic() - started) * 1000)
            result = await run_in_threadpool(
                functools.partial(
                    read_inbox, hub, caller, thread_id=thread_id, limit=limit,
                    waited_ms=waited_ms, refuse_during_shutdown=True,
                )
            )  # fmt: skip
            if result["messages"]:
                return result
            remaining = remaining_s()
            if remaining <= 0:
                waited_ms = int((time.monotonic() - started) * 1000)
                await run_in_threadpool(event("read_timeout", waited_ms=waited_ms))
                elsewhere = await run_in_threadpool(
                    lambda: hub.repo.unread_elsewhere(hub.db.conn(), caller.identity_id, thread_id)
                )
                return {
                    "delivery_id": None,
                    "messages": [],
                    "has_more": False,
                    "timed_out": True,
                    "unread_elsewhere": elsewhere,
                }
            try:
                await asyncio.wait_for(waiter.event.wait(), timeout=min(remaining, fallback))
                woke = True
            except TimeoutError:
                woke = False  # fallback poll or deadline; loop re-checks either way
    finally:
        hub.notifier.unregister(waiter)
