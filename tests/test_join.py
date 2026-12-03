"""Join, resume, locking, release/retire, humans, session replacement."""

import httpx
import pytest

from agentbus.hub.identity import ensure_human
from agentbus.hub.state import Hub
from agentbus.proof import compute_proof, sha256_hex
from tests.helpers import (
    ADMIN,
    SECRET_A,
    SECRET_B,
    assert_error,
    bearer,
    join,
    join_raw,
)


def identity_row(hub: Hub, name: str, group: str = "default", *, live: bool = True) -> dict:
    sql = (
        "SELECT i.* FROM identities i JOIN groups g ON g.id = i.group_id "
        "WHERE g.name = ? AND i.name = ?"
    )
    if live:
        sql += " AND i.retired_at IS NULL"
    return dict(hub.db.conn().execute(sql, (group, name)).fetchone())


def join_events(hub: Hub) -> list[dict]:
    return hub.repo.list_events(type="join")


def test_proof_vector():
    # Cross-checked with: printf 'default\nreviewer1' | openssl dgst -sha256 -hmac '<secret>'
    assert (
        compute_proof("test-secret-0123456789abcdefghijklmnop", "default", "reviewer1")
        == "bcdc91458afe25ac31294cc06b0deccc0a43090ab37e6d23083e02b394fb15bd"
    )


async def test_create(client: httpx.AsyncClient, hub: Hub):
    r = await join_raw(client, "developer")
    assert r.status_code == 200
    body = r.json()
    assert body["group"] == "default" and body["name"] == "developer"
    assert body["read_only"] is False and body["active_peers"] == []
    assert len(body["session_token"]) >= 40
    row = identity_row(hub, "developer")
    assert row["origin"] == "agent"
    assert row["proof_hash"] == sha256_hex(compute_proof(SECRET_A, "default", "developer"))
    assert join_events(hub)[-1]["payload"] == {"how": "created"}


async def test_group_defaults_to_default(client: httpx.AsyncClient):
    proof = compute_proof(SECRET_A, "default", "x")
    r = await client.post("/v1/join", json={"name": "x", "proof": proof})
    assert r.status_code == 200 and r.json()["group"] == "default"


async def test_resume_with_same_secret_keeps_identity(client: httpx.AsyncClient, hub: Hub):
    await join(client, "developer")
    first = identity_row(hub, "developer")["id"]
    await join(client, "developer")
    assert identity_row(hub, "developer")["id"] == first
    assert join_events(hub)[-1]["payload"]["how"] == "resumed"


async def test_different_secret_is_name_taken(client: httpx.AsyncClient):
    await join(client, "developer", secret=SECRET_A)
    assert_error(await join_raw(client, "developer", secret=SECRET_B), 409, "name_taken")


async def test_same_name_in_another_group_is_independent(client: httpx.AsyncClient):
    await join(client, "developer", secret=SECRET_A)
    await join(client, "developer", group="other", secret=SECRET_B)


@pytest.mark.parametrize(
    "group,name", [("default", "Bad Name"), ("default", ""), ("UPPER", "ok"), ("default", "-x")]
)
async def test_invalid_names(client: httpx.AsyncClient, group, name):
    r = await client.post("/v1/join", json={"group": group, "name": name, "proof": "0" * 64})
    assert_error(r, 422, "invalid_name")


@pytest.mark.parametrize("proof", ["", "abc", "G" * 64, "0" * 63, "A" * 64])
async def test_malformed_proof(client: httpx.AsyncClient, proof):
    r = await client.post("/v1/join", json={"name": "x", "proof": proof})
    assert_error(r, 422, "invalid_proof")


async def test_autocreates_group(client: httpx.AsyncClient, hub: Hub):
    await join(client, "a", group="project")
    assert hub.repo.get_group("project") is not None


async def test_autocreate_disabled(client_with):
    async with client_with(allow_group_autocreate=False) as c:
        assert_error(await join_raw(c, "a", group="project"), 404, "group_not_found")
        await join(c, "a")  # default still exists


async def test_failed_join_does_not_create_group(client: httpx.AsyncClient, hub: Hub):
    r = await client.post("/v1/join", json={"group": "newgroup", "name": "x", "proof": "bad"})
    assert r.status_code == 422
    assert hub.repo.get_group("newgroup") is None


# locked groups


