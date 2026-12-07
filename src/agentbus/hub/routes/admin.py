"""Admin endpoints: groups, identities, sessions, post-as-human, and unrestricted
views of any group (threads, history, search, export, events, an identity's pending inbox)."""

from dataclasses import asdict
from typing import Annotated, Literal

from fastapi import APIRouter, Header, Query
from fastapi.responses import PlainTextResponse, Response
from pydantic import BaseModel, Field

from agentbus.hub import activity, archive, blobs, identity, messaging, reading, viewing
from agentbus.hub.auth import AdminDep
from agentbus.hub.deps import HubDep
from agentbus.hub.errors import ApiError
from agentbus.hub.repo import THREAD_REV, Group

router = APIRouter(prefix="/v1/admin", dependencies=[AdminDep])


def _group(g: Group) -> dict:
    return {k: v for k, v in asdict(g).items() if k != "id"}


class CreateGroup(BaseModel):
    name: str
    locked: bool = False


class ReadOnly(BaseModel):
    read_only: bool


@router.get("/groups")
def list_groups(hub: HubDep) -> list[dict]:
    """Groups with what the Manage page shows: agents, threads, messages, blobs."""
    summaries = hub.repo.group_summaries()
    return [_group(g) | summaries.get(g.name, {}) for g in hub.repo.list_groups()]


@router.delete("/groups/{name}")
def delete_group(
    name: str, hub: HubDep, force: bool = False, dump: bool = True, dry_run: bool = False
) -> dict:
    """Archive (or, with dump=false, delete) everything in the group, then the group.
    409 `group_in_use` while it has active agents or open threads, unless `force`."""
    return archive.delete_group(hub, name, force=force, dump=dump, dry_run=dry_run)


@router.post("/groups")
def create_group(body: CreateGroup, hub: HubDep) -> dict:
    return _group(identity.create_group(hub, body.name, body.locked))


@router.post("/groups/{name}/lock")
def lock_group(name: str, hub: HubDep) -> dict:
    return _group(identity.set_group_locked(hub, name, True))


@router.post("/groups/{name}/unlock")
def unlock_group(name: str, hub: HubDep) -> dict:
    return _group(identity.set_group_locked(hub, name, False))


@router.get("/groups/{name}/agents")
def group_agents(name: str, hub: HubDep) -> list[dict]:
    group = hub.repo.get_group(name)
    if group is None:
        raise ApiError(404, "group_not_found", name)
    return identity.list_agents(hub, group.id)


@router.post("/identities/{group}/{name}/release")
def release(group: str, name: str, hub: HubDep) -> dict:
    identity.release(hub, group, name)
    return {"ok": True}


@router.post("/identities/{group}/{name}/retire")
def retire(group: str, name: str, hub: HubDep) -> dict:
    identity.retire(hub, group, name)
    return {"ok": True}


@router.post("/identities/{group}/{name}/read-only")
def read_only(group: str, name: str, body: ReadOnly, hub: HubDep) -> dict:
    identity.set_read_only(hub, group, name, body.read_only)
    return {"ok": True}


@router.post("/sessions/{session_id}/revoke")
def revoke(session_id: str, hub: HubDep) -> dict:
    identity.revoke_session(hub, session_id)
    return {"ok": True}


# post as a human


class AsIdentity(BaseModel):
    group: str
    name: str


class AdminMessage(BaseModel):
    as_: AsIdentity = Field(alias="as")
    body: str
    to: str | None = None
    thread: str | None = None
    kind: str | None = None
    refs: list[str] = Field(default_factory=list)
    title: str | None = None
    queue: bool = False


class ArchiveRequest(BaseModel):
    older_than_days: float | None = None
    group: str | None = None
    threads: list[str] | None = None
    include_open: bool = False
    dump: bool = True
    dry_run: bool = False


