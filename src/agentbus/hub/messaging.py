"""send and thread participation/metadata operations."""

import sqlite3
from dataclasses import dataclass, field
from typing import Any

from agentbus.hub.activity import publish_unread
from agentbus.hub.errors import ApiError
from agentbus.hub.identity import Caller, recheck
from agentbus.hub.repo import THREAD_REV
from agentbus.hub.state import Hub

BROADCAST = "*"
MAX_TITLE_CHARS = 200
MAX_IDEMPOTENCY_KEY_CHARS = 200
MAX_KIND_CHARS = 64  # length only; the content stays free-form
MAX_REFS = 100
THREAD_STATUSES = ("open", "closed")


@dataclass
class SendRequest:
    body: str
    to: str | None = None
    thread: str | None = None
    kind: str | None = None
    refs: list[str] = field(default_factory=list)
    title: str | None = None  # only when the send starts a new thread
    queue: bool = False  # deliver to an inactive (known, unretired) agent on its next session


def _thread_in_group(hub: Hub, c: sqlite3.Connection, caller: Caller, thread_id: str):
    thread = hub.repo.get_thread(c, thread_id)
    if thread is None or thread["group_id"] != caller.group_id:
        raise ApiError(404, "thread_not_found", thread_id)
    return thread


def _validate(hub: Hub, req: SendRequest) -> None:
    if req.to is None and req.thread is None:
        raise ApiError(422, "missing_target", "give `to`, `thread`, or both")
    if req.to == BROADCAST and req.thread is not None:
        raise ApiError(422, "use_join_thread", "to='*' starts a new thread; use join_thread")
    if req.queue and (req.to is None or req.to == BROADCAST):
        raise ApiError(422, "queue_needs_recipient", "queue=true needs `to` naming one agent")
    if req.title is not None:
        if req.thread is not None:
            raise ApiError(422, "title_on_reply", "a title names a new thread; use update_thread")
        _check_title(req.title)
    if req.kind is not None and len(req.kind) > MAX_KIND_CHARS:
        raise ApiError(422, "invalid_kind", f"at most {MAX_KIND_CHARS} characters")
    if len(req.refs) > MAX_REFS:
        raise ApiError(422, "too_many_refs", f"at most {MAX_REFS} blob references")
    if not req.body.strip():
        raise ApiError(422, "empty_body", None)
    if len(req.body) > hub.config.max_body_chars:
        raise ApiError(
            422, "body_too_long", f"{len(req.body)} > {hub.config.max_body_chars} characters"
        )


def _check_title(title: str) -> None:
    if not title.strip():
        raise ApiError(422, "empty_title", None)
    if len(title) > MAX_TITLE_CHARS:
        raise ApiError(422, "title_too_long", f"at most {MAX_TITLE_CHARS} characters")


def _recipient(
    hub: Hub, c: sqlite3.Connection, caller: Caller, name: str, *, queue: bool = False
) -> tuple[str, bool]:
    """Resolve and check `to` (recipient eligibility). Returns the identity id and whether it
    is active. An inactive agent is refused unless `queue`."""
    if name == caller.name:
        raise ApiError(422, "cannot_send_to_self", None)
    identity = hub.repo.get_live_identity(c, caller.group_id, name)
    if identity is None:
        raise ApiError(404, "unknown_recipient", name)
    if identity.origin != "agent":
        return identity.id, True  # humans read through the UI; they're never "inactive"
    active = hub.repo.is_active(c, identity.id)
    if not active and not queue:
        raise ApiError(409, "recipient_inactive", name)
    return identity.id, active


def send(hub: Hub, caller: Caller, req: SendRequest, idempotency_key: str | None) -> dict[str, Any]:
    if idempotency_key is not None and not (0 < len(idempotency_key) <= MAX_IDEMPOTENCY_KEY_CHARS):
        raise ApiError(422, "invalid_idempotency_key", None)
    try:
        return _send(hub, caller, req, idempotency_key)
    except ApiError as e:
        # The send's transaction rolled back; record the failure on its own.
        with hub.db.transaction() as c:
            # Link the event to the thread only if it really is a thread in the caller's group;
            # the attempted id (possibly another group's) stays in the payload.
            thread = hub.repo.get_thread(c, req.thread) if req.thread else None
            linked = req.thread if thread and thread["group_id"] == caller.group_id else None
            hub.repo.add_event(
                c,
                "send_failed",
                group_id=caller.group_id,
                identity_id=caller.identity_id,
                session_id=caller.session_id,
                thread_id=linked,
                payload={"reason": e.error, "to": req.to, "thread": req.thread},
            )
        raise


