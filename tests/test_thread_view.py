"""The admin dashboard's bounded thread view and the separate complete export."""

import asyncio
import threading

import httpx
import pytest

from agentbus.clock import to_iso
from agentbus.hub import viewing
from tests.helpers import ADMIN, SECRET_B, assert_error, bearer, bodies, join, put_blob, send


async def test_thread_view_pages_by_sequence_and_keeps_exports_complete(client):
    sender = await join(client, "sender")
    await join(client, "reviewer", secret=SECRET_B)
    blob = (await put_blob(client, sender, b"older attachment", name="review.txt")).json()[
        "blob_id"
    ]
    first = await send(client, sender, "0", to="reviewer", refs=[blob])
    thread = first["thread"]
    for i in range(1, 135):
        if i == 35:
            await send(client, sender, "another thread", to="reviewer")
        await send(client, sender, str(i), thread=thread)
    await client.post("/v1/admin/identities/default/reviewer/retire", headers=ADMIN)

    url = f"/v1/admin/threads/{thread}/view"

    async def view(**params):
        r = await client.get(url, params=params, headers=ADMIN)
        assert r.status_code == 200, r.text
        return r.json()

    latest = await view()
    assert bodies(latest) == [str(i) for i in range(35, 135)]
    assert latest["blobs"] == {}
    assert latest["has_older"] and not latest["has_newer"]
    assert latest["latest_seq"] == latest["messages"][-1]["seq"]
    assert any(p["name"] == "reviewer" and p["retired"] for p in latest["participants"])

    older = await view(before=latest["messages"][0]["seq"])
    assert bodies(older) == [str(i) for i in range(35)]
    assert not older["has_older"] and older["has_newer"]
    assert older["blobs"][blob]["name"] == "review.txt"
    assert older["messages"][0]["to_retired"]
    assert older["rev"] == latest["rev"]
    newer = await view(after=older["messages"][-1]["seq"])
    assert newer["messages"] == latest["messages"]

    anchored = await view(around=first["message_id"])
    assert bodies(anchored) == [str(i) for i in range(100)]
    assert anchored["focus_seq"] == older["messages"][0]["seq"]
    assert not anchored["has_older"] and anchored["has_newer"]
    assert (await view(around=latest["messages"][-1]["id"]))["messages"] == latest["messages"]

    export = f"/v1/admin/export/thread/{thread}"
    assert (await client.get(export, params={"format": "json"}, headers=ADMIN)).json()[
        "messages"
    ] == older["messages"] + latest["messages"]
    md = await client.get(export, params={"inline_blobs": "true"}, headers=ADMIN)
    assert "older attachment" in md.text and "\n134\n" in md.text
    assert_error(await client.get(url, headers=bearer(sender)), 401, "unauthorized")


