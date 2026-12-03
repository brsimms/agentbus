"""Post-as-human, release vs retire, and the unrestricted admin views."""

import httpx
import pytest

from agentbus.hub.state import Hub
from tests.helpers import ADMIN, SECRET_B, ack, assert_error, bearer, join, read, send

SECRET_C = "secret-c-0123456789abcdefghijklmnopqrstuvwxyz"


@pytest.fixture
async def dev(client: httpx.AsyncClient) -> str:
    return await join(client, "developer")


@pytest.fixture
async def rev(client: httpx.AsyncClient) -> str:
    return await join(client, "reviewer1", secret=SECRET_B)


async def admin_get(client, path, **params):
    r = await client.get(f"/v1/admin{path}", params=params, headers=ADMIN)
    assert r.status_code == 200, r.text
    return r


async def post_as(client, group, name, body, **kw) -> httpx.Response:
    payload = {"as": {"group": group, "name": name}, "body": body, **kw}
    return await client.post("/v1/admin/messages", json=payload, headers=ADMIN)


# post as a human


async def test_post_as_human_creates_human_and_delivers(client, hub: Hub, dev):
    r = await post_as(client, "default", "human", "please prioritise the parser", to="developer")
    assert r.status_code == 200, r.text
    row = hub.db.conn().execute("SELECT origin, proof_hash FROM identities WHERE name='human'")
    assert tuple(row.fetchone()) == ("human", None)
    got = await read(client, dev)
    assert [(m["from"], m["body"]) for m in got["messages"]] == [
        ("human", "please prioritise the parser")
    ]


async def test_human_reply_into_agents_thread(client, hub: Hub, dev, rev):
    t = (await send(client, dev, "stuck: need a decision", to="reviewer1"))["thread"]
    r = await post_as(client, "default", "human", "go with option B", thread=t)
    assert r.json()["thread"] == t
    assert "human" in hub.repo.participant_names(hub.db.conn(), t)
    for tok in (dev, rev):
        bodies = [m["body"] for m in (await read(client, tok))["messages"]]
        assert "go with option B" in bodies


async def test_post_as_human_rules(client, hub: Hub, dev):
    # an agent name cannot be used as a human
    assert_error(
        await post_as(client, "default", "developer", "x", to="developer"), 409, "name_taken"
    )
    # recipients must be active agents, as for any sender
    await join(client, "ghosty", secret=SECRET_B)
    await client.post("/v1/admin/identities/default/ghosty/release", headers=ADMIN)
    r = await post_as(client, "default", "human", "x", to="ghosty")
    assert_error(r, 409, "recipient_inactive")
    assert_error(
        await post_as(client, "nope", "human", "x", to="developer"), 404, "group_not_found"
    )
    r = await client.post(
        "/v1/admin/messages", json={"as": {"group": "default", "name": "human"}, "body": "x",
                                    "to": "developer"},
    )  # fmt: skip
    assert_error(r, 401, "unauthorized")


async def test_post_as_human_can_queue_for_offline_agent(client, hub: Hub, dev):
    await join(client, "ghosty", secret=SECRET_B)
    await client.post("/v1/admin/identities/default/ghosty/release", headers=ADMIN)
    r = await post_as(client, "default", "human", "when you're back", to="ghosty", queue=True)
    assert r.status_code == 200 and r.json()["recipient_active"] is False
    # a released name is still a known identity: whoever claims it next gets the message
    ghosty = await join(client, "ghosty", secret=SECRET_B)
    assert [m["body"] for m in (await read(client, ghosty))["messages"]] == ["when you're back"]


async def test_post_as_human_idempotent(client, hub: Hub, dev):
    h = ADMIN | {"Idempotency-Key": "k1"}
    payload = {"as": {"group": "default", "name": "human"}, "body": "once", "to": "developer"}
    a = (await client.post("/v1/admin/messages", json=payload, headers=h)).json()
    b = (await client.post("/v1/admin/messages", json=payload, headers=h)).json()
    assert a == b
    assert hub.db.conn().execute("SELECT count(*) FROM messages").fetchone()[0] == 1


async def test_retired_human_cannot_post_until_recreated(client, hub: Hub, dev):
    await post_as(client, "default", "human", "first", to="developer")
    await client.post("/v1/admin/identities/default/human/retire", headers=ADMIN)
    r = await post_as(client, "default", "human", "second", to="developer")
    assert r.status_code == 200  # a new human identity is created under the free name
    ids = hub.db.conn().execute("SELECT count(*) FROM identities WHERE name='human'")
    assert ids.fetchone()[0] == 2


# release vs retire


async def test_release_keeps_participation_and_receipts(client, hub: Hub, dev, rev):
    t = (await send(client, dev, "m1", to="reviewer1"))["thread"]
    await ack(client, rev, (await read(client, rev))["delivery_id"])
    await send(client, dev, "m2", thread=t)
    await client.post("/v1/admin/identities/default/reviewer1/release", headers=ADMIN)
    rev2 = await join(client, "reviewer1", secret=SECRET_C)  # a different installation rebinds
    got = await read(client, rev2)
    assert [m["body"] for m in got["messages"]] == ["m2"]  # m1's receipt kept, m2 still unread
    assert "reviewer1" in hub.repo.participant_names(hub.db.conn(), t)


