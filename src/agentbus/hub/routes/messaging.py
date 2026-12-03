"""Message and thread endpoints."""

from typing import Annotated

from fastapi import APIRouter, Header
from pydantic import BaseModel, Field

from agentbus.hub import messaging
from agentbus.hub.auth import CallerDep, WriterDep
from agentbus.hub.deps import HubDep

router = APIRouter(prefix="/v1")


class SendBody(BaseModel):
    body: str
    to: str | None = None
    thread: str | None = None
    kind: str | None = None
    refs: list[str] = Field(default_factory=list)
    title: str | None = None
    queue: bool = False


class ThreadPatch(BaseModel):
    title: str | None = None
    status: str | None = None


@router.post("/messages")
def send(
    body: SendBody,
    caller: WriterDep,
    hub: HubDep,
    idempotency_key: Annotated[str | None, Header()] = None,
) -> dict:
    req = messaging.SendRequest(**body.model_dump())
    return messaging.send(hub, caller, req, idempotency_key)


@router.get("/threads")
def list_threads(
    caller: CallerDep, hub: HubDep, mine: bool = False, status: str | None = None
) -> list[dict]:
    return hub.repo.list_threads(caller.group_id, caller.identity_id, mine=mine, status=status)


@router.get("/threads/{thread_id}")
def get_thread(thread_id: str, caller: CallerDep, hub: HubDep) -> dict:
    return messaging.get_thread(hub, caller, thread_id)


@router.post("/threads/{thread_id}/participants")
def join_thread(thread_id: str, caller: WriterDep, hub: HubDep) -> dict:
    return messaging.join_thread(hub, caller, thread_id)


@router.delete("/threads/{thread_id}/participants/me")
def leave_thread(thread_id: str, caller: CallerDep, hub: HubDep) -> dict:
    # Read-only sessions may leave: it only affects themselves.
    messaging.leave_thread(hub, caller, thread_id)
    return {"ok": True}


@router.patch("/threads/{thread_id}")
def update_thread(thread_id: str, patch: ThreadPatch, caller: WriterDep, hub: HubDep) -> dict:
    return messaging.update_thread(hub, caller, thread_id, title=patch.title, status=patch.status)
