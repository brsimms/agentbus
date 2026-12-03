"""send: addressing, eligibility, idempotency, and send_failed events."""

import httpx
import pytest

from agentbus.clock import FakeClock
from agentbus.hub.identity import ensure_human
from agentbus.hub.state import Hub
from tests.helpers import ADMIN, SECRET_B, assert_error, bearer, bodies, join, read, send, send_raw

SECRET_C = "secret-c-0123456789abcdefghijklmnopqrstuvwxyz"


def message_row(hub: Hub, message_id: str) -> dict:
    return dict(
        hub.db.conn().execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
    )


def participants(hub: Hub, thread_id: str) -> set[str]:
    return set(hub.repo.participant_names(hub.db.conn(), thread_id))


def count(hub: Hub, table: str) -> int:
    return hub.db.conn().execute(f"SELECT count(*) FROM {table}").fetchone()[0]


@pytest.fixture
async def dev(client: httpx.AsyncClient) -> str:
    return await join(client, "developer")


@pytest.fixture
async def rev(client: httpx.AsyncClient) -> str:
    return await join(client, "reviewer1", secret=SECRET_B)


# the send table


async def test_to_without_thread_creates_thread(client, hub: Hub, dev, rev):
    r = await send(client, dev, "please review foo", to="reviewer1", kind="request")
    assert r["message_id"].startswith("m_") and r["thread"].startswith("t_")
    assert isinstance(r["seq"], int)
    assert participants(hub, r["thread"]) == {"developer", "reviewer1"}
    msg = hub.repo.message_dict(hub.repo.get_message(hub.db.conn(), r["message_id"]))
    assert msg == {
        "id": r["message_id"],
        "seq": r["seq"],
        "thread": r["thread"],
        "group": "default",
        "from": "developer",
        "to": "reviewer1",
        "kind": "request",
        "body": "please review foo",
        "refs": [],
        "created_at": "2026-01-01T00:00:00.000Z",
    }
    ev = hub.repo.list_events(type="send")[-1]
    assert ev["thread_id"] == r["thread"]
    assert ev["payload"]["thread_created"] is True


async def test_to_without_thread_always_creates_new_thread(client, dev, rev):
    a = await send(client, dev, to="reviewer1")
    b = await send(client, dev, to="reviewer1")
    assert a["thread"] != b["thread"]


async def test_thread_reply_has_no_to(client, hub: Hub, dev, rev):
    t = (await send(client, dev, to="reviewer1"))["thread"]
    r = await send(client, rev, "reply", thread=t)
    assert r["thread"] == t
    assert message_row(hub, r["message_id"])["to_identity"] is None


async def test_thread_send_auto_subscribes_sender(client, hub: Hub, dev, rev):
    t = (await send(client, dev, to="reviewer1"))["thread"]
    lead = await join(client, "lead", secret=SECRET_C)
    await send(client, lead, "chiming in", thread=t)
    assert participants(hub, t) == {"developer", "reviewer1", "lead"}
    ev = hub.repo.list_events(type="thread_join")[-1]
    assert ev["thread_id"] == t and ev["payload"] == {"via": "send"}


async def test_thread_plus_to_adds_recipient(client, hub: Hub, dev, rev):
    t = (await send(client, dev, to="reviewer1"))["thread"]
    await join(client, "reviewer2", secret=SECRET_C)
    r = await send(client, dev, "you too", thread=t, to="reviewer2")
    assert participants(hub, t) == {"developer", "reviewer1", "reviewer2"}
    row = message_row(hub, r["message_id"])
    assert row["to_identity"] is not None
    ev = hub.repo.list_events(type="thread_join")[-1]
    assert ev["payload"] == {"via": "send", "added_by": "developer"}


async def test_thread_plus_existing_participant_adds_nothing(client, hub: Hub, dev, rev):
    t = (await send(client, dev, to="reviewer1"))["thread"]
    await send(client, dev, "for you", thread=t, to="reviewer1")
    assert hub.repo.list_events(type="thread_join") == []


async def test_broadcast_includes_humans_and_active_agents_only(
    client, hub: Hub, clock: FakeClock, dev
):
    await join(client, "stale", secret=SECRET_B)
    clock.advance(hub.config.liveness_grace_s + 1)
    dev = await join(client, "developer")  # fresh heartbeat for the sender
    await join(client, "auditor", secret=SECRET_C, read_only=True)  # read-only, active
    ensure_human(hub, "default", "human")  # no session at all
    r = await send(client, dev, "standup", to="*")
    assert participants(hub, r["thread"]) == {"developer", "auditor", "human"}
    assert message_row(hub, r["message_id"])["to_identity"] is None


async def test_broadcast_with_no_one_else(client, hub: Hub, dev):
    assert_error(await send_raw(client, dev, to="*"), 422, "no_recipients")