@router.post("/archive")
def archive_old_rows(body: ArchiveRequest, hub: HubDep) -> dict:
    """Move old events, ended sessions and idle closed threads to JSONL files, for the
    whole hub, one group, or named threads; `dump: false` deletes without the files."""
    return archive.archive(
        hub, body.older_than_days, body.dry_run, group=body.group, threads=body.threads,
        include_open=body.include_open, dump=body.dump,
    )  # fmt: skip


@router.get("/stats")
def stats(hub: HubDep, group: str | None = None) -> dict:
    return archive.stats(hub, group)


@router.get("/blobs/orphans")
def orphan_blobs(hub: HubDep) -> dict:
    """Blobs nothing in their group refers to any more, past the grace period."""
    return archive.orphan_blobs(hub)


@router.delete("/blobs/orphans")
def delete_orphan_blobs(hub: HubDep, dry_run: bool = False) -> dict:
    return archive.delete_orphan_blobs(hub, dry_run=dry_run)


@router.get("/activity")
def group_activity(
    hub: HubDep, group: str, since: str | None = None, until: str | None = None
) -> dict:
    """Who sent to whom, how much, of which kinds, in a window. Read-only."""
    return activity.activity(hub, group, since, until)


@router.get("/activity/series")
def group_activity_series(
    hub: HubDep,
    group: str,
    since: str | None = None,
    until: str | None = None,
    bucket: int | None = None,
) -> dict:
    """Messages per time bucket, by thread and by sender. Read-only."""
    return activity.series(hub, group, since, until, bucket)


@router.get("/archives")
def archives(hub: HubDep) -> list[dict]:
    """The archive directories and their manifests. Read-only."""
    return archive.list_archives(hub)


class ThreadPatch(BaseModel):
    title: str | None = None
    status: str | None = None


@router.post("/messages")
def post_as_human(
    msg: AdminMessage,
    hub: HubDep,
    idempotency_key: Annotated[str | None, Header()] = None,
) -> dict:
    caller = identity.human_caller(hub, msg.as_.group, msg.as_.name)
    req = messaging.SendRequest(
        body=msg.body,
        to=msg.to,
        thread=msg.thread,
        kind=msg.kind,
        refs=msg.refs,
        title=msg.title,
        queue=msg.queue,
    )
    return messaging.send(hub, caller, req, idempotency_key)


@router.patch("/threads/{thread_id}")
def update_thread(thread_id: str, patch: ThreadPatch, hub: HubDep) -> dict:
    """Rename or close/reopen any thread (the UI's title edit)."""
    return messaging.update_thread(
        hub, _viewer(hub, None, thread_id), thread_id, title=patch.title, status=patch.status,
        admin=True,
    )  # fmt: skip


# unrestricted views


def _viewer(hub, group: str | None, thread: str | None) -> identity.Caller:
    """A group-wide viewer, for `group`, or for the group that `thread` belongs to."""
    if group is None and thread is not None:
        row = hub.repo.get_thread(hub.db.conn(), thread)
        if row is None:
            raise ApiError(404, "thread_not_found", thread)
        group = hub.repo.get_group_by_id(hub.db.conn(), row["group_id"]).name
    if group is None:
        raise ApiError(422, "missing_group", "give group (or a thread)")
    return identity.admin_viewer(hub, group)


@router.get("/agents")
def all_agents(hub: HubDep, group: str | None = None) -> list[dict]:
    groups = [identity.admin_viewer(hub, group)] if group else None
    out = []
    for g in groups or [identity.admin_viewer(hub, x.name) for x in hub.repo.list_groups()]:
        out += [a | {"group": g.group} for a in identity.list_agents(hub, g.group_id)]
    return out


