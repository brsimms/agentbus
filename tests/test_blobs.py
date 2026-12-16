"""Blobs (round-trip, size cap, cross-group refs, range/offset reads)."""

import hashlib
import sqlite3
from pathlib import Path

import httpx
import pytest

from agentbus.hub.db import SCHEMA_VERSION, Database
from agentbus.hub.errors import ApiError
from agentbus.hub.identity import authenticate
from agentbus.hub.state import Hub
from tests.helpers import ADMIN, SECRET_B, assert_error, bearer, join, put_blob, send, send_raw

SECRET_C = "secret-c-0123456789abcdefghijklmnopqrstuvwxyz"
DATA = "line one\nline two ✓\n".encode()


@pytest.fixture
async def dev(client: httpx.AsyncClient) -> str:
    return await join(client, "developer")


async def test_round_trip(client, hub: Hub, dev):
    r = await put_blob(client, dev, DATA, "text/x-diff", name="fix.diff")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body == {
        "blob_id": body["blob_id"],
        "sha256": hashlib.sha256(DATA).hexdigest(),
        "size": len(DATA),
    }
    assert body["blob_id"].startswith("b_")
    got = await client.get(f"/v1/blobs/{body['blob_id']}", headers=bearer(dev))
    assert got.status_code == 200 and got.content == DATA
    assert got.headers["content-type"].startswith("text/x-diff")
    assert got.headers["x-blob-size"] == str(len(DATA))
    assert got.headers["content-disposition"] == "attachment"
    assert got.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in got.headers["content-security-policy"]
    admin_got = await client.get(f"/v1/admin/blobs/{body['blob_id']}", headers=ADMIN)
    assert admin_got.status_code == 200 and admin_got.content == DATA
    assert admin_got.headers["content-disposition"] == "attachment"
    meta = (await client.get(f"/v1/blobs/{body['blob_id']}/meta", headers=bearer(dev))).json()
    assert meta == {
        "blob_id": body["blob_id"],
        "name": "fix.diff",
        "mime": "text/x-diff",
        "size": len(DATA),
        "sha256": body["sha256"],
        "created_by": "developer",
        "created_at": "2026-01-01T00:00:00.000Z",
    }
    gid = hub.repo.get_group("default").id
    assert (hub.config.blob_dir / gid / body["blob_id"]).read_bytes() == DATA


async def test_binary_and_default_mime(client, dev):
    data = bytes(range(256))
    r = await client.post("/v1/blobs", content=data, headers=bearer(dev))
    bid = r.json()["blob_id"]
    got = await client.get(f"/v1/blobs/{bid}", headers=bearer(dev))
    assert got.content == data
    assert got.headers["content-type"] == "application/octet-stream"


async def test_empty_blob_allowed(client, dev):
    r = await put_blob(client, dev, b"")
    assert r.json()["size"] == 0


async def test_size_cap(client_with):
    async with client_with(max_blob_bytes=10) as c:
        dev = await join(c, "developer")
        assert (await put_blob(c, dev, b"x" * 10)).status_code == 200
        assert_error(await put_blob(c, dev, b"x" * 11), 413, "blob_too_large")


async def test_read_only_cannot_upload(client):
    ro = await join(client, "auditor", read_only=True)
    assert_error(await put_blob(client, ro, b"x"), 403, "read_only")


async def test_stale_caller_leaves_no_file(client, hub: Hub, dev):
    from agentbus.hub import blobs

    caller = authenticate(hub, dev)
    await client.post("/v1/admin/identities/default/developer/retire", headers=ADMIN)
    with pytest.raises(ApiError):
        blobs.store(hub, caller, b"late", "text/plain", None)
    assert hub.db.conn().execute("SELECT count(*) FROM blobs").fetchone()[0] == 0
    files = [p for p in hub.config.blob_dir.rglob("*") if p.is_file()]
    assert files == []


async def test_blob_name_and_mime_limits(client, dev):
    assert_error(await put_blob(client, dev, b"x", name="n" * 201), 422, "invalid_name")
    assert_error(await put_blob(client, dev, b"x", mime="t/" + "m" * 199), 422, "invalid_mime")


# group scoping


async def test_other_group_cannot_read(client, dev):
    bid = (await put_blob(client, dev, DATA)).json()["blob_id"]
    other = await join(client, "o", group="other", secret=SECRET_C)
    for path in (f"/v1/blobs/{bid}", f"/v1/blobs/{bid}/meta"):
        assert_error(await client.get(path, headers=bearer(other)), 404, "blob_not_found")


