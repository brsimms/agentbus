"""Blob storage: files at BUS_BLOB_DIR/<group_id>/<blob_id>, metadata in `blobs`."""

import contextlib
import hashlib
import os
import re
import sqlite3
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agentbus.hub.errors import ApiError
from agentbus.hub.identity import Caller, recheck
from agentbus.hub.state import Hub
from agentbus.ids import new_id

# Blob bodies are agent-supplied. Never let a browser render them as active content on the hub's
# origin (where the review UI keeps its admin token): sandbox them and forbid MIME sniffing.
SAFE_BLOB_HEADERS = {
    "Content-Security-Policy": "sandbox; default-src 'none'",
    "X-Content-Type-Options": "nosniff",
    "Content-Disposition": "attachment",
}

MAX_MIME_CHARS = 200
MAX_NAME_CHARS = 200
_RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)")


def blob_path(hub: Hub, group_id: str, blob_id: str) -> Path:
    return hub.config.blob_dir / group_id / blob_id


def store(hub: Hub, caller: Caller, data: bytes, mime: str, name: str | None) -> dict[str, Any]:
    if len(mime) > MAX_MIME_CHARS:
        raise ApiError(422, "invalid_mime", f"at most {MAX_MIME_CHARS} characters")
    if name is not None and len(name) > MAX_NAME_CHARS:
        raise ApiError(422, "invalid_name", f"blob name at most {MAX_NAME_CHARS} characters")
    blob_id = new_id("b")
    digest = hashlib.sha256(data).hexdigest()
    final = blob_path(hub, caller.group_id, blob_id)
    final.parent.mkdir(parents=True, exist_ok=True)
    # Write to a temp file and rename, so a crash never leaves a partial blob under its id.
    fd, tmp = tempfile.mkstemp(dir=final.parent, prefix=".upload-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, final)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise
    try:
        with hub.db.transaction() as c:
            recheck(hub, c, caller, write=True)
            if not final.exists():
                # Removed as a stray file while this upload was paused past the orphan grace
                # period; checked under the write lock the orphan delete also holds.
                raise ApiError(
                    503, "blob_store_conflict", "the upload's file was removed; upload again"
                )
            c.execute(
                "INSERT INTO blobs (id, group_id, sha256, mime, size, created_by, created_at, "
                "name) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    blob_id, caller.group_id, digest, mime, len(data), caller.identity_id,
                    hub.repo.now(), name,
                ),
            )  # fmt: skip
    except BaseException:
        final.unlink(missing_ok=True)  # no row, no file
        raise
    return {"blob_id": blob_id, "sha256": digest, "size": len(data)}


def _row(hub: Hub, c: sqlite3.Connection, caller: Caller, blob_id: str) -> sqlite3.Row:
    row = c.execute("SELECT * FROM blobs WHERE id = ?", (blob_id,)).fetchone()
    if row is None or row["group_id"] != caller.group_id:
        raise ApiError(404, "blob_not_found", blob_id)
    return row


def meta_dict(row: sqlite3.Row, created_by: str) -> dict[str, Any]:
    return {
        "blob_id": row["id"],
        "name": row["name"],
        "mime": row["mime"],
        "size": row["size"],
        "sha256": row["sha256"],
        "created_by": created_by,
        "created_at": row["created_at"],
    }


def meta(hub: Hub, caller: Caller, blob_id: str) -> dict[str, Any]:
    c = hub.db.conn()
    row = _row(hub, c, caller, blob_id)
    return meta_dict(row, hub.repo.get_identity(c, row["created_by"]).name)


@dataclass
class Slice:
    data: bytes
    mime: str
    size: int
    start: int
    partial: bool
    sha256: str


def _parse_range(header: str, size: int) -> tuple[int, int]:
    """Single-range `bytes=a-b`, `bytes=a-`, or `bytes=-n` -> (start, end exclusive)."""
    m = _RANGE_RE.fullmatch(header.strip())
    if not m or (not m.group(1) and not m.group(2)):
        raise ApiError(416, "range_not_satisfiable", header)
    first, last = m.group(1), m.group(2)
    if not first:  # suffix: the last n bytes
        n = int(last)
        return max(0, size - n), size
    start = int(first)
    end = min(size, int(last) + 1) if last else size
    if start > size or (last and int(last) < start):
        raise ApiError(416, "range_not_satisfiable", header)
    return start, end


def read(
    hub: Hub,
    caller: Caller,
    blob_id: str,
    *,
    offset: int | None,
    max_bytes: int | None,
    range_header: str | None,
) -> Slice:
    row = _row(hub, hub.db.conn(), caller, blob_id)
    size = row["size"]
    if offset is not None or max_bytes is not None:  # query params win over a Range header
        start = offset or 0
        if start < 0 or start > size:
            raise ApiError(416, "range_not_satisfiable", f"offset {start} of {size}")
        if max_bytes is not None and max_bytes < 1:
            raise ApiError(422, "invalid_max_bytes", "max_bytes must be at least 1")
        end = size if max_bytes is None else min(size, start + max_bytes)
    elif range_header:
        start, end = _parse_range(range_header, size)
    else:
        start, end = 0, size
    path = blob_path(hub, row["group_id"], row["id"])
    try:
        with path.open("rb") as f:
            f.seek(start)
            data = f.read(end - start)
    except FileNotFoundError:
        raise ApiError(410, "blob_missing", "the blob's file is gone from BUS_BLOB_DIR") from None
    return Slice(
        data=data,
        mime=row["mime"],
        size=size,
        start=start,
        partial=(start, end) != (0, size),
        sha256=row["sha256"],
    )
