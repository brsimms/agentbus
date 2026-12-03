"""Thread endpoints, and writes from read-only sessions."""

import httpx
import pytest

from agentbus.clock import FakeClock
from agentbus.hub.state import Hub
from tests.helpers import ADMIN_TOKEN, SECRET_B, assert_error, bearer, join, send, send_raw

SECRET_C = "secret-c-0123456789abcdefghijklmnopqrstuvwxyz"


@pytest.fixture
async def dev(client: httpx.AsyncClient) -> str:
    return await join(client, "developer")


@pytest.fixture
async def rev(client: httpx.AsyncClient) -> str:
    return await join(client, "reviewer1", secret=SECRET_B)


@pytest.fixture
async def lead(client: httpx.AsyncClient) -> str:
    return await join(client, "lead", secret=SECRET_C)


async def threads(client: httpx.AsyncClient, token: str, **params) -> list[dict]:
    r = await client.get("/v1/threads", params=params, headers=bearer(token))
    assert r.status_code == 200, r.text
    return r.json()


async def test_list_threads(client, clock: FakeClock, dev, rev, lead):
    t1 = (await send(client, dev, "one", to="reviewer1"))["thread"]
    clock.advance(1)
    await send(client, rev, "two", thread=t1)
    await send(client, rev, "three", thread=t1)
    clock.advance(1)
    t2 = (await send(client, rev, "other", to="lead"))["thread"]

    listed = await threads(client, dev)
    assert [t["id"] for t in listed] == [t2, t1]  # most recent activity first
    by_id = {t["id"]: t for t in listed}
    assert by_id[t1] == {
        "id": t1,
        "title": None,
        "status": "open",
        "created_by": "developer",
        "created_at": "2026-01-01T00:00:00.000Z",
        "last_activity": "2026-01-01T00:00:01.000Z",
        "participants": ["developer", "reviewer1"],
        "message_count": 3,
        "unread_count": 2,  # the two from reviewer1; nothing acked yet
    }
    # viewing is group-wide; unread is only for participants
    assert by_id[t2]["unread_count"] is None
    assert by_id[t2]["message_count"] == 1


async def test_list_threads_mine_and_status(client, dev, rev, lead):
    t1 = (await send(client, dev, to="reviewer1"))["thread"]
    t2 = (await send(client, rev, to="lead"))["thread"]
    await client.patch(f"/v1/threads/{t1}", json={"status": "closed"}, headers=bearer(dev))
    assert [t["id"] for t in await threads(client, dev, mine="true")] == [t1]
    assert [t["id"] for t in await threads(client, dev, status="open")] == [t2]
    assert [t["id"] for t in await threads(client, dev, status="closed")] == [t1]


async def test_list_threads_is_group_scoped(client, dev, rev):
    await send(client, dev, to="reviewer1")
    o = await join(client, "x", group="other", secret=SECRET_C)
    assert await threads(client, o) == []


async def test_get_thread(client, dev, rev):
    t = (await send(client, dev, to="reviewer1"))["thread"]
    r = await client.get(f"/v1/threads/{t}", headers=bearer(rev))
    assert r.status_code == 200
    assert r.json()["participants"] == ["developer", "reviewer1"]
    assert_error(
        await client.get("/v1/threads/t_nope", headers=bearer(rev)), 404, "thread_not_found"
    )


async def test_get_thread_other_group_is_404(client, dev, rev):
    t = (await send(client, dev, to="reviewer1"))["thread"]
    o = await join(client, "x", group="other", secret=SECRET_C)
    assert_error(await client.get(f"/v1/threads/{t}", headers=bearer(o)), 404, "thread_not_found")


async def test_join_and_leave_thread(client, hub: Hub, dev, rev, lead):
    t = (await send(client, dev, to="reviewer1"))["thread"]
    r = await client.post(f"/v1/threads/{t}/participants", headers=bearer(lead))
    assert r.status_code == 200
    assert r.json()["participants"] == ["developer", "reviewer1", "lead"]
    # idempotent
    await client.post(f"/v1/threads/{t}/participants", headers=bearer(lead))
    joins = hub.repo.list_events(type="thread_join")
    assert [e["payload"] for e in joins] == [{"via": "join_thread"}]

    r = await client.delete(f"/v1/threads/{t}/participants/me", headers=bearer(lead))
    assert r.json() == {"ok": True}
    await client.delete(f"/v1/threads/{t}/participants/me", headers=bearer(lead))
    assert len(hub.repo.list_events(type="thread_leave")) == 1
    detail = await client.get(f"/v1/threads/{t}", headers=bearer(lead))
    assert detail.json()["participants"] == ["developer", "reviewer1"]


