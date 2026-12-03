"""Bearer auth, liveness, /me, /agents, admin auth, and log hygiene."""

import logging

import httpx
import pytest

from agentbus.clock import FakeClock
from agentbus.hub.identity import ensure_human
from agentbus.hub.state import Hub
from agentbus.proof import compute_proof, sha256_hex
from tests.helpers import ADMIN, SECRET_A, SECRET_B, assert_error, bearer, join


def session_of(hub: Hub, token: str):
    return hub.repo.session_by_token_hash(hub.db.conn(), sha256_hex(token))


# bearer auth


@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Basic abc"}, {"Authorization": "Bearer "}, bearer("not-a-token")],
)
async def test_unauthenticated_requests_rejected(client: httpx.AsyncClient, headers):
    assert_error(await client.get("/v1/me", headers=headers), 401, "unauthorized")


async def test_public_endpoints_need_no_token(client: httpx.AsyncClient):
    assert (await client.get("/v1/health")).status_code == 200


async def test_authed_request_records_heartbeat(
    client: httpx.AsyncClient, hub: Hub, clock: FakeClock
):
    token = await join(client, "developer")
    before = session_of(hub, token).last_heartbeat
    clock.advance(30)
    await client.get("/v1/me", headers=bearer(token))
    after = session_of(hub, token).last_heartbeat
    assert after > before


async def test_session_expiry(client: httpx.AsyncClient, hub: Hub, clock: FakeClock):
    token = await join(client, "developer")
    clock.advance(hub.config.session_expiry_s + 1)
    body = assert_error(await client.get("/v1/me", headers=bearer(token)), 401, "session_ended")
    assert body["detail"] == {"reason": "expired"}
    assert session_of(hub, token).end_reason == "expired"
    # stays ended
    body = assert_error(await client.get("/v1/me", headers=bearer(token)), 401, "session_ended")
    assert body["detail"] == {"reason": "expired"}


async def test_end_session(client: httpx.AsyncClient, hub: Hub):
    token = await join(client, "developer")
    r = await client.post("/v1/sessions/end", headers=bearer(token))
    assert r.json() == {"ok": True}
    body = assert_error(await client.get("/v1/me", headers=bearer(token)), 401, "session_ended")
    assert body["detail"] == {"reason": "ended"}
    assert hub.repo.list_events(type="session_ended")[-1]["payload"] == {"reason": "ended"}


async def test_read_only_session_can_end_itself(client: httpx.AsyncClient):
    token = await join(client, "auditor", read_only=True)
    assert (await client.post("/v1/sessions/end", headers=bearer(token))).status_code == 200


# /me and /agents


async def test_me(client: httpx.AsyncClient):
    token = await join(client, "developer")
    await join(client, "reviewer1", secret=SECRET_B)
    r = await client.get("/v1/me", headers=bearer(token))
    assert r.json() == {
        "group": "default",
        "name": "developer",
        "read_only": False,
        "origin": "agent",
        "active_peers": ["reviewer1"],
    }


async def test_agents_lists_group_only(client: httpx.AsyncClient, hub: Hub, clock: FakeClock):
    token = await join(client, "developer")
    await join(client, "reviewer1", secret=SECRET_B, read_only=True)
    await join(client, "elsewhere", group="other")
    ensure_human(hub, "default", "human")
    r = await client.get("/v1/agents", headers=bearer(token))
    agents = {a["name"]: a for a in r.json()}
    assert set(agents) == {"developer", "reviewer1", "human"}
    assert agents["reviewer1"] == {
        "name": "reviewer1",
        "origin": "agent",
        "active": True,
        "last_seen": "2026-01-01T00:00:00.000Z",
        "read_only": True,
        "released": False,
        "push": None,
        "last_call": "2026-01-01T00:00:00.000Z",
        "listening": False,
    }
    assert agents["human"]["origin"] == "human"
    assert agents["human"]["active"] is False  # humans are never "active"


async def test_agents_shows_released_and_hides_retired(client: httpx.AsyncClient):
    token = await join(client, "developer")
    await join(client, "released1", secret=SECRET_B)
    await join(client, "retired1", secret=SECRET_B)
    await client.post("/v1/admin/identities/default/released1/release", headers=ADMIN)
    await client.post("/v1/admin/identities/default/retired1/retire", headers=ADMIN)
    agents = {a["name"]: a for a in (await client.get("/v1/agents", headers=bearer(token))).json()}
    assert set(agents) == {"developer", "released1"}
    assert agents["released1"]["released"] is True
    assert agents["released1"]["active"] is False  # its session was ended


# liveness


async def active_names(client: httpx.AsyncClient, token: str) -> set[str]:
    r = await client.get("/v1/agents", headers=bearer(token))
    return {a["name"] for a in r.json() if a["active"]}


async def test_liveness_grace(client: httpx.AsyncClient, hub: Hub, clock: FakeClock):
    observer = await join(client, "observer")
    worker = await join(client, "worker", secret=SECRET_B)
    grace = hub.config.liveness_grace_s

    clock.advance(grace - 1)
    assert "worker" in await active_names(client, observer)
    clock.advance(2)  # worker's last heartbeat is now grace+1 old
    assert "worker" not in await active_names(client, observer)

    r = await client.post("/v1/heartbeat", headers=bearer(worker))
    assert r.json() == {"ok": True, "active_peers": ["observer"]}
    assert "worker" in await active_names(client, observer)


async def test_any_authed_call_counts_as_heartbeat(
    client: httpx.AsyncClient, hub: Hub, clock: FakeClock
):
    observer = await join(client, "observer")
    worker = await join(client, "worker", secret=SECRET_B)
    for _ in range(3):
        clock.advance(hub.config.liveness_grace_s - 5)
        await client.get("/v1/me", headers=bearer(worker))
        await client.get("/v1/me", headers=bearer(observer))
    assert await active_names(client, observer) == {"observer", "worker"}


