"""Identity and session lifecycle: join, session end, and admin overrides."""

import hmac
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from agentbus.hub.errors import ApiError
from agentbus.hub.models import is_valid_name
from agentbus.hub.repo import Group, Identity, Session
from agentbus.hub.state import Hub
from agentbus.proof import is_well_formed_proof, new_session_token, sha256_hex


@dataclass(frozen=True)
class Caller:
    """Who a request acts as: an authenticated session, or (session_id None) the admin acting as
    a human identity or viewing a group."""

    session_id: str | None
    identity_id: str
    group_id: str
    group: str
    name: str
    origin: str
    read_only: bool  # effective: identity OR session

    @property
    def idempotency_scope(self) -> str:
        """Idempotency keys are per session; admin-as-human keys are per identity."""
        return self.session_id or f"admin:{self.identity_id}"


def _check_name(value: str, what: str) -> None:
    if not is_valid_name(value):
        raise ApiError(422, "invalid_name", f"invalid {what} name {value!r}")


def _end_sessions(
    hub: Hub, c: sqlite3.Connection, session_ids: list[str], reason: str
) -> list[str]:
    """End sessions, cancel their open deliveries, record events. Returns the ids actually ended.

    Callers MUST pass the result to `hub.sessions_ended()` after the transaction commits.
    """
    ended = []
    for sid in session_ids:
        if not hub.repo.end_session(c, sid, reason):
            continue
        ended.append(sid)
        session = hub.repo.get_session(c, sid)
        identity = hub.repo.get_identity(c, session.identity_id)
        common = {"group_id": identity.group_id, "identity_id": identity.id, "session_id": sid}
        for did in hub.repo.cancel_open_deliveries(c, sid):
            hub.repo.add_event(
                c,
                "delivery_cancelled",
                **common,
                payload={"delivery_id": did, "reason": f"session_{reason}"},
            )
        if reason == "replaced":
            hub.repo.add_event(c, "session_replaced", **common)
        else:
            hub.repo.add_event(c, "session_ended", **common, payload={"reason": reason})
    return ended


# join

PUSH_MODES = ("claude", "codex")  # how a client can be woken


def join(
    hub: Hub, group_name: str, name: str, proof: str, read_only: bool, push: str | None = None
) -> dict[str, Any]:
    _check_name(group_name, "group")
    _check_name(name, "agent")
    if push is not None and push not in PUSH_MODES:
        raise ApiError(422, "invalid_push", f"push must be one of {PUSH_MODES}")
    if not is_well_formed_proof(proof):
        raise ApiError(422, "invalid_proof", "proof must be 64 lowercase hex characters")
    proof_hash = sha256_hex(proof)
    repo = hub.repo

    group_created = False
    with hub.db.transaction() as c:
        group = repo.get_group(group_name, c)
        if group is None:
            group_created = True
            if not hub.config.allow_group_autocreate:
                raise ApiError(404, "group_not_found", group_name)
            group = repo.ensure_group(group_name)

        identity = repo.get_live_identity(c, group.id, name)
        if identity is None:
            if group.locked:
                raise ApiError(403, "group_locked", group_name)
            identity = repo.create_identity(
                c, group.id, name, proof_hash=proof_hash, origin="agent", read_only=read_only
            )
            how = "created"
        elif identity.origin == "human":
            raise ApiError(409, "name_taken", name)
        elif identity.released_at is None:
            if not hmac.compare_digest(identity.proof_hash or "", proof_hash):
                raise ApiError(409, "name_taken", name)
            how = "resumed"
        else:
            if group.locked:
                raise ApiError(403, "group_locked", group_name)
            repo.rebind_identity(c, identity.id, proof_hash)
            how = "rebound"

        replaced = _end_sessions(hub, c, repo.live_session_ids(c, identity.id), "replaced")
        token = new_session_token()
        session = repo.create_session(c, identity.id, sha256_hex(token), read_only, push)
        repo.touch_identity(c, identity.id)
        payload: dict[str, Any] = {"how": how} | ({"push": push} if push else {})
        if replaced:
            payload["replaced_session"] = replaced[0]
        repo.add_event(
            c,
            "join",
            group_id=group.id,
            identity_id=identity.id,
            session_id=session.id,
            payload=payload,
        )
        peers = repo.active_peers(c, group.id, identity.id)

    hub.sessions_ended(replaced)
    if how == "created":
        publish_identity(hub, group.id, name, "created")
    if hub.presence is not None:
        hub.presence.refresh(hub, [identity.id])
    return {
        "session_token": token,
        "group": group.name,
        "name": identity.name,
        "read_only": identity.read_only or read_only,
        # Set by an admin on the identity (not just requested for this session): only an
        # admin can clear it.
        "identity_read_only": identity.read_only,
        "active_peers": peers,
        # True when this join created the group: often a typo ("trail2" for "trial2").
        "group_created": group_created,
    }


# bearer auth


def _session_gone(session: Session) -> ApiError:
    if session.end_reason == "replaced":
        return ApiError(401, "session_replaced", None)
    return ApiError(401, "session_ended", {"reason": session.end_reason})