async def test_broadcast_into_thread_rejected(client, dev, rev):
    t = (await send(client, dev, to="reviewer1"))["thread"]
    assert_error(await send_raw(client, dev, to="*", thread=t), 422, "use_join_thread")


async def test_needs_to_or_thread(client, dev):
    assert_error(await send_raw(client, dev), 422, "missing_target")


# recipient eligibility


async def test_inactive_agent_recipient(client, hub: Hub, clock: FakeClock, rev):
    clock.advance(hub.config.liveness_grace_s + 1)
    dev = await join(client, "developer")
    assert_error(await send_raw(client, dev, to="reviewer1"), 409, "recipient_inactive")


async def test_ended_session_recipient_inactive(client, dev, rev):
    await client.post("/v1/sessions/end", headers=bearer(rev))
    assert_error(await send_raw(client, dev, to="reviewer1"), 409, "recipient_inactive")


async def test_human_recipient_without_session(client, hub: Hub, dev):
    ensure_human(hub, "default", "human")
    r = await send(client, dev, "need a decision", to="human")
    assert participants(hub, r["thread"]) == {"developer", "human"}


async def test_read_only_recipient(client, dev):
    await join(client, "auditor", secret=SECRET_B, read_only=True)
    await send(client, dev, "fyi", to="auditor")


async def test_released_agent_is_inactive(client, dev, rev):
    await client.post("/v1/admin/identities/default/reviewer1/release", headers=ADMIN)
    assert_error(await send_raw(client, dev, to="reviewer1"), 409, "recipient_inactive")


@pytest.mark.parametrize("name", ["ghost", "retiree"])
async def test_unknown_or_retired_recipient(client, dev, name):
    await join(client, "retiree", secret=SECRET_B)
    await client.post("/v1/admin/identities/default/retiree/retire", headers=ADMIN)
    assert_error(await send_raw(client, dev, to=name), 404, "unknown_recipient")


async def test_recipient_must_be_in_callers_group(client, dev):
    await join(client, "outsider", group="other", secret=SECRET_B)
    assert_error(await send_raw(client, dev, to="outsider"), 404, "unknown_recipient")


async def test_cannot_send_to_self(client, dev):
    assert_error(await send_raw(client, dev, to="developer"), 422, "cannot_send_to_self")


async def test_inactive_to_on_thread_send(client, hub: Hub, dev, rev):
    t = (await send(client, dev, to="reviewer1"))["thread"]
    r2 = await join(client, "reviewer2", secret=SECRET_C)
    await client.post("/v1/sessions/end", headers=bearer(r2))
    assert_error(await send_raw(client, dev, thread=t, to="reviewer2"), 409, "recipient_inactive")


# queue=true: offline handoff


async def test_queue_to_inactive_agent_waits_for_its_next_session(client, hub: Hub, dev, rev):
    await client.post("/v1/sessions/end", headers=bearer(rev))
    r = await send(client, dev, "for when you're back", to="reviewer1", queue=True)
    assert r["recipient_active"] is False
    ev = hub.repo.list_events(type="send")[-1]
    assert ev["payload"]["queued"] is True
    rev2 = await join(client, "reviewer1", secret=SECRET_B)
    got = await read(client, rev2)
    assert bodies(got) == ["for when you're back"]


async def test_queue_to_active_agent_is_a_normal_send(client, hub: Hub, dev, rev):
    r = await send(client, dev, to="reviewer1", queue=True)
    assert r["recipient_active"] is True
    assert "queued" not in hub.repo.list_events(type="send")[-1]["payload"]
    # without queue the response says so too
    assert (await send(client, dev, to="reviewer1"))["recipient_active"] is True


async def test_queue_into_existing_thread_adds_inactive_agent(client, hub: Hub, dev, rev):
    t = (await send(client, dev, to="reviewer1"))["thread"]
    r2 = await join(client, "reviewer2", secret=SECRET_C)
    await client.post("/v1/sessions/end", headers=bearer(r2))
    r = await send(client, dev, "pick this up", thread=t, to="reviewer2", queue=True)
    assert r["recipient_active"] is False
    assert participants(hub, t) == {"developer", "reviewer1", "reviewer2"}


@pytest.mark.parametrize("name", ["ghost", "retiree"])
async def test_queue_still_refuses_unknown_or_retired(client, dev, name):
    await join(client, "retiree", secret=SECRET_B)
    await client.post("/v1/admin/identities/default/retiree/retire", headers=ADMIN)
    assert_error(await send_raw(client, dev, to=name, queue=True), 404, "unknown_recipient")