async def test_join_thread_other_group(client, dev, rev):
    t = (await send(client, dev, to="reviewer1"))["thread"]
    o = await join(client, "x", group="other", secret=SECRET_C)
    r = await client.post(f"/v1/threads/{t}/participants", headers=bearer(o))
    assert_error(r, 404, "thread_not_found")


async def test_patch_thread(client, dev, rev, lead):
    t = (await send(client, dev, to="reviewer1"))["thread"]
    r = await client.patch(f"/v1/threads/{t}", json={"title": "foo review"}, headers=bearer(rev))
    assert r.status_code == 200 and r.json()["title"] == "foo review"
    r = await client.patch(f"/v1/threads/{t}", json={"status": "closed"}, headers=bearer(dev))
    assert r.json()["status"] == "closed" and r.json()["title"] == "foo review"
    r = await client.patch(f"/v1/threads/{t}", json={"status": "open"}, headers=bearer(dev))
    assert r.json()["status"] == "open"


async def test_patch_thread_participants_only(client, dev, rev, lead):
    t = (await send(client, dev, to="reviewer1"))["thread"]
    r = await client.patch(f"/v1/threads/{t}", json={"title": "x"}, headers=bearer(lead))
    assert_error(r, 403, "not_participant")


async def test_patch_thread_validation(client, dev, rev):
    t = (await send(client, dev, to="reviewer1"))["thread"]
    r = await client.patch(f"/v1/threads/{t}", json={"status": "archived"}, headers=bearer(dev))
    assert_error(r, 422, "invalid_status")
    r = await client.patch(f"/v1/threads/{t}", json={"title": "x" * 201}, headers=bearer(dev))
    assert_error(r, 422, "title_too_long")


# titles


async def test_send_can_title_a_new_thread(client, hub: Hub, dev, rev):
    t = (await send(client, dev, to="reviewer1", title="  Parser review "))["thread"]
    r = await client.get(f"/v1/threads/{t}", headers=bearer(rev))
    assert r.json()["title"] == "Parser review"  # trimmed
    ev = (
        hub.db.conn()
        .execute("SELECT payload FROM events WHERE type = 'send' AND thread_id = ?", (t,))
        .fetchone()
    )
    assert '"title": "Parser review"' in ev["payload"]


async def test_send_title_validation(client, dev, rev):
    t = (await send(client, dev, to="reviewer1"))["thread"]
    r = await send_raw(client, dev, thread=t, title="rename")
    assert_error(r, 422, "title_on_reply")
    assert_error(await send_raw(client, dev, to="reviewer1", title="   "), 422, "empty_title")
    r = await send_raw(client, dev, to="reviewer1", title="x" * 201)
    assert_error(r, 422, "title_too_long")
    # nothing was created by the failed sends
    assert len(await threads(client, dev)) == 1


async def test_patch_thread_records_event_and_rejects_blank_title(client, hub: Hub, dev, rev):
    t = (await send(client, dev, to="reviewer1"))["thread"]
    r = await client.patch(f"/v1/threads/{t}", json={"title": " "}, headers=bearer(dev))
    assert_error(r, 422, "empty_title")
    await client.patch(f"/v1/threads/{t}", json={"title": "named"}, headers=bearer(dev))
    await client.patch(f"/v1/threads/{t}", json={"title": "named"}, headers=bearer(dev))  # no-op
    rows = (
        hub.db.conn()
        .execute("SELECT payload FROM events WHERE type = 'thread_update' AND thread_id = ?", (t,))
        .fetchall()
    )
    assert [r["payload"] for r in rows] == ['{"title": "named"}']