class SessionExpired(ApiError):
    def __init__(self, session_id: str) -> None:
        super().__init__(401, "session_ended", {"reason": "expired"})
        self.session_id = session_id


def _is_expired(hub: Hub, session: Session) -> bool:
    return session.last_heartbeat < hub.repo.ago(hub.config.session_expiry_s)


def expire_session(hub: Hub, session_id: str) -> None:
    """End an expired session in its own transaction (events, lease cancel, waiter wakeups)."""
    with hub.db.transaction() as c:
        ended = _end_sessions(hub, c, [session_id], "expired")
    hub.sessions_ended(ended)


@contextmanager
def ending_expired(hub: Hub) -> Iterator[None]:
    """Record a `SessionExpired` raised inside, after its transaction rolled back; re-raise."""
    try:
        yield
    except SessionExpired as e:
        expire_session(hub, e.session_id)
        raise


def recheck(hub: Hub, c: sqlite3.Connection, caller: Caller, *, write: bool) -> None:
    """Re-verify the caller inside a mutation's own transaction.

    Authentication commits in an earlier transaction, so between it and the mutation the session
    may have been replaced/revoked/released/retired or the identity made read-only. Every
    mutation calls this first; the delivery path relies on the same check.
    """
    if caller.session_id is None:  # admin acting as a human identity
        if not caller.identity_id:
            # The admin group viewer (`admin_viewer`) has no identity: it can only read.
            raise ValueError(
                "recheck() needs an identity; an admin group viewer can't write or lease"
            )
        if hub.repo.find_identity(c, caller.identity_id) is None:  # its group was deleted
            raise ApiError(404, "identity_not_found", f"{caller.group}/{caller.name} is gone")
        identity = hub.repo.get_identity(c, caller.identity_id)
        if identity.retired_at is not None:
            raise ApiError(404, "identity_not_found", f"{caller.group}/{caller.name} was retired")
        if write and identity.read_only:
            raise ApiError(403, "read_only", f"{caller.name} is read-only")
        return
    session = hub.repo.find_session(c, caller.session_id)
    if session is None:
        # Its group was deleted: the row is gone, so it can only be told it ended.
        raise ApiError(401, "session_ended", {"reason": "group_deleted"})
    if session.ended_at is not None:
        raise _session_gone(session)
    if _is_expired(hub, session):
        # Can't record the expiry here: raising rolls this transaction back. Callers that can
        # outlive a session (blocking reads) use `ending_expired` to record it afterwards.
        raise SessionExpired(session.id)
    if write:
        identity = hub.repo.get_identity(c, caller.identity_id)
        if identity.read_only or session.read_only:
            raise ApiError(403, "read_only", "this session is read-only")


def authenticate(hub: Hub, token: str, *, call: bool = True) -> Caller:
    """Resolve a live session's token and record the heartbeat. `call` is False for
    requests that aren't the agent doing something (heartbeats, the shim's live stream), so
    `last_call` tracks real bus activity."""
    repo = hub.repo
    expired: str | None = None
    with hub.db.transaction() as c:
        session = repo.session_by_token_hash(c, sha256_hex(token))
        if session is None:
            raise ApiError(401, "unauthorized", "unknown session token")
        if session.ended_at is not None:
            raise _session_gone(session)
        if _is_expired(hub, session):
            _end_sessions(hub, c, [session.id], "expired")
            expired = session.id
        else:
            repo.heartbeat(c, session.id, call=call)
            repo.touch_identity(c, session.identity_id)
            identity = repo.get_identity(c, session.identity_id)
            group = repo.get_group_by_id(c, identity.group_id)
    if expired:
        hub.sessions_ended([expired])
        raise ApiError(401, "session_ended", {"reason": "expired"})
    return Caller(
        session_id=session.id,
        identity_id=identity.id,
        group_id=group.id,
        group=group.name,
        name=identity.name,
        origin=identity.origin,
        read_only=identity.read_only or session.read_only,
    )


def end_own_session(hub: Hub, caller: Caller) -> None:
    with hub.db.transaction() as c:
        ended = _end_sessions(hub, c, [caller.session_id], "ended")
    hub.sessions_ended(ended)


def list_agents(hub: Hub, group_id: str) -> list[dict[str, Any]]:
    """Presence plus activity: `listening` is live state from the notifier, so
    it's merged here rather than in SQL."""
    agents = hub.repo.list_agents(group_id)
    for a in agents:
        a["listening"] = bool(a["active"]) and hub.notifier.listening(a.pop("identity_id"))
    return agents


def active_peers(hub: Hub, caller: Caller) -> list[str]:
    return hub.repo.active_peers(hub.db.conn(), caller.group_id, caller.identity_id)


# admin


def _require_group(hub: Hub, c: sqlite3.Connection, group_name: str) -> Group:
    group = hub.repo.get_group(group_name, c)
    if group is None:
        raise ApiError(404, "group_not_found", group_name)
    return group


def _require_identity(hub: Hub, c: sqlite3.Connection, group_name: str, name: str) -> Identity:
    group = _require_group(hub, c, group_name)
    identity = hub.repo.get_live_identity(c, group.id, name)
    if identity is None:
        raise ApiError(404, "identity_not_found", f"{group_name}/{name}")
    return identity