@router.get("/threads")
def threads(
    hub: HubDep,
    group: str,
    status: str | None = None,
    idle_days: Annotated[float | None, Query(gt=0)] = None,
    limit: Annotated[int | None, Query(ge=1, le=1000)] = None,
    before: str | None = None,
    agent: Annotated[list[str] | None, Query()] = None,
    match: str = "any",
    since: str | None = None,
    until: str | None = None,
    kind: Annotated[list[str] | None, Query()] = None,
) -> list[dict]:
    """Newest activity first. `idle_days`: no activity for that long; `before` (a thread id)
    and `limit` page through the list (a short page is the last). `agent` (repeatable) with
    `match=any|all`: threads with any, or all, of the named participants; `since`/`until`:
    threads with a message in the range, each row counting them as `in_range`; `kind`
    (repeatable, "" for untagged): threads with a message of one of them, in the range if any."""
    if match not in ("any", "all"):
        raise ApiError(422, "invalid_match", "match must be any or all")
    since, until = activity.time_range(since, until, hub.repo.now())
    viewer = identity.admin_viewer(hub, group)
    c = hub.db.conn()
    after_row = None
    if before is not None:
        row = hub.repo.get_thread(c, before)
        if row is None or row["group_id"] != viewer.group_id:
            raise ApiError(404, "thread_not_found", before)
        after_row = (row["last_activity"], row["id"])
    idle_before = hub.repo.ago(idle_days * 86400) if idle_days is not None else None
    with hub.db.snapshot():  # each row's rev describes exactly its state
        rows = hub.repo.list_threads(
            viewer.group_id, "", mine=False, status=status, idle_before=idle_before,
            limit=limit, before=after_row, agents=agent, match_all=match == "all", since=since,
            until=until, kinds=kind, with_rev=True,
        )  # fmt: skip
    return [t | {"in_range": t.get("in_range")} for t in rows]  # one row shape: null, no range


@router.get("/history")
def history(
    hub: HubDep,
    group: str | None = None,
    thread: str | None = None,
    last_n: int | None = None,
    after: int | None = None,
    limit: int | None = None,
) -> dict:
    return reading.history(
        hub, _viewer(hub, group, thread), thread_id=thread, last_n=last_n, after=after,
        limit=limit,
    )  # fmt: skip


@router.get("/search")
def search(
    hub: HubDep,
    group: str,
    q: str,
    raw: bool = False,
    thread: str | None = None,
    agent: str | None = None,
    after: int | None = None,
    last_n: int | None = None,
    limit: int | None = None,
) -> dict:
    return viewing.search(
        hub, identity.admin_viewer(hub, group), q=q, raw=raw, thread_id=thread, agent=agent,
        after=after, last_n=last_n, limit=limit,
    )  # fmt: skip


@router.get("/export/thread/{thread_id}", response_model=None)
def export_thread(
    thread_id: str,
    hub: HubDep,
    format: str = "md",
    inline_blobs: bool = False,
    events: bool = False,
) -> dict | PlainTextResponse:
    if format not in ("md", "json"):
        raise ApiError(422, "invalid_format", "format must be md or json")
    with hub.db.snapshot() as c:  # `rev` describes exactly this state
        data = viewing.export_thread(
            hub, _viewer(hub, None, thread_id), thread_id, inline_blobs=inline_blobs,
            with_events=events,
        )  # fmt: skip
        data["rev"] = c.execute(f"SELECT {THREAD_REV.format(t='?')}", (thread_id,) * 2).fetchone()[
            0
        ]
    if format == "json":
        return data
    return PlainTextResponse(viewing.render_markdown(data), media_type="text/markdown")


@router.get("/threads/{thread_id}/view")
def thread_view(
    thread_id: str,
    hub: HubDep,
    before: Annotated[int | None, Query(ge=1, le=2**63 - 1)] = None,
    after: Annotated[int | None, Query(ge=0, le=2**63 - 1)] = None,
    around: str | None = None,
    since: str | None = None,
    until: str | None = None,
    focus: Literal["range"] | None = None,
) -> dict:
    """A bounded dashboard snapshot, with cursors in message commit order."""
    since_ts, until_ts = activity.time_range(since, until, hub.repo.now())
    with hub.db.snapshot() as c:
        data = viewing.thread_view(
            hub, _viewer(hub, None, thread_id), thread_id, before=before, after=after,
            around=around, since=since_ts, until=until_ts if until is not None else None,
            focus_range=focus == "range",
        )  # fmt: skip
        data["rev"] = c.execute(f"SELECT {THREAD_REV.format(t='?')}", (thread_id,) * 2).fetchone()[
            0
        ]
    return data