async def lock(client: httpx.AsyncClient, group: str = "default") -> None:
    r = await client.post(f"/v1/admin/groups/{group}/lock", headers=ADMIN)
    assert r.status_code == 200 and r.json()["locked"] is True


async def test_locked_group_rejects_new_names(client: httpx.AsyncClient):
    await lock(client)
    assert_error(await join_raw(client, "newcomer"), 403, "group_locked")


async def test_locked_group_allows_resume(client: httpx.AsyncClient):
    await join(client, "developer")
    await lock(client)
    await join(client, "developer")


async def test_locked_group_rejects_rebind_until_unlocked(client: httpx.AsyncClient, hub: Hub):
    await join(client, "developer", secret=SECRET_A)
    original = identity_row(hub, "developer")["id"]
    await client.post("/v1/admin/identities/default/developer/release", headers=ADMIN)
    await lock(client)
    assert_error(await join_raw(client, "developer", secret=SECRET_B), 403, "group_locked")
    await client.post("/v1/admin/groups/default/unlock", headers=ADMIN)
    await join(client, "developer", secret=SECRET_B)
    assert identity_row(hub, "developer")["id"] == original


# release / retire


async def test_release_then_rebind_keeps_identity(client: httpx.AsyncClient, hub: Hub):
    old_token = await join(client, "worker", secret=SECRET_A)
    original = identity_row(hub, "worker")["id"]
    r = await client.post("/v1/admin/identities/default/worker/release", headers=ADMIN)
    assert r.status_code == 200
    body = assert_error(await client.get("/v1/me", headers=bearer(old_token)), 401, "session_ended")
    assert body["detail"] == {"reason": "released"}

    await join(client, "worker", secret=SECRET_B)  # any proof rebinds
    row = identity_row(hub, "worker")
    assert row["id"] == original
    assert row["released_at"] is None
    assert row["proof_hash"] == sha256_hex(compute_proof(SECRET_B, "default", "worker"))
    assert join_events(hub)[-1]["payload"]["how"] == "rebound"
    # and the new credential is now the binding one
    assert_error(await join_raw(client, "worker", secret=SECRET_A), 409, "name_taken")


async def test_retire_frees_name_for_new_identity(client: httpx.AsyncClient, hub: Hub):
    old_token = await join(client, "worker", secret=SECRET_A)
    original = identity_row(hub, "worker")["id"]
    r = await client.post("/v1/admin/identities/default/worker/retire", headers=ADMIN)
    assert r.status_code == 200
    body = assert_error(await client.get("/v1/me", headers=bearer(old_token)), 401, "session_ended")
    assert body["detail"] == {"reason": "retired"}

    await join(client, "worker", secret=SECRET_B)
    new = identity_row(hub, "worker")
    assert new["id"] != original
    assert join_events(hub)[-1]["payload"]["how"] == "created"
    old = hub.db.conn().execute("SELECT retired_at FROM identities WHERE id = ?", (original,))
    assert old.fetchone()["retired_at"] is not None


async def test_retire_removes_participations(client: httpx.AsyncClient, hub: Hub):
    await join(client, "worker")
    iid = identity_row(hub, "worker")["id"]
    with hub.db.transaction() as c:
        gid = hub.repo.get_group("default", c).id
        c.execute(
            "INSERT INTO threads (id, group_id, created_by, created_at, last_activity) "
            "VALUES ('t_1', ?, ?, 'x', 'x')",
            (gid, iid),
        )
        c.execute("INSERT INTO participants VALUES ('t_1', ?, 'x')", (iid,))
    await client.post("/v1/admin/identities/default/worker/retire", headers=ADMIN)
    count = hub.db.conn().execute("SELECT count(*) FROM participants").fetchone()[0]
    assert count == 0


# humans


async def test_human_name_cannot_be_claimed(client: httpx.AsyncClient, hub: Hub):
    ensure_human(hub, "default", "human")
    assert_error(await join_raw(client, "human"), 409, "name_taken")


async def test_human_identity_has_no_proof(hub: Hub):
    ensure_human(hub, "default", "human")
    row = identity_row(hub, "human")
    assert row["origin"] == "human" and row["proof_hash"] is None
    assert ensure_human(hub, "default", "human").id == row["id"]  # idempotent