def _send(
    hub: Hub, caller: Caller, req: SendRequest, idempotency_key: str | None
) -> dict[str, Any]:
    repo = hub.repo
    ttl = hub.config.idempotency_ttl_s
    with hub.db.transaction() as c:
        recheck(hub, c, caller, write=True)
        if idempotency_key is not None:
            stored = repo.get_idempotent(c, caller.idempotency_scope, idempotency_key, ttl)
            if stored is not None:
                return stored  # replay: no side effects, no notification

        _validate(hub, req)
        if missing := repo.missing_blobs(c, caller.group_id, req.refs):
            raise ApiError(422, "invalid_refs", {"missing": missing})

        joined: list[tuple[str, dict]] = []  # (identity_id, thread_join payload)
        to_active = True
        title = req.title.strip() if req.title is not None else None
        if req.thread is None:
            if req.to == BROADCAST:
                others = repo.broadcast_recipients(c, caller.group_id, caller.identity_id)
                if not others:
                    raise ApiError(422, "no_recipients", "no eligible identities in the group")
                to_id = None
            else:
                to_id, to_active = _recipient(hub, c, caller, req.to, queue=req.queue)  # type: ignore[arg-type]
                others = [to_id]
            thread_id = repo.create_thread(c, caller.group_id, caller.identity_id, title=title)
            for iid in [caller.identity_id, *others]:
                repo.add_participant(c, thread_id, iid)
            created = True
        else:
            thread = _thread_in_group(hub, c, caller, req.thread)
            if thread["status"] == "closed":
                raise ApiError(409, "thread_closed", req.thread)
            thread_id = thread["id"]
            if req.to is not None:
                to_id, to_active = _recipient(hub, c, caller, req.to, queue=req.queue)
            else:
                to_id = None
            if repo.add_participant(c, thread_id, caller.identity_id):
                joined.append((caller.identity_id, {"via": "send"}))
            if to_id is not None and repo.add_participant(c, thread_id, to_id):
                joined.append((to_id, {"via": "send", "added_by": caller.name}))
            created = False

        row = repo.insert_message(
            c,
            thread_id=thread_id,
            group_id=caller.group_id,
            from_identity=caller.identity_id,
            to_identity=to_id,
            kind=req.kind,
            body=req.body,
            refs=req.refs,
        )
        repo.touch_thread(c, thread_id, row["created_at"])
        for iid, payload in joined:
            repo.add_event(
                c, "thread_join", group_id=caller.group_id, identity_id=iid,
                thread_id=thread_id, payload=payload,
            )  # fmt: skip
        repo.add_event(
            c,
            "send",
            group_id=caller.group_id,
            identity_id=caller.identity_id,
            session_id=caller.session_id,
            thread_id=thread_id,
            payload={
                "message_id": row["id"],
                "to": req.to,
                "kind": req.kind,
                "thread_created": created,
            }
            | ({"queued": True} if not to_active else {})
            | ({"title": title} if created and title else {}),
        )
        response = {"message_id": row["id"], "thread": thread_id, "seq": row["seq"]}
        if req.to is not None and req.to != BROADCAST:
            response["recipient_active"] = to_active
        if idempotency_key is not None:
            repo.put_idempotent(c, caller.idempotency_scope, idempotency_key, response, ttl)
        message = repo.message_dict(row)
        recipients = [i for i in repo.participant_ids(c, thread_id) if i != caller.identity_id]

    hub.message_sent(message, recipients)
    hub.publish(caller.group_id, "message", message)
    # A wake-up hint on each recipient's own stream; the shim turns these into notifications.
    # Carries no content: the message itself is fetched with `read`.
    inbox = {"message": message["id"], "thread": thread_id, "from": caller.name}
    hub.publish(caller.group_id, "inbox", inbox, identity_ids=recipients)
    publish_thread(hub, caller.group_id, thread_id)
    # Recipients' counts went up; the sender's can change too when sending joins it to a thread
    # that already has messages from others.
    publish_unread(hub, [*recipients, caller.identity_id])
    return response


