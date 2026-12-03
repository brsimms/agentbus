"""What peers can see about each other's activity: the push mode a
client reported at join, its last real bus call, and whether it's blocked in a read now."""

import asyncio

import httpx

from agentbus.clock import FakeClock
from agentbus.hub.state import Hub
from agentbus.proof import compute_proof
from tests.helpers import SECRET_A, SECRET_B, assert_error, bearer, join, send
from tests.test_blocking import until, wait_read


async def agents(client: httpx.AsyncClient, token: str) -> dict[str, dict]:
    r = await client.get("/v1/agents", headers=bearer(token))
    assert r.status_code == 200, r.text
    return {a["name"]: a for a in r.json()}


async def join_push(client: httpx.AsyncClient, name: str, secret: str, push) -> httpx.Response:
    proof = compute_proof(secret, "default", name)
    return await client.post("/v1/join", json={"name": name, "proof": proof, "push": push})


async def test_push_mode_reported_at_join(client, hub: Hub):
    r = await join_push(client, "lead", SECRET_A, "claude")
    lead = r.json()["session_token"]
    await join_push(client, "w1", SECRET_B, "codex")
    got = await agents(client, lead)
    assert (got["lead"]["push"], got["w1"]["push"]) == ("claude", "codex")
    ev = hub.repo.list_events(type="join")[-1]
    assert ev["payload"] == {"how": "created", "push": "codex"}
    assert_error(await join_push(client, "w2", SECRET_A, "pager"), 422, "invalid_push")
    # an ended session is no longer wakeable
    w1 = (await join_push(client, "w1", SECRET_B, "codex")).json()["session_token"]
    await client.post("/v1/sessions/end", headers=bearer(w1))
    assert (await agents(client, lead))["w1"]["push"] is None
    # pull-only clients report nothing
    plain = await join(client, "w3")
    assert (await agents(client, plain))["w3"]["push"] is None


async def test_last_call_ignores_heartbeats(client, hub: Hub, clock: FakeClock):
    dev = await join(client, "developer")
    rev = await join(client, "reviewer1", secret=SECRET_B)
    joined = (await agents(client, rev))["developer"]["last_call"]
    clock.advance(30)
    await client.post("/v1/heartbeat", headers=bearer(dev))
    a = (await agents(client, rev))["developer"]
    assert a["last_call"] == joined  # a heartbeat isn't the agent doing anything
    assert a["last_seen"] > joined  # but it does count for presence
    clock.advance(30)
    await send(client, dev, "hi", to="reviewer1")
    assert (await agents(client, rev))["developer"]["last_call"] > a["last_seen"]


async def test_listening_while_blocked_in_read(client, hub: Hub):
    dev = await join(client, "developer")
    rev = await join(client, "reviewer1", secret=SECRET_B)
    assert (await agents(client, dev))["reviewer1"]["listening"] is False
    task = wait_read(client, rev, timeout_s=10)
    await until(
        lambda: hub.notifier.listening(
            hub.db.conn()
            .execute("SELECT id FROM identities WHERE name = 'reviewer1'")
            .fetchone()[0]
        )
    )
    assert (await agents(client, dev))["reviewer1"]["listening"] is True
    await send(client, dev, "wake up", to="reviewer1")
    assert (await task).status_code == 200
    await asyncio.sleep(0.05)
    assert (await agents(client, dev))["reviewer1"]["listening"] is False


async def test_agent_stream_does_not_count_as_listening(client, hub: Hub):
    dev = await join(client, "developer")
    await join(client, "reviewer1", secret=SECRET_B)
    rid = hub.db.conn().execute("SELECT id FROM identities WHERE name='reviewer1'").fetchone()[0]
    w = hub.notifier.register(rid, "s_x", kind="stream")
    try:
        assert hub.notifier.listening(rid) is False
        assert (await agents(client, dev))["reviewer1"]["listening"] is False
    finally:
        hub.notifier.unregister(w)