async def test_thread_view_lands_at_the_range_start_and_counts_the_whole_thread(client, clock):
    sender = await join(client, "sender")
    await join(client, "reviewer", secret=SECRET_B)
    first = await send(client, sender, "before", to="*")
    unrelated = await send(client, sender, "outside this thread", to="*")
    thread = first["thread"]
    clock.advance(60)
    since = to_iso(clock.now())
    inside = [await send(client, sender, f"inside {i}", thread=thread) for i in range(3)]
    clock.advance(60)
    until = to_iso(clock.now())
    clock.advance(60)
    for i in range(101):
        await send(client, sender, f"after {i}", thread=thread)
    url = f"/v1/admin/threads/{thread}/view"

    r = await client.get(
        url, params={"since": since, "until": until, "focus": "range"}, headers=ADMIN
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert len(data["messages"]) == 100
    assert [m["id"] for m in data["messages"][:4]] == [
        first["message_id"],
        *(m["message_id"] for m in inside),
    ]
    assert data["focus_seq"] == data["messages"][1]["seq"]
    assert data["range"] == {"count": 3, "total": 105, "first_seq": data["focus_seq"]}
    assert data["has_newer"]

    for params, code, error in (
        ({"around": unrelated["message_id"]}, 404, "message_not_found"),
        ({"after": 1, "before": 2}, 422, "conflicting_params"),
        ({"before": 2**63}, 422, None),
        ({"focus": "range"}, 422, "missing_range"),
    ):
        r = await client.get(url, params=params, headers=ADMIN)
        if error:
            assert_error(r, code, error)
        else:
            assert r.status_code == code, r.text


def view_url(thread: str) -> str:
    return f"/v1/admin/threads/{thread}/view"


async def get_view(client: httpx.AsyncClient, thread: str, **params) -> dict:
    result = await client.get(view_url(thread), params=params, headers=ADMIN)
    assert result.is_success, result.text
    return result.json()


@pytest.fixture
async def conversation(client):
    sender = await join(client, "author")
    reader = await join(client, "reader", secret=SECRET_B)
    first = await send(client, sender, "first", to="reader")
    return sender, reader, first["thread"]


@pytest.mark.parametrize(
    "params,error",
    [
        ({"before": 0}, None),
        ({"after": -1}, None),
        ({"after": 2**63}, None),
        ({"before": "1.5"}, None),
        ({"focus": "unknown"}, None),
        ({"around": "missing", "before": 1}, "conflicting_params"),
        ({"around": "missing", "after": 0}, "conflicting_params"),
        ({"focus": "range", "since": "2025-01-01", "before": 1}, "conflicting_params"),
        ({"since": "not-a-timestamp"}, "invalid_time"),
        ({"until": "not-a-timestamp"}, "invalid_time"),
        ({"since": "2025-01-02", "until": "2025-01-01"}, "invalid_window"),
        ({"since": "2025-01-01", "until": "2025-01-01"}, "invalid_window"),
    ],
)
async def test_thread_view_rejects_invalid_parameters(client, conversation, params, error):
    _, _, thread = conversation
    result = await client.get(view_url(thread), params=params, headers=ADMIN)
    if error is None:
        assert result.status_code == 422, result.text
    else:
        assert_error(result, 422, error)


@pytest.mark.parametrize(
    "kind", ["anonymous", "wrong token", "same-group agent", "other-group agent"]
)
async def test_thread_view_requires_admin_before_revealing_a_thread(client, conversation, kind):
    sender, _, thread = conversation
    if kind == "same-group agent":
        headers = bearer(sender)
    elif kind == "other-group agent":
        headers = bearer(await join(client, "author", group="different"))
    elif kind == "wrong token":
        headers = bearer("wrong")
    else:
        headers = {}
    for requested in (thread, "t_nonexistent"):
        assert_error(await client.get(view_url(requested), headers=headers), 401, "unauthorized")


async def test_thread_view_cannot_anchor_in_another_group(client, conversation):
    _, _, thread = conversation
    outsider = await join(client, "author", group="different")
    await join(client, "reader", group="different", secret=SECRET_B)
    other = await send(client, outsider, "different group", to="reader")
    absent = await client.get(view_url("t_does_not_exist"), headers=ADMIN)
    assert_error(absent, 404, "thread_not_found")
    missing_anchor = await client.get(
        view_url(thread), params={"around": other["message_id"]}, headers=ADMIN
    )
    assert_error(missing_anchor, 404, "message_not_found")
    assert bodies(await get_view(client, thread)) == ["first"]


@pytest.mark.parametrize(
    "params,expected,has_older,has_newer",
    [
        ({"after": 0}, ["first"], False, False),
        ({"before": 1}, [], False, True),
        ({"after": 2**63 - 1}, [], True, False),
        ({"before": 2**63 - 1}, ["first"], False, False),
    ],
)
async def test_thread_view_extreme_cursors_preserve_snapshot_metadata(
    client, conversation, params, expected, has_older, has_newer
):
    _, _, thread = conversation
    latest = await get_view(client, thread)
    page = await get_view(client, thread, **params)
    assert bodies(page) == expected
    assert page["has_older"] is has_older
    assert page["has_newer"] is has_newer
    for key in ("thread", "participants", "rev", "latest_seq"):
        assert page[key] == latest[key]


async def test_thread_view_inclusive_and_open_time_bounds_use_commit_order(
    client, conversation, clock
):
    sender, _, thread = conversation
    clock.advance(10)
    lower = await send(client, sender, "left bound", thread=thread)
    clock.advance(20)
    upper = await send(client, sender, "right bound", thread=thread)
    clock.advance(-10)
    inside = await send(client, sender, "middle timestamp, committed later", thread=thread)
    clock.advance(20)
    await send(client, sender, "later timestamp", thread=thread)

    since = "2025-12-31T19:00:10-05:00"
    until = "2026-01-01T01:00:30+01:00"
    bounded = await get_view(client, thread, since=since, until=until, focus="range")
    seqs = {m["id"]: m["seq"] for m in bounded["messages"]}
    assert [m["id"] for m in bounded["messages"][1:4]] == [
        lower["message_id"],
        upper["message_id"],
        inside["message_id"],
    ]
    assert bounded["focus_seq"] == seqs[lower["message_id"]]
    assert bounded["range"] == {"count": 3, "total": 5, "first_seq": bounded["focus_seq"]}
    assert (await get_view(client, thread, since=since))["range"]["count"] == 4
    assert (await get_view(client, thread, until=until))["range"]["count"] == 4

    no_match = await get_view(client, thread, until="2025-01-01T00:00:00Z", focus="range")
    assert no_match["range"] == {"count": 0, "total": 5, "first_seq": None}
    assert no_match["focus_seq"] is None
    assert bodies(no_match) == bodies(bounded)


async def test_thread_view_keyset_walk_has_no_duplicates_after_concurrent_appends(
    client, conversation
):
    sender, _, thread = conversation
    for i in range(1, 249):
        if i in (49, 100, 101, 149, 200):
            await send(client, sender, "unrelated commit", to="reader")
        await send(client, sender, str(i), thread=thread)

    newest = await get_view(client, thread)
    middle = await get_view(client, thread, before=newest["messages"][0]["seq"])
    first = await get_view(client, thread, before=middle["messages"][0]["seq"])
    assert [len(page["messages"]) for page in (first, middle, newest)] == [49, 100, 100]
    assert first["has_older"] is False and first["has_newer"] is True
    assert middle["has_older"] is True and middle["has_newer"] is True
    assert newest["has_older"] is True and newest["has_newer"] is False

    await send(client, sender, "appended", thread=thread)
    middle_again = await get_view(client, thread, after=first["messages"][-1]["seq"])
    newest_again = await get_view(client, thread, after=middle_again["messages"][-1]["seq"])
    tail = await get_view(client, thread, after=newest_again["messages"][-1]["seq"])
    assert middle_again["messages"] == middle["messages"]
    assert newest_again["messages"] == newest["messages"]
    assert newest_again["has_newer"] is True
    assert tail["has_newer"] is False
    walked = (
        first["messages"] + middle_again["messages"] + newest_again["messages"] + tail["messages"]
    )
    assert [m["body"] for m in walked] == ["first", *(str(i) for i in range(1, 249)), "appended"]
    assert len({m["id"] for m in walked}) == len(walked)


async def test_thread_view_uses_one_snapshot_across_a_concurrent_commit(
    client, conversation, monkeypatch
):
    sender, _, thread = conversation
    original = viewing.thread_view
    reached = threading.Event()
    resume = threading.Event()

    def pause_after_page(*args, **kwargs):
        result = original(*args, **kwargs)
        if not reached.is_set():
            reached.set()
            assert resume.wait(10), "test did not release the snapshot"
        return result

    before = await get_view(client, thread, until="2026-01-02")
    monkeypatch.setattr(viewing, "thread_view", pause_after_page)
    reading = asyncio.create_task(get_view(client, thread, until="2026-01-02"))
    try:
        assert await asyncio.to_thread(reached.wait, 10), "thread view never took its snapshot"
        await send(client, sender, "committed during page request", thread=thread)
    finally:
        resume.set()
        during = await reading

    after = await get_view(client, thread, until="2026-01-02")
    assert during == before
    assert after["latest_seq"] > during["latest_seq"]
    assert after["rev"] > during["rev"]
    assert after["range"]["total"] == 2
    assert bodies(after) == ["first", "committed during page request"]


async def test_thread_view_keeps_retirement_on_the_historical_identity(client, conversation):
    sender, _, thread = conversation
    retired = await client.post("/v1/admin/identities/default/reader/retire", headers=ADMIN)
    assert retired.is_success, retired.text
    reader = await join(client, "reader", secret=SECRET_B)
    await send(client, reader, "from the new reader", thread=thread, to="author")

    page = await get_view(client, thread)
    old, new = page["messages"]
    assert old["to"] == new["from"] == "reader"
    assert old["to_retired"] is True
    assert new["from_retired"] is False
    assert {
        (p["current"], p["retired"]) for p in page["participants"] if p["name"] == "reader"
    } == {(False, True), (True, False)}

    blob = (await put_blob(client, sender, b"private attachment", name="review.txt")).json()[
        "blob_id"
    ]
    await send(client, sender, "with attachment", thread=thread, refs=[blob])
    page = await get_view(client, thread, around=new["id"])
    assert page["blobs"][blob]["name"] == "review.txt"
    assert "content" not in page["blobs"][blob]
    assert "private attachment" not in str(page)


async def test_thread_view_never_records_an_agent_read_or_lease(client, conversation, hub, clock):
    _, _, thread = conversation

    def state():
        c = hub.db.conn()
        return {
            table: [tuple(row) for row in c.execute(f"SELECT * FROM {table} ORDER BY rowid")]
            for table in ("sessions", "identities", "events", "deliveries", "receipts")
        }, list(c.execute("SELECT * FROM pending_unacked"))

    before = state()
    clock.advance(15)
    for params in ({}, {"after": 0}, {"until": "2026-01-02", "focus": "range"}):
        assert bodies(await get_view(client, thread, **params)) == ["first"]
    assert state() == before
