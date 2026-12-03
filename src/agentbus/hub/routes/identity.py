"""Join, presence and session endpoints."""

from fastapi import APIRouter
from pydantic import BaseModel

from agentbus.hub import identity
from agentbus.hub.auth import CallerDep
from agentbus.hub.deps import HubDep

router = APIRouter(prefix="/v1")


class JoinRequest(BaseModel):
    group: str = "default"
    name: str
    proof: str
    read_only: bool = False
    push: str | None = None  # "claude" | "codex": how this client can be woken


@router.post("/join")
def join(body: JoinRequest, hub: HubDep) -> dict:
    return identity.join(hub, body.group, body.name, body.proof, body.read_only, body.push)


@router.post("/heartbeat")
def heartbeat(caller: CallerDep, hub: HubDep) -> dict:
    return {"ok": True, "active_peers": identity.active_peers(hub, caller)}


@router.post("/sessions/end")
def end_session(caller: CallerDep, hub: HubDep) -> dict:
    identity.end_own_session(hub, caller)
    return {"ok": True}


@router.get("/me")
def me(caller: CallerDep, hub: HubDep) -> dict:
    return {
        "group": caller.group,
        "name": caller.name,
        "read_only": caller.read_only,
        "origin": caller.origin,
        "active_peers": identity.active_peers(hub, caller),
    }


@router.get("/agents")
def agents(caller: CallerDep, hub: HubDep) -> list[dict]:
    return identity.list_agents(hub, caller.group_id)