# threads


def publish_thread(hub: Hub, group_id: str, thread_id: str) -> None:
    """Live-stream a thread's current summary (after commit), with its `rev`, all read in one
    snapshot so the rev describes exactly this state."""
    with hub.db.snapshot() as c:
        row = hub.repo.get_thread(c, thread_id)
        count = c.execute("SELECT count(*) FROM messages WHERE thread_id = ?", (thread_id,))
        rev = c.execute(f"SELECT {THREAD_REV.format(t='?')}", (thread_id, thread_id))
        summary = hub.repo.thread_dict(c, row) | {
            "message_count": count.fetchone()[0],
            "rev": rev.fetchone()[0],
        }
    hub.publish(group_id, "thread", summary)


def get_thread(hub: Hub, caller: Caller, thread_id: str) -> dict[str, Any]:
    c = hub.db.conn()
    return hub.repo.thread_dict(c, _thread_in_group(hub, c, caller, thread_id))


def join_thread(hub: Hub, caller: Caller, thread_id: str) -> dict[str, Any]:
    with hub.db.transaction() as c:
        recheck(hub, c, caller, write=True)
        thread = _thread_in_group(hub, c, caller, thread_id)
        if hub.repo.add_participant(c, thread_id, caller.identity_id):
            hub.repo.add_event(
                c, "thread_join", group_id=caller.group_id, identity_id=caller.identity_id,
                thread_id=thread_id, payload={"via": "join_thread"},
            )  # fmt: skip
        out = hub.repo.thread_dict(c, thread)
    publish_thread(hub, caller.group_id, thread_id)
    publish_unread(hub, [caller.identity_id])  # the thread's messages now count
    return out


def leave_thread(hub: Hub, caller: Caller, thread_id: str) -> None:
    with hub.db.transaction() as c:
        recheck(hub, c, caller, write=False)  # read-only sessions may leave
        _thread_in_group(hub, c, caller, thread_id)
        left = hub.repo.remove_participant(c, thread_id, caller.identity_id)
        if left:
            hub.repo.add_event(
                c, "thread_leave", group_id=caller.group_id, identity_id=caller.identity_id,
                thread_id=thread_id,
            )  # fmt: skip
    if left:
        publish_thread(hub, caller.group_id, thread_id)
        publish_unread(hub, [caller.identity_id])  # its messages no longer count


def update_thread(
    hub: Hub,
    caller: Caller,
    thread_id: str,
    *,
    title: str | None,
    status: str | None,
    admin: bool = False,
) -> dict[str, Any]:
    """Rename and/or close/reopen a thread. Participants only, unless `admin` (the UI), where
    `caller` is a sessionless group viewer."""
    if status is not None and status not in THREAD_STATUSES:
        raise ApiError(422, "invalid_status", f"status must be one of {THREAD_STATUSES}")
    if title is not None:
        _check_title(title)
        title = title.strip()
    with hub.db.transaction() as c:
        if not admin:
            recheck(hub, c, caller, write=True)
        thread = _thread_in_group(hub, c, caller, thread_id)
        if not admin and not hub.repo.is_participant(c, thread_id, caller.identity_id):
            raise ApiError(403, "not_participant", "only participants can update a thread")
        hub.repo.update_thread(c, thread_id, title=title, status=status)
        changed = {
            k: v
            for k, v in (("title", title), ("status", status))
            if v is not None and v != thread[k]
        }
        if changed:
            hub.repo.add_event(
                c,
                "thread_update",
                group_id=caller.group_id,
                identity_id=None if admin else caller.identity_id,
                session_id=caller.session_id,
                thread_id=thread_id,
                payload=changed | ({"by": "admin"} if admin else {}),
            )
        out = hub.repo.thread_dict(c, hub.repo.get_thread(c, thread_id))
    publish_thread(hub, caller.group_id, thread_id)
    return out