async def test_retire_ends_identity_and_frees_name(client, hub: Hub, dev, rev):
    t = (await send(client, dev, "m1", to="reviewer1"))["thread"]
    await client.post("/v1/admin/identities/default/reviewer1/retire", headers=ADMIN)
    assert "reviewer1" not in hub.repo.participant_names(hub.db.conn(), t)
    rev2 = await join(client, "reviewer1", secret=SECRET_C)
    assert (await read(client, rev2))["messages"] == []  # new identity: no inherited inbox
    md = (await admin_get(client, f"/export/thread/{t}")).text
    assert "reviewer1†" in md


# unrestricted views


@pytest.fixture
async def two_groups(client, dev, rev):
    t = (await send(client, dev, "default-thread parser note", to="reviewer1"))["thread"]
    o1 = await join(client, "a", group="other", secret=SECRET_C)
    await join(client, "b", group="other", secret=SECRET_B)
    t2 = (await send(client, o1, "other-thread parser note", to="b"))["thread"]
    return {"t": t, "t2": t2}


async def test_admin_threads_and_history(client, two_groups):
    threads = (await admin_get(client, "/threads", group="other")).json()
    assert [x["id"] for x in threads] == [two_groups["t2"]]
    assert threads[0]["unread_count"] is None  # admin is not a participant
    h = (await admin_get(client, "/history", thread=two_groups["t"])).json()
    assert [m["body"] for m in h["messages"]] == ["default-thread parser note"]
    h = (await admin_get(client, "/history", group="other")).json()
    assert [m["body"] for m in h["messages"]] == ["other-thread parser note"]
    r = await client.get("/v1/admin/history", headers=ADMIN)
    assert_error(r, 422, "missing_group")
    r = await client.get("/v1/admin/history", params={"thread": "t_nope"}, headers=ADMIN)
    assert_error(r, 404, "thread_not_found")


async def test_admin_search_and_export(client, two_groups):
    res = (await admin_get(client, "/search", group="other", q="parser")).json()
    assert [x["message"]["body"] for x in res["results"]] == ["other-thread parser note"]
    data = (await admin_get(client, f"/export/thread/{two_groups['t2']}", format="json")).json()
    assert data["thread"]["group"] == "other"


async def test_admin_events_all_or_one_group(client, two_groups):
    everything = (await admin_get(client, "/events", type="send", last_n=50)).json()["events"]
    assert {e["group"] for e in everything} == {"default", "other"}
    one = (await admin_get(client, "/events", type="send", group="other")).json()["events"]
    assert {e["group"] for e in one} == {"other"}
    by_thread = (await admin_get(client, "/events", thread=two_groups["t"])).json()["events"]
    assert {e["thread"] for e in by_thread} == {two_groups["t"]}


async def test_admin_agents_all_groups(client, two_groups):
    agents = (await admin_get(client, "/agents")).json()
    assert {(a["group"], a["name"]) for a in agents} == {
        ("default", "developer"), ("default", "reviewer1"), ("other", "a"), ("other", "b"),
    }  # fmt: skip
    only = (await admin_get(client, "/agents", group="other")).json()
    assert {a["name"] for a in only} == {"a", "b"}


async def test_admin_inbox_of_is_read_only(client, hub: Hub, dev, rev):
    t = (await send(client, dev, "m1", to="reviewer1"))["thread"]
    await send(client, dev, "m2", thread=t)
    await read(client, rev, limit=1)  # m1 leased, not acked
    view = (await admin_get(client, "/inbox-of/default/reviewer1")).json()
    assert [(m["body"], m["leased"]) for m in view["messages"]] == [("m1", True), ("m2", False)]
    assert view["count"] == 2
    deliveries = hub.db.conn().execute("SELECT count(*) FROM deliveries").fetchone()[0]
    assert deliveries == 1  # the admin view leased nothing
    r = await client.get("/v1/admin/inbox-of/default/ghost", headers=ADMIN)
    assert_error(r, 404, "identity_not_found")


async def test_admin_views_require_admin_token(client, dev):
    for path in ("/threads?group=default", "/events", "/agents", "/inbox-of/default/developer"):
        r = await client.get(f"/v1/admin{path}", headers=bearer(dev))
        assert_error(r, 401, "unauthorized")


async def test_stale_admin_human_caller_cannot_post(client, hub: Hub, dev):
    """Admin acting as a human that is retired between resolving the identity and the write."""
    from agentbus.hub import messaging
    from agentbus.hub.errors import ApiError
    from agentbus.hub.identity import human_caller

    caller = human_caller(hub, "default", "human")
    await client.post("/v1/admin/identities/default/human/retire", headers=ADMIN)
    with pytest.raises(ApiError) as e:
        messaging.send(hub, caller, messaging.SendRequest(body="late", to="developer"), None)
    assert (e.value.status, e.value.error) == (404, "identity_not_found")
    assert hub.db.conn().execute("SELECT count(*) FROM messages").fetchone()[0] == 0