async def test_queue_needs_one_named_recipient(client, dev, rev):
    t = (await send(client, dev, to="reviewer1"))["thread"]
    assert_error(await send_raw(client, dev, to="*", queue=True), 422, "queue_needs_recipient")
    assert_error(await send_raw(client, dev, thread=t, queue=True), 422, "queue_needs_recipient")


async def test_broadcast_reaches_active_agents_only(client, hub: Hub, dev, rev):
    r2 = await join(client, "reviewer2", secret=SECRET_C)
    await client.post("/v1/sessions/end", headers=bearer(r2))
    r = await send(client, dev, "server restarting", to="*")
    assert "recipient_active" not in r
    assert participants(hub, r["thread"]) == {"developer", "reviewer1"}


# other validation


async def test_closed_thread(client, dev, rev):
    t = (await send(client, dev, to="reviewer1"))["thread"]
    await client.patch(f"/v1/threads/{t}", json={"status": "closed"}, headers=bearer(dev))
    assert_error(await send_raw(client, rev, thread=t), 409, "thread_closed")


async def test_thread_in_other_group(client, dev):
    o1 = await join(client, "a", group="other", secret=SECRET_B)
    await join(client, "b", group="other", secret=SECRET_C)
    t = (await send(client, o1, to="b"))["thread"]
    assert_error(await send_raw(client, dev, thread=t), 404, "thread_not_found")
    assert_error(await send_raw(client, dev, thread="t_nope"), 404, "thread_not_found")


@pytest.mark.parametrize("body", ["", "   ", "\n\t"])
async def test_empty_body(client, dev, rev, body):
    assert_error(await send_raw(client, dev, body, to="reviewer1"), 422, "empty_body")


async def test_body_length_limit(client_with):
    async with client_with(max_body_chars=10) as c:
        dev = await join(c, "developer")
        await join(c, "reviewer1", secret=SECRET_B)
        await send(c, dev, "x" * 10, to="reviewer1")
        assert_error(await send_raw(c, dev, "x" * 11, to="reviewer1"), 422, "body_too_long")


async def test_refs_must_be_blobs_in_group(client, hub: Hub, dev, rev):
    with hub.db.transaction() as c:
        gid = hub.repo.get_group("default", c).id
        iid = c.execute("SELECT id FROM identities WHERE name = 'developer'").fetchone()[0]
        c.execute(
            "INSERT INTO blobs (id, group_id, sha256, mime, size, created_by, created_at) "
            "VALUES ('b_ok', ?, 'sha', 'text/plain', 1, ?, 'x')",
            (gid, iid),
        )
    await send(client, dev, "see blob", to="reviewer1", refs=["b_ok"])
    r = await send_raw(client, dev, "see blob", to="reviewer1", refs=["b_ok", "b_missing"])
    body = assert_error(r, 422, "invalid_refs")
    assert body["detail"] == {"missing": ["b_missing"]}


async def test_kind_is_free_form_up_to_64_chars(client, hub: Hub, dev, rev):
    """`kind` content isn't validated; its length is capped."""
    for kind in ("", "k" * 64, "Done! ✓"):
        r = await send(client, dev, to="reviewer1", kind=kind)
        assert message_row(hub, r["message_id"])["kind"] == kind
    assert_error(await send_raw(client, dev, to="reviewer1", kind="k" * 65), 422, "invalid_kind")


async def test_refs_are_capped(client, hub: Hub, dev, rev):
    refs = [f"b_{i:026d}" for i in range(101)]
    assert_error(await send_raw(client, dev, to="reviewer1", refs=refs), 422, "too_many_refs")


async def test_request_bodies_are_capped_before_parsing(client, hub: Hub, dev):
    big = b'{"body": "' + b"x" * (1024 * 1024) + b'", "to": "reviewer1"}'
    headers = {"Authorization": f"Bearer {dev}", "Content-Type": "application/json"}
    r = await client.post("/v1/messages", content=big, headers=headers)
    assert_error(r, 413, "body_too_large")

    async def chunks():  # no Content-Length: counted while streaming
        for _ in range(17):
            yield b"x" * 65536

    r = await client.post("/v1/messages", content=chunks(), headers=headers)
    assert_error(r, 413, "body_too_large")
    # blobs have their own, larger cap
    r = await client.post(
        "/v1/blobs", content=b"y" * (2 * 1024 * 1024),
        headers={"Authorization": f"Bearer {dev}", "Content-Type": "text/plain"},
    )  # fmt: skip
    assert r.status_code == 200, r.text


async def test_read_only_cannot_send(client, hub: Hub, dev):
    ro = await join(client, "auditor", secret=SECRET_B, read_only=True)
    assert_error(await send_raw(client, ro, to="developer"), 403, "read_only")
    assert count(hub, "messages") == 0


# failures write nothing but send_failed


