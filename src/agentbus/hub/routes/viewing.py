"""Blob, search, events, and export endpoints."""

from typing import Annotated

from fastapi import APIRouter, Header, Request
from fastapi.responses import PlainTextResponse, Response
from starlette.concurrency import run_in_threadpool

from agentbus.hub import blobs, viewing
from agentbus.hub.auth import CallerDep, WriterDep
from agentbus.hub.deps import HubDep
from agentbus.hub.errors import ApiError

router = APIRouter(prefix="/v1")


@router.post("/blobs")
async def put_blob(
    request: Request,
    caller: WriterDep,
    hub: HubDep,
    content_type: Annotated[str | None, Header()] = None,
    x_blob_name: Annotated[str | None, Header()] = None,
) -> dict:
    cap = hub.config.max_blob_bytes
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():  # enforce the cap without buffering an oversize body
        size += len(chunk)
        if size > cap:
            raise ApiError(413, "blob_too_large", f"at most {cap} bytes")
        chunks.append(chunk)
    mime = content_type or "application/octet-stream"
    return await run_in_threadpool(blobs.store, hub, caller, b"".join(chunks), mime, x_blob_name)


@router.get("/blobs/{blob_id}/meta")
def blob_meta(blob_id: str, caller: CallerDep, hub: HubDep) -> dict:
    return blobs.meta(hub, caller, blob_id)


@router.get("/blobs/{blob_id}")
def get_blob(
    blob_id: str,
    caller: CallerDep,
    hub: HubDep,
    offset: int | None = None,
    max_bytes: int | None = None,
    range: Annotated[str | None, Header()] = None,
) -> Response:
    s = blobs.read(hub, caller, blob_id, offset=offset, max_bytes=max_bytes, range_header=range)
    headers = {
        "X-Blob-Size": str(s.size),
        "X-Blob-Sha256": s.sha256,
        "Accept-Ranges": "bytes",
        **blobs.SAFE_BLOB_HEADERS,
    }
    if s.partial:
        end = s.start + len(s.data) - 1
        headers["Content-Range"] = (
            f"bytes {s.start}-{end}/{s.size}" if s.data else f"bytes */{s.size}"
        )
    return Response(
        content=s.data, media_type=s.mime, status_code=206 if s.partial else 200, headers=headers
    )


@router.get("/search")
def search(
    q: str,
    caller: CallerDep,
    hub: HubDep,
    raw: bool = False,
    thread: str | None = None,
    agent: str | None = None,
    after: int | None = None,
    last_n: int | None = None,
    limit: int | None = None,
) -> dict:
    return viewing.search(
        hub, caller, q=q, raw=raw, thread_id=thread, agent=agent, after=after, last_n=last_n,
        limit=limit,
    )  # fmt: skip


@router.get("/events")
def events(
    caller: CallerDep,
    hub: HubDep,
    thread: str | None = None,
    agent: str | None = None,
    type: str | None = None,
    after: int | None = None,
    last_n: int | None = None,
    limit: int | None = None,
) -> dict:
    return viewing.events(
        hub, caller, thread_id=thread, agent=agent, type=type, after=after, last_n=last_n,
        limit=limit,
    )  # fmt: skip


@router.get("/export/thread/{thread_id}", response_model=None)
def export_thread(
    thread_id: str,
    caller: CallerDep,
    hub: HubDep,
    format: str = "md",
    inline_blobs: bool = False,
    events: bool = False,
) -> dict | PlainTextResponse:
    if format not in ("md", "json"):
        raise ApiError(422, "invalid_format", "format must be md or json")
    data = viewing.export_thread(
        hub, caller, thread_id, inline_blobs=inline_blobs, with_events=events
    )
    if format == "json":
        return data
    return PlainTextResponse(viewing.render_markdown(data), media_type="text/markdown")
