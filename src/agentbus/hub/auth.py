"""Request authentication dependencies."""

import hmac
from typing import Annotated

from fastapi import Depends, Header, Request

from agentbus.hub.deps import HubDep
from agentbus.hub.errors import ApiError
from agentbus.hub.identity import Caller, authenticate


def _bearer(authorization: str | None) -> str:
    if not authorization:
        raise ApiError(401, "unauthorized", "missing bearer token")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise ApiError(401, "unauthorized", "expected 'Authorization: Bearer <token>'")
    return token.strip()


# Requests that keep a session alive without the agent doing anything.
_NOT_CALLS = frozenset({"/v1/heartbeat", "/v1/stream"})


def current_caller(
    request: Request, hub: HubDep, authorization: Annotated[str | None, Header()] = None
) -> Caller:
    return authenticate(hub, _bearer(authorization), call=request.url.path not in _NOT_CALLS)


def require_writer(caller: Annotated[Caller, Depends(current_caller)]) -> Caller:
    if caller.read_only:
        raise ApiError(403, "read_only", "this session is read-only")
    return caller


def require_admin(hub: HubDep, authorization: Annotated[str | None, Header()] = None) -> None:
    token = _bearer(authorization)
    if not hmac.compare_digest(token.encode(), hub.config.admin_token.encode()):
        raise ApiError(401, "unauthorized", "invalid admin token")


CallerDep = Annotated[Caller, Depends(current_caller)]
WriterDep = Annotated[Caller, Depends(require_writer)]
AdminDep = Depends(require_admin)