async def test_failure_writes_only_send_failed_event(client, hub: Hub, dev, rev):
    t = (await send(client, dev, to="reviewer1"))["thread"]
    before = {tbl: count(hub, tbl) for tbl in ("messages", "threads", "participants")}
    r2 = await join(client, "reviewer2", secret=SECRET_C)
    await client.post("/v1/sessions/end", headers=bearer(r2))
    # this would auto-add reviewer2 and the sender's participation, then fail
    await send_raw(client, dev, thread=t, to="reviewer2")
    await send_raw(client, dev, to="ghost")
    after = {tbl: count(hub, tbl) for tbl in ("messages", "threads", "participants")}
    assert before == after
    failed = hub.repo.list_events(type="send_failed")
    assert [e["payload"] for e in failed] == [
        {"reason": "recipient_inactive", "to": "reviewer2", "thread": t},
        {"reason": "unknown_recipient", "to": "ghost", "thread": None},
    ]
    assert failed[0]["thread_id"] == t


async def test_last_activity_updated(client, hub: Hub, clock: FakeClock, dev, rev):
    t = (await send(client, dev, to="reviewer1"))["thread"]
    clock.advance(30)
    await send(client, rev, thread=t)
    row = hub.repo.get_thread(hub.db.conn(), t)
    assert row["last_activity"] == "2026-01-01T00:00:30.000Z"


async def test_message_listeners_get_recipients(client, hub: Hub, dev, rev):
    seen = []
    hub.message_listeners.append(lambda m, recipients: seen.append((m["from"], recipients)))
    r = await send(client, dev, to="reviewer1")
    await send(client, rev, thread=r["thread"])
    ids = dict(hub.db.conn().execute("SELECT name, id FROM identities").fetchall())
    assert seen == [("developer", [ids["reviewer1"]]), ("reviewer1", [ids["developer"]])]


# idempotency


async def test_same_key_same_response_one_message(client, hub: Hub, dev, rev):
    seen = []
    hub.message_listeners.append(lambda m, r: seen.append(m["id"]))
    a = await send(client, dev, to="reviewer1", key="k1")
    b = await send(client, dev, to="reviewer1", key="k1")
    assert a == b
    assert count(hub, "messages") == 1 and count(hub, "threads") == 1
    assert len(hub.repo.list_events(type="send")) == 1
    assert seen == [a["message_id"]]  # replay does not re-notify


async def test_different_keys_two_messages(client, hub: Hub, dev, rev):
    a = await send(client, dev, to="reviewer1", key="k1")
    b = await send(client, dev, to="reviewer1", key="k2")
    assert a != b and count(hub, "messages") == 2


async def test_no_key_no_dedup(client, hub: Hub, dev, rev):
    await send(client, dev, to="reviewer1")
    await send(client, dev, to="reviewer1")
    assert count(hub, "messages") == 2


async def test_keys_are_per_session(client, hub: Hub, dev, rev):
    await send(client, dev, to="reviewer1", key="k1")
    await send(client, rev, to="developer", key="k1")
    assert count(hub, "messages") == 2


async def test_failed_send_is_not_cached(client, hub: Hub, clock: FakeClock, dev):
    assert_error(await send_raw(client, dev, to="reviewer1", key="k1"), 404, "unknown_recipient")
    await join(client, "reviewer1", secret=SECRET_B)
    await send(client, dev, to="reviewer1", key="k1")
    assert count(hub, "messages") == 1


async def test_idempotency_ttl(client_with, clock: FakeClock):
    async with client_with(idempotency_ttl_s=10) as c:
        dev = await join(c, "developer")
        await join(c, "reviewer1", secret=SECRET_B)
        a = await send(c, dev, to="reviewer1", key="k1")
        clock.advance(5)
        assert await send(c, dev, to="reviewer1", key="k1") == a  # within TTL: replay
        clock.advance(6)
        await join(c, "reviewer1", secret=SECRET_B)  # keep the recipient active
        b = await send(c, dev, to="reviewer1", key="k1")  # past TTL: processed anew
        assert b["message_id"] != a["message_id"]


async def test_expired_idempotency_rows_are_swept(client, hub: Hub, clock: FakeClock, dev, rev):
    await send(client, dev, to="reviewer1", key="k1")
    clock.advance(hub.config.idempotency_ttl_s + 1)
    dev = await join(client, "developer")
    await join(client, "reviewer1", secret=SECRET_B)
    await send(client, dev, to="reviewer1", key="k2")
    keys = [r[0] for r in hub.db.conn().execute("SELECT key FROM idempotency")]
    assert keys == ["k2"]


async def test_bad_idempotency_key(client, dev, rev):
    r = await send_raw(client, dev, to="reviewer1", key="k" * 201)
    assert_error(r, 422, "invalid_idempotency_key")