async def test_ended_session_is_inactive_immediately(client: httpx.AsyncClient):
    observer = await join(client, "observer")
    worker = await join(client, "worker", secret=SECRET_B)
    await client.post("/v1/sessions/end", headers=bearer(worker))
    assert await active_names(client, observer) == {"observer"}


async def test_liveness_uses_configured_grace(client_with, clock: FakeClock):
    async with client_with(liveness_grace_s=10) as c:
        observer = await join(c, "observer")
        await join(c, "worker", secret=SECRET_B)
        clock.advance(11)
        await c.post("/v1/heartbeat", headers=bearer(observer))
        assert await active_names(c, observer) == {"observer"}


# admin auth and endpoints


@pytest.mark.parametrize("headers", [{}, bearer("wrong"), {"Authorization": "test-admin-token"}])
async def test_admin_requires_admin_token(client: httpx.AsyncClient, headers):
    assert_error(await client.get("/v1/admin/groups", headers=headers), 401, "unauthorized")


async def test_session_token_is_not_admin(client: httpx.AsyncClient):
    token = await join(client, "developer")
    assert_error(await client.get("/v1/admin/groups", headers=bearer(token)), 401, "unauthorized")


async def test_admin_groups(client: httpx.AsyncClient, hub: Hub):
    r = await client.post("/v1/admin/groups", json={"name": "proj", "locked": True}, headers=ADMIN)
    assert r.status_code == 200
    assert r.json() == {"name": "proj", "locked": True, "created_at": "2026-01-01T00:00:00.000Z"}
    r = await client.post("/v1/admin/groups", json={"name": "proj"}, headers=ADMIN)
    assert_error(r, 409, "group_exists")
    r = await client.post("/v1/admin/groups", json={"name": "Bad"}, headers=ADMIN)
    assert_error(r, 422, "invalid_name")
    names = [g["name"] for g in (await client.get("/v1/admin/groups", headers=ADMIN)).json()]
    assert names == ["default", "proj"]
    r = await client.post("/v1/admin/groups/proj/unlock", headers=ADMIN)
    assert r.json()["locked"] is False
    assert_error(
        await client.post("/v1/admin/groups/nope/lock", headers=ADMIN), 404, "group_not_found"
    )
    actions = [e["payload"]["action"] for e in hub.repo.list_events(type="admin")]
    assert actions == ["create_group", "unlock"]


async def test_admin_group_agents(client: httpx.AsyncClient):
    await join(client, "a", group="proj")
    r = await client.get("/v1/admin/groups/proj/agents", headers=ADMIN)
    assert [a["name"] for a in r.json()] == ["a"]
    r = await client.get("/v1/admin/groups/nope/agents", headers=ADMIN)
    assert_error(r, 404, "group_not_found")


async def test_admin_read_only_toggle_applies_to_live_session(client: httpx.AsyncClient):
    token = await join(client, "developer")
    url = "/v1/admin/identities/default/developer/read-only"
    await client.post(url, json={"read_only": True}, headers=ADMIN)
    assert (await client.get("/v1/me", headers=bearer(token))).json()["read_only"] is True
    await client.post(url, json={"read_only": False}, headers=ADMIN)
    assert (await client.get("/v1/me", headers=bearer(token))).json()["read_only"] is False


async def test_admin_unknown_identity(client: httpx.AsyncClient):
    for action in ("release", "retire"):
        r = await client.post(f"/v1/admin/identities/default/ghost/{action}", headers=ADMIN)
        assert_error(r, 404, "identity_not_found")


async def test_admin_revoke(client: httpx.AsyncClient, hub: Hub):
    token = await join(client, "developer")
    sid = session_of(hub, token).id
    assert (await client.post(f"/v1/admin/sessions/{sid}/revoke", headers=ADMIN)).status_code == 200
    body = assert_error(await client.get("/v1/me", headers=bearer(token)), 401, "session_ended")
    assert body["detail"] == {"reason": "revoked"}
    r = await client.post("/v1/admin/sessions/s_nope/revoke", headers=ADMIN)
    assert_error(r, 404, "session_not_found")


# log hygiene: proofs and session tokens are never logged


async def test_tokens_and_proofs_never_logged(
    client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
):
    caplog.set_level(logging.DEBUG)
    token = await join(client, "developer")
    proof = compute_proof(SECRET_A, "default", "developer")
    await client.get("/v1/me", headers=bearer(token))
    await client.get("/v1/me", headers=bearer("bogus-token-value"))
    await client.post("/v1/sessions/end", headers=bearer(token))
    await client.get("/v1/me", headers=bearer(token))
    assert caplog.records, "expected some log output to inspect"
    for rec in caplog.records:
        text = f"{rec.getMessage()} {vars(rec)}"
        for secret in (token, proof, "bogus-token-value", SECRET_A):
            assert secret not in text


async def test_expired_session_is_not_active_even_within_grace(client_with, clock: FakeClock):
    """Expiry shorter than the grace period: presence must agree with auth."""
    async with client_with(session_expiry_s=10, liveness_grace_s=60) as c:
        observer = await join(c, "observer")
        worker = await join(c, "worker", secret=SECRET_B)
        clock.advance(6)
        await c.get("/v1/me", headers=bearer(observer))  # keep the observer alive
        clock.advance(5)  # worker's heartbeat is 11s old: within grace, past expiry
        assert await active_names(c, observer) == {"observer"}
        me = await c.get("/v1/me", headers=bearer(observer))
        assert me.json()["active_peers"] == []
        body = assert_error(await c.get("/v1/me", headers=bearer(worker)), 401, "session_ended")
        assert body["detail"] == {"reason": "expired"}
