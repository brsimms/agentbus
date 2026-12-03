"""Live streams (server-sent events): `message` and `thread` events for a group, plus (agent
streams only) `inbox` events for messages addressed to the caller's identity."""

import asyncio
import json
from collections.abc import AsyncIterator

from fastapi import APIRouter
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool

from agentbus.hub import identity
from agentbus.hub.auth import AdminDep, CallerDep
from agentbus.hub.deps import HubDep
from agentbus.hub.errors import ApiError
from agentbus.hub.identity import Caller, recheck
from agentbus.hub.state import Hub

KEEPALIVE_S = 15.0

router = APIRouter()


def _frame(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


_retiring: set[asyncio.Future] = set()


def _retire(futures: set[asyncio.Future]) -> None:
    """Cancel helper tasks and keep them referenced until their cancellation has run."""
    for f in futures:
        if not f.done():
            f.cancel()
            _retiring.add(f)
            f.add_done_callback(_retiring.discard)


def _session_error(hub: Hub, caller: Caller) -> dict | None:
    """None if the caller's session may still see the group; else the error to close with."""
    try:
        recheck(hub, hub.db.conn(), caller, write=False)
    except ApiError as e:
        return {"error": e.error, "detail": e.detail}
    return None


async def _events(
    hub: Hub, group_id: str | None, hello: dict, caller: Caller | None = None
) -> AsyncIterator[str]:
    """`caller` is set for agent streams: the session is re-verified before every event, and a
    session that ends (replaced, revoked, released, retired, expired) closes the stream with an
    `error` frame instead of continuing to receive the group's traffic."""
    sub = hub.broker.subscribe(group_id, caller.identity_id if caller else None)
    waiter = (
        hub.notifier.register(caller.identity_id, caller.session_id, kind="stream")
        if caller
        else None
    )
    waits: set[asyncio.Future] = set()
    try:
        yield _frame("hello", hello)
        while True:
            if caller is not None and (err := await run_in_threadpool(_session_error, hub, caller)):
                yield _frame("error", err)
                return
            if sub.overflowed:
                # The client fell too far behind: tell it to reconnect and re-sync via the API.
                yield _frame("overflow", {})
                return
            get = asyncio.ensure_future(sub.queue.get())
            waits = {get}
            if waiter is not None:
                # Set when the session ends (or a message arrives for this identity): recheck.
                waiter.event.clear()
                waits.add(asyncio.ensure_future(waiter.event.wait()))
            done, pending = await asyncio.wait(
                waits, timeout=KEEPALIVE_S, return_when=asyncio.FIRST_COMPLETED
            )
            _retire(pending)
            waits = set()
            if get in done:
                event, data = get.result()
                # Re-verify between dequeue and emit, so a queued event can't outlive the session.
                if caller is not None and (
                    err := await run_in_threadpool(_session_error, hub, caller)
                ):
                    yield _frame("error", err)
                    return
                yield _frame(event, data)
                if event == "group_deleted" and group_id is not None:
                    return  # nothing more will come for this group
            elif not done:
                yield ": keepalive\n\n"
    finally:
        # The client went away (cancellation) or the stream ended mid-wait: don't abandon the
        # helper tasks. Unreferenced pending tasks get garbage-collected, and asyncio logs
        # "Task was destroyed but it is pending!" (seen when browser tabs closed).
        _retire(waits)
        hub.broker.unsubscribe(sub)
        if waiter is not None:
            hub.notifier.unregister(waiter)


def _response(events: AsyncIterator[str]) -> StreamingResponse:
    return StreamingResponse(
        events,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/v1/stream")
async def stream(caller: CallerDep, hub: HubDep) -> StreamingResponse:
    """The caller's own group."""
    return _response(_events(hub, caller.group_id, {"group": caller.group}, caller))


@router.get("/v1/admin/stream", dependencies=[AdminDep])
async def admin_stream(hub: HubDep, group: str | None = None) -> StreamingResponse:
    """One group, or every group when `group` is omitted."""
    group_id = identity.admin_viewer(hub, group).group_id if group else None
    return _response(_events(hub, group_id, {"group": group}))