def publish_identity(hub: Hub, group_id: str, name: str, action: str) -> None:
    """After commit: an identity was `created` or `retired`. A name can outlive its identity,
    and live views that aggregate by name (Explore) reload on this."""
    hub.publish(group_id, "identity", {"name": name, "action": action})


def _admin_event(hub: Hub, c: sqlite3.Connection, action: str, **payload: Any) -> None:
    hub.repo.add_event(
        c,
        "admin",
        group_id=payload.pop("group_id", None),
        identity_id=payload.pop("identity_id", None),
        session_id=payload.pop("session_id", None),
        payload={"action": action, **payload},
    )


def create_group(hub: Hub, name: str, locked: bool) -> Group:
    _check_name(name, "group")
    with hub.db.transaction() as c:
        if hub.repo.get_group(name, c) is not None:
            raise ApiError(409, "group_exists", name)
        group = hub.repo.ensure_group(name)
        if locked:
            hub.repo.set_group_locked(c, group.id, True)
        _admin_event(hub, c, "create_group", group_id=group.id, locked=locked)
        return hub.repo.get_group(name, c)  # type: ignore[return-value]


def set_group_locked(hub: Hub, name: str, locked: bool) -> Group:
    with hub.db.transaction() as c:
        group = _require_group(hub, c, name)
        hub.repo.set_group_locked(c, group.id, locked)
        _admin_event(hub, c, "lock" if locked else "unlock", group_id=group.id)
        return hub.repo.get_group(name, c)  # type: ignore[return-value]


def release(hub: Hub, group_name: str, name: str) -> None:
    """Reset the credential; identity, participations and receipts are kept."""
    with hub.db.transaction() as c:
        identity = _require_identity(hub, c, group_name, name)
        if identity.origin != "agent":
            raise ApiError(422, "not_agent_identity", "only agent identities have credentials")
        hub.repo.set_identity_released(c, identity.id)
        ended = _end_sessions(hub, c, hub.repo.live_session_ids(c, identity.id), "released")
        _admin_event(hub, c, "release", group_id=identity.group_id, identity_id=identity.id)
    hub.sessions_ended(ended)


def retire(hub: Hub, group_name: str, name: str) -> None:
    """End the identity and free its name; history keeps the old row."""
    with hub.db.transaction() as c:
        identity = _require_identity(hub, c, group_name, name)
        hub.repo.set_identity_retired(c, identity.id)
        ended = _end_sessions(hub, c, hub.repo.live_session_ids(c, identity.id), "retired")
        hub.repo.remove_participations(c, identity.id)
        _admin_event(hub, c, "retire", group_id=identity.group_id, identity_id=identity.id)
    hub.sessions_ended(ended)
    publish_identity(hub, identity.group_id, name, "retired")


def set_read_only(hub: Hub, group_name: str, name: str, read_only: bool) -> None:
    with hub.db.transaction() as c:
        identity = _require_identity(hub, c, group_name, name)
        hub.repo.set_identity_read_only(c, identity.id, read_only)
        _admin_event(
            hub,
            c,
            "read_only",
            group_id=identity.group_id,
            identity_id=identity.id,
            read_only=read_only,
        )


def revoke_session(hub: Hub, session_id: str) -> None:
    with hub.db.transaction() as c:
        session = hub.repo.find_session(c, session_id)
        if session is None:
            raise ApiError(404, "session_not_found", session_id)
        ended = _end_sessions(hub, c, [session_id], "revoked")
        _admin_event(hub, c, "revoke", identity_id=session.identity_id, session_id=session_id)
    hub.sessions_ended(ended)


def admin_viewer(hub: Hub, group_name: str) -> Caller:
    """A read-only, sessionless viewer of a whole group (admin views)."""
    group = hub.repo.get_group(group_name)
    if group is None:
        raise ApiError(404, "group_not_found", group_name)
    return Caller(None, "", group.id, group.name, "admin", "human", True)


def human_caller(hub: Hub, group_name: str, name: str) -> Caller:
    """Act as a human identity, creating it on first use (admin post-as-human)."""
    identity = ensure_human(hub, group_name, name)
    return Caller(
        None, identity.id, identity.group_id, group_name, identity.name, "human", identity.read_only
    )


def ensure_human(hub: Hub, group_name: str, name: str) -> Identity:
    """The only proof-less identity creation path; used by admin post-as-human."""
    _check_name(name, "human")
    created = False
    with hub.db.transaction() as c:
        group = _require_group(hub, c, group_name)
        identity = hub.repo.get_live_identity(c, group.id, name)
        if identity is None:
            identity = hub.repo.create_identity(c, group.id, name, proof_hash=None, origin="human")
            _admin_event(hub, c, "create_human", group_id=group.id, identity_id=identity.id)
            created = True
        elif identity.origin != "human":
            raise ApiError(409, "name_taken", f"{name} is an agent identity")
    if created:
        publish_identity(hub, group.id, name, "created")
    return identity
