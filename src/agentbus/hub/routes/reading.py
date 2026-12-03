"""Inbox, delivery, and history endpoints."""

from fastapi import APIRouter, Request
from starlette.concurrency import run_in_threadpool

from agentbus.hub import reading
from agentbus.hub.auth import CallerDep
from agentbus.hub.deps import HubDep
from agentbus.hub.errors import ApiError

router = APIRouter(prefix="/v1")


@router.get("/inbox")
async def inbox(
    request: Request,
    caller: CallerDep,
    hub: HubDep,
    thread: str | None = None,
    limit: int = reading.INBOX_LIMIT_DEFAULT,
    wait: bool = False,
    timeout_s: float = 300,
) -> dict:
    if not wait:
        return await run_in_threadpool(
            reading.read_inbox, hub, caller, thread_id=thread, limit=limit
        )
    result = await reading.read_blocking(
        hub,
        caller,
        thread_id=thread,
        limit=limit,
        timeout_s=timeout_s,
        is_disconnected=request.is_disconnected,
    )
    if result is None:  # client went away; nothing was leased
        raise ApiError(499, "client_disconnected", None)
    return result


@router.post("/deliveries/{delivery_id}/ack")
def ack(delivery_id: str, caller: CallerDep, hub: HubDep) -> dict:
    return reading.ack(hub, caller, delivery_id)


@router.post("/deliveries/{delivery_id}/cancel")
def cancel(delivery_id: str, caller: CallerDep, hub: HubDep) -> dict:
    return reading.cancel(hub, caller, delivery_id)


@router.get("/history")
def history(
    caller: CallerDep,
    hub: HubDep,
    thread: str | None = None,
    last_n: int | None = None,
    after: int | None = None,
    limit: int | None = None,
) -> dict:
    return reading.history(hub, caller, thread_id=thread, last_n=last_n, after=after, limit=limit)


@router.get("/history/resolve")
def resolve(id: str, caller: CallerDep, hub: HubDep) -> dict:
    return reading.resolve(hub, caller, id)
