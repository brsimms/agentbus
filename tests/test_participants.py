"""The open thread's participants with per-thread stats, for
the Threads page's Participants pane."""

from agentbus.clock import FakeClock
from agentbus.hub.state import Hub
from tests.helpers import ADMIN, SECRET_B, assert_error, bearer, join, read, send

SECRET_C = "secret-c-0123456789abcdefghijklmnopqrstuvwxyz"


async def _participants(client, thread: str) -> dict:
    r = await client.get(f"/v1/admin/threads/{thread}/participants", headers=ADMIN)
    assert r.status_code == 200, r.text
    return r.json()


async def test_per_thread_stats(client, hub: Hub, clock: FakeClock):
    dev = await join(client, "dev")
    dev_joined = hub.repo.now()
    rev = await join(client, "rev", secret=SECRET_B)
    t = (await send(client, dev, "one", to="rev"))["thread"]
    clock.advance(5)
    two = await send(client, dev, "two", thread=t)
    last = hub.repo.now()
    other = (await send(client, rev, "elsewhere", to="dev"))["thread"]  # not this thread
    data = await _participants(client, t)
    assert data["thread"] == t and data["rev"] == (await _row(client, t))["rev"]
    assert data["seq"] == two["seq"]  # the thread's newest message, not the other thread's
    people = {p["name"]: p for p in data["participants"]}
    assert [p["name"] for p in data["participants"]] == ["dev", "rev"]  # joined order
    assert people["dev"] == {
        "name": "dev", "origin": "agent", "current": True, "retired": False,
        "joined_at": dev_joined, "left_at": None, "sent": 2, "last_sent": last, "unread": 0,
        "leased": 0,
    }  # fmt: skip
    assert (people["rev"]["sent"], people["rev"]["last_sent"]) == (0, None)
    assert (people["rev"]["unread"], people["rev"]["leased"]) == (2, 0)
    # a read leases them; an ack clears them (unread is "no receipt", as activity counts it)
    got = await read(client, rev, thread=t)
    people = {p["name"]: p for p in (await _participants(client, t))["participants"]}
    assert (people["rev"]["unread"], people["rev"]["leased"]) == (2, 2)
    await client.post(f"/v1/deliveries/{got['delivery_id']}/ack", headers=bearer(rev))
    people = {p["name"]: p for p in (await _participants(client, t))["participants"]}
    assert (people["rev"]["unread"], people["rev"]["leased"]) == (0, 0)
    assert other != t


async def test_former_participants_come_last_without_live_stats(client, hub: Hub, clock):
    dev = await join(client, "dev")
    rev = await join(client, "rev", secret=SECRET_B)
    third = await join(client, "third", secret=SECRET_C)
    t = (await send(client, dev, "one", to="rev"))["thread"]
    r = await client.post(f"/v1/threads/{t}/participants", headers=bearer(third))
    assert r.status_code == 200, r.text
    await send(client, third, "hi", thread=t)
    clock.advance(1)
    r = await client.delete(f"/v1/threads/{t}/participants/me", headers=bearer(third))
    assert r.status_code == 200, r.text
    left = hub.repo.now()
    clock.advance(1)
    await send(client, rev, "reply", thread=t)
    r = await client.post("/v1/admin/identities/default/rev/retire", headers=ADMIN)
    assert r.status_code == 200, r.text
    retired = hub.repo.now()
    rows = (await _participants(client, t))["participants"]
    assert [(p["name"], p["current"], p["retired"]) for p in rows] == [
        ("dev", True, False), ("rev", False, True), ("third", False, False)]  # fmt: skip
    for p in rows[1:]:
        assert (p["joined_at"], p["unread"], p["leased"]) == (None, None, None)
        assert p["sent"] == 1
    # when they went: a leave, or (retired without leaving) the retirement
    assert (rows[1]["left_at"], rows[2]["left_at"], rows[0]["left_at"]) == (retired, left, None)
    # a successor taking the retired name is another row
    await join(client, "rev", secret=SECRET_C)
    r = await client.post(f"/v1/threads/{t}/participants",
                          headers=bearer(await join(client, "rev", secret=SECRET_C)))  # fmt: skip
    assert r.status_code == 200, r.text
    rows = (await _participants(client, t))["participants"]
    assert [(p["name"], p["current"], p["retired"]) for p in rows] == [
        ("dev", True, False), ("rev", True, False), ("rev", False, True),
        ("third", False, False)]  # fmt: skip
    assert rows[1]["sent"] == 0 and rows[2]["sent"] == 1


async def test_humans_have_no_unread_and_unknown_threads_404(client, hub: Hub):
    dev = await join(client, "dev")
    r = await client.post("/v1/admin/messages", headers=ADMIN, json={
        "as": {"group": "default", "name": "boss"}, "body": "hello", "to": "dev"})  # fmt: skip
    assert r.status_code == 200, r.text
    t = r.json()["thread"]
    people = {p["name"]: p for p in (await _participants(client, t))["participants"]}
    assert people["boss"]["origin"] == "human" and people["boss"]["unread"] is None
    assert people["dev"]["unread"] == 1
    assert dev  # joined, so the human could address it
    r = await client.get("/v1/admin/threads/t_nope/participants", headers=ADMIN)
    assert_error(r, 404, "thread_not_found")


async def _row(client, thread: str) -> dict:
    r = await client.get("/v1/admin/threads", params={"group": "default"}, headers=ADMIN)
    return next(t for t in r.json() if t["id"] == thread)