async def test_human_name_cannot_shadow_agent(client: httpx.AsyncClient, hub: Hub):
    from agentbus.hub.errors import ApiError

    await join(client, "developer")
    with pytest.raises(ApiError) as e:
        ensure_human(hub, "default", "developer")
    assert e.value.error == "name_taken"


async def test_release_human_rejected(client: httpx.AsyncClient, hub: Hub):
    ensure_human(hub, "default", "human")
    r = await client.post("/v1/admin/identities/default/human/release", headers=ADMIN)
    assert_error(r, 422, "not_agent_identity")


# one live session per identity


async def test_second_join_replaces_first(client: httpx.AsyncClient, hub: Hub):
    t1 = await join(client, "developer")
    s1 = hub.repo.session_by_token_hash(hub.db.conn(), sha256_hex(t1))
    t2 = await join(client, "developer")

    assert_error(await client.get("/v1/me", headers=bearer(t1)), 401, "session_replaced")
    r = await client.get("/v1/me", headers=bearer(t2))
    assert r.status_code == 200
    assert hub.repo.get_session(hub.db.conn(), s1.id).end_reason == "replaced"
    assert join_events(hub)[-1]["payload"] == {"how": "resumed", "replaced_session": s1.id}
    assert [e["session_id"] for e in hub.repo.list_events(type="session_replaced")] == [s1.id]


async def test_replacement_cancels_old_sessions_leases(client: httpx.AsyncClient, hub: Hub):
    t1 = await join(client, "developer")
    s1 = hub.repo.session_by_token_hash(hub.db.conn(), sha256_hex(t1))
    with hub.db.transaction() as c:
        for did, acked in (("d_open", None), ("d_acked", "x")):
            c.execute(
                "INSERT INTO deliveries (id, session_id, identity_id, created_at, lease_expires, "
                "acked_at) VALUES (?, ?, ?, 'x', '9999', ?)",
                (did, s1.id, s1.identity_id, acked),
            )
    await join(client, "developer")
    rows = dict(hub.db.conn().execute("SELECT id, cancelled_at FROM deliveries").fetchall())
    assert rows["d_open"] is not None
    assert rows["d_acked"] is None
    cancelled = hub.repo.list_events(type="delivery_cancelled")
    assert [e["payload"]["delivery_id"] for e in cancelled] == ["d_open"]


async def test_sessions_ended_listeners_notified(client: httpx.AsyncClient, hub: Hub):
    seen: list[list[str]] = []
    hub.sessions_ended_listeners.append(seen.append)
    t1 = await join(client, "developer")
    s1 = hub.repo.session_by_token_hash(hub.db.conn(), sha256_hex(t1)).id
    t2 = await join(client, "developer")
    s2 = hub.repo.session_by_token_hash(hub.db.conn(), sha256_hex(t2)).id
    await client.post("/v1/sessions/end", headers=bearer(t2))
    assert seen == [[s1], [s2]]


# read-only


async def test_join_read_only(client: httpx.AsyncClient, hub: Hub):
    r = await join_raw(client, "auditor", read_only=True)
    assert r.json()["read_only"] is True
    assert identity_row(hub, "auditor")["read_only"] == 1
    # a later session cannot loosen an identity's read-only flag
    r = await join_raw(client, "auditor", read_only=False)
    assert r.json()["read_only"] is True


async def test_session_can_tighten_read_only(client: httpx.AsyncClient, hub: Hub):
    await join(client, "developer")
    r = await join_raw(client, "developer", read_only=True)
    assert r.json()["read_only"] is True
    assert identity_row(hub, "developer")["read_only"] == 0
    me = await client.get("/v1/me", headers=bearer(r.json()["session_token"]))
    assert me.json()["read_only"] is True


async def test_active_peers_on_join(client: httpx.AsyncClient):
    await join(client, "developer")
    r = await join_raw(client, "reviewer1", secret=SECRET_B)
    assert r.json()["active_peers"] == ["developer"]


async def test_join_reports_group_created(client):
    """A typo ("trail2") silently created a group. join now says so."""
    r = await join_raw(client, "a", group="trail2")
    assert r.json()["group_created"] is True
    r = await join_raw(client, "b", group="trail2", secret=SECRET_B)
    assert r.json()["group_created"] is False
    assert (await join_raw(client, "c")).json()["group_created"] is False  # default exists