async def test_admin_can_rename_any_thread(client, hub: Hub, dev, rev):
    t = (await send(client, dev, to="reviewer1"))["thread"]
    r = await client.patch(
        f"/v1/admin/threads/{t}", json={"title": "from the UI"}, headers=bearer(ADMIN_TOKEN)
    )
    assert r.status_code == 200 and r.json()["title"] == "from the UI"
    r = await client.patch(
        f"/v1/admin/threads/{t}", json={"status": "closed"}, headers=bearer(ADMIN_TOKEN)
    )
    assert r.json()["status"] == "closed"
    rows = (
        hub.db.conn()
        .execute(
            "SELECT identity_id, payload FROM events "
            "WHERE type = 'thread_update' AND thread_id = ?",
            (t,),
        )
        .fetchall()
    )
    assert [(r["identity_id"], r["payload"]) for r in rows] == [
        (None, '{"title": "from the UI", "by": "admin"}'),
        (None, '{"status": "closed", "by": "admin"}'),
    ]
    r = await client.patch(
        "/v1/admin/threads/t_nope", json={"title": "x"}, headers=bearer(ADMIN_TOKEN)
    )
    assert_error(r, 404, "thread_not_found")
    r = await client.patch(f"/v1/admin/threads/{t}", json={"title": "x"}, headers=bearer(dev))
    assert r.status_code in (401, 403)


async def test_search_matches_thread_titles(client, dev, rev):
    t = (await send(client, dev, "body text", to="reviewer1", title="Wake-up design 100%"))[
        "thread"
    ]
    await send(client, dev, "other", to="reviewer1", title="Unrelated")
    r = await client.get("/v1/search", params={"q": "wake-UP"}, headers=bearer(rev))
    assert [x["id"] for x in r.json()["threads"]] == [t]
    assert r.json()["results"] == []
    # LIKE wildcards in the query are literal
    r = await client.get("/v1/search", params={"q": "100%"}, headers=bearer(rev))
    assert [x["id"] for x in r.json()["threads"]] == [t]
    r = await client.get("/v1/search", params={"q": "_"}, headers=bearer(rev))
    assert r.json()["threads"] == []
    # scoped searches are about messages only
    r = await client.get(
        "/v1/search", params={"q": "wake", "agent": "developer"}, headers=bearer(rev)
    )
    assert r.json()["threads"] == []


# read-only sessions


async def test_read_only_restrictions(client, hub: Hub, dev, rev):
    t = (await send(client, dev, to="reviewer1"))["thread"]
    ro = await join(client, "auditor", secret=SECRET_C, read_only=True)
    h = bearer(ro)
    assert_error(await client.post(f"/v1/threads/{t}/participants", headers=h), 403, "read_only")
    r = await client.patch(f"/v1/threads/{t}", json={"title": "x"}, headers=h)
    assert_error(r, 403, "read_only")
    # viewing works across the group
    assert (await client.get("/v1/threads", headers=h)).status_code == 200
    assert (await client.get(f"/v1/threads/{t}", headers=h)).status_code == 200


async def test_read_only_can_receive_and_leave(client, hub: Hub, dev):
    ro = await join(client, "auditor", secret=SECRET_C, read_only=True)
    t = (await send(client, dev, "fyi", to="auditor"))["thread"]
    r = await client.delete(f"/v1/threads/{t}/participants/me", headers=bearer(ro))
    assert r.status_code == 200
    assert hub.repo.participant_names(hub.db.conn(), t) == ["developer"]


async def test_unread_count_excludes_leased_messages(client, hub: Hub, dev, rev):
    """Unread_count follows the inbox definition (no receipt and no live lease)."""
    t = (await send(client, dev, "one", to="reviewer1"))["thread"]
    await send(client, dev, "two", thread=t)
    assert (await threads(client, rev))[0]["unread_count"] == 2
    r = await client.get("/v1/inbox", params={"limit": 1}, headers=bearer(rev))  # lease one
    assert len(r.json()["messages"]) == 1
    assert (await threads(client, rev))[0]["unread_count"] == 1
    await client.post(f"/v1/deliveries/{r.json()['delivery_id']}/cancel", headers=bearer(rev))
    assert (await threads(client, rev))[0]["unread_count"] == 2  # back in the inbox