@router.get("/events")
def events(
    hub: HubDep,
    group: str | None = None,
    thread: str | None = None,
    agent: str | None = None,
    type: str | None = None,
    after: int | None = None,
    last_n: int | None = None,
    limit: int | None = None,
) -> dict:
    """Events in one group, or across all groups when no group (or thread) is given. A thread
    that was archived or deleted keeps its events (the audit log), so they're still found."""
    gone = thread is not None and hub.repo.get_thread(hub.db.conn(), thread) is None
    if gone:
        group_id = identity.admin_viewer(hub, group).group_id if group else None
    else:
        group_id = _viewer(hub, group, thread).group_id if (group or thread) else None
    return viewing.events_for(
        hub, group_id, thread_id=thread, agent=agent, type=type, after=after, last_n=last_n,
        limit=limit,
    )  # fmt: skip


@router.get("/inbox-of/{group}/{name}")
def inbox_of(group: str, name: str, hub: HubDep) -> dict:
    """What `name` has not acked yet, with `leased` marking messages currently leased to it.
    Read-only: leases and acks nothing."""
    c = hub.db.conn()
    viewer = identity.admin_viewer(hub, group)
    who = hub.repo.get_live_identity(c, viewer.group_id, name)
    if who is None:
        raise ApiError(404, "identity_not_found", f"{group}/{name}")
    rows = hub.repo.pending_for(c, who.id)
    return {
        "messages": [hub.repo.message_dict(r) | {"leased": bool(r["leased"])} for r in rows],
        "count": len(rows),
    }


@router.get("/threads/{thread_id}/participants")
def thread_participants(thread_id: str, hub: HubDep) -> dict:
    """The thread's people with stats relative to it, and the thread's `rev`, from one
    snapshot so the page can order it against `thread` frames."""
    with hub.db.snapshot() as c:
        data = viewing.thread_participants(hub, _viewer(hub, None, thread_id), thread_id)
        rev = c.execute(f"SELECT {THREAD_REV.format(t='?')}", (thread_id,) * 2).fetchone()[0]
        seq = c.execute(
            "SELECT coalesce(max(seq), 0) FROM messages WHERE thread_id = ?", (thread_id,)
        ).fetchone()[0]
    # `seq`: the newest message the counts include, so live message frames past it are added
    # on top and those up to it aren't counted twice.
    return {"thread": thread_id, "rev": rev, "seq": seq, "participants": data["participants"]}


@router.get("/threads/{thread_id}/deliveries")
def thread_deliveries(thread_id: str, hub: HubDep) -> list[dict]:
    _viewer(hub, None, thread_id)  # 404 for an unknown thread
    return hub.repo.thread_deliveries(hub.db.conn(), thread_id)


def _blob_viewer(hub, blob_id: str) -> identity.Caller:
    row = hub.db.conn().execute("SELECT group_id FROM blobs WHERE id = ?", (blob_id,)).fetchone()
    if row is None:
        raise ApiError(404, "blob_not_found", blob_id)
    return identity.admin_viewer(hub, hub.repo.get_group_by_id(hub.db.conn(), row[0]).name)


@router.get("/blobs/{blob_id}/meta")
def blob_meta(blob_id: str, hub: HubDep) -> dict:
    return blobs.meta(hub, _blob_viewer(hub, blob_id), blob_id)


@router.get("/blobs/{blob_id}")
def blob_content(
    blob_id: str, hub: HubDep, offset: int | None = None, max_bytes: int | None = None
) -> Response:
    s = blobs.read(
        hub, _blob_viewer(hub, blob_id), blob_id, offset=offset, max_bytes=max_bytes,
        range_header=None,
    )  # fmt: skip
    return Response(
        content=s.data,
        media_type=s.mime,
        status_code=206 if s.partial else 200,
        headers={"X-Blob-Size": str(s.size), **blobs.SAFE_BLOB_HEADERS},
    )