async def test_cross_group_ref_rejected(client, dev):
    await join(client, "reviewer1", secret=SECRET_B)
    other = await join(client, "o", group="other", secret=SECRET_C)
    foreign = (await put_blob(client, other, DATA)).json()["blob_id"]
    mine = (await put_blob(client, dev, DATA)).json()["blob_id"]
    await send(client, dev, "see diff", to="reviewer1", refs=[mine])
    r = await send_raw(client, dev, "see diff", to="reviewer1", refs=[foreign])
    assert assert_error(r, 422, "invalid_refs")["detail"] == {"missing": [foreign]}


async def test_non_participant_in_group_can_read(client, dev):
    bid = (await put_blob(client, dev, DATA)).json()["blob_id"]
    lead = await join(client, "lead", secret=SECRET_C)
    assert (await client.get(f"/v1/blobs/{bid}", headers=bearer(lead))).content == DATA


# partial reads


@pytest.fixture
async def blob(client, dev) -> str:
    return (await put_blob(client, dev, b"0123456789")).json()["blob_id"]


@pytest.mark.parametrize(
    ("params", "expected", "content_range"),
    [
        ({"offset": 3}, b"3456789", "bytes 3-9/10"),
        ({"offset": 3, "max_bytes": 4}, b"3456", "bytes 3-6/10"),
        ({"max_bytes": 2}, b"01", "bytes 0-1/10"),
        ({"offset": 8, "max_bytes": 100}, b"89", "bytes 8-9/10"),
        ({"offset": 10}, b"", "bytes */10"),
    ],
)
async def test_offset_reads(client, dev, blob, params, expected, content_range):
    r = await client.get(f"/v1/blobs/{blob}", params=params, headers=bearer(dev))
    assert r.status_code == 206
    assert r.content == expected
    assert r.headers["content-range"] == content_range


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("bytes=2-4", b"234"),
        ("bytes=7-", b"789"),
        ("bytes=-3", b"789"),
        ("bytes=5-500", b"56789"),
    ],
)
async def test_range_header(client, dev, blob, header, expected):
    r = await client.get(f"/v1/blobs/{blob}", headers=bearer(dev) | {"Range": header})
    assert r.status_code == 206 and r.content == expected


async def test_full_range_is_200(client, dev, blob):
    r = await client.get(f"/v1/blobs/{blob}", headers=bearer(dev) | {"Range": "bytes=0-"})
    assert r.status_code == 200 and r.content == b"0123456789"


@pytest.mark.parametrize(
    ("params", "headers", "status", "error"),
    [
        ({"offset": 11}, {}, 416, "range_not_satisfiable"),
        ({"offset": -1}, {}, 416, "range_not_satisfiable"),
        ({"max_bytes": 0}, {}, 422, "invalid_max_bytes"),
        ({}, {"Range": "bytes=11-"}, 416, "range_not_satisfiable"),
        ({}, {"Range": "bytes=5-2"}, 416, "range_not_satisfiable"),
        ({}, {"Range": "items=0-1"}, 416, "range_not_satisfiable"),
    ],
)
async def test_bad_ranges(client, dev, blob, params, headers, status, error):
    r = await client.get(f"/v1/blobs/{blob}", params=params, headers=bearer(dev) | headers)
    assert_error(r, status, error)


async def test_missing_file_is_410(client, hub: Hub, dev, blob):
    gid = hub.repo.get_group("default").id
    (hub.config.blob_dir / gid / blob).unlink()
    assert_error(await client.get(f"/v1/blobs/{blob}", headers=bearer(dev)), 410, "blob_missing")


# schema migration v1 -> v2 (blobs.name)


def test_migrates_v1_database(tmp_path: Path):
    from importlib import resources

    path = tmp_path / "old.sqlite"
    c = sqlite3.connect(path)
    c.executescript(resources.files("agentbus.hub").joinpath("schema.sql").read_text())
    c.execute("PRAGMA user_version=1")
    c.execute("INSERT INTO groups VALUES ('g_1', 'default', 0, 't')")
    c.execute(
        "INSERT INTO identities (id, group_id, name, created_at) VALUES ('i_1', 'g_1', 'a', 't')"
    )
    c.execute("INSERT INTO blobs VALUES ('b_1', 'g_1', 'sha', 'text/plain', 3, 'i_1', 't')")
    c.commit()
    c.close()
    db = Database(path)
    db.migrate()
    conn = db.conn()
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    row = conn.execute("SELECT id, name FROM blobs").fetchone()
    assert (row["id"], row["name"]) == ("b_1", None)
    cols = [r["name"] for r in conn.execute("PRAGMA table_info(deliveries)")]
    assert "expiry_reported" in cols  # v3
    db.close()
