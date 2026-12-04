"""Inbox, lease, ack, cancel, expiry, out-of-order recovery, and reads from read-only sessions."""

import threading
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from agentbus.clock import FakeClock
from agentbus.hub import reading
from agentbus.hub.errors import ApiError
from agentbus.hub.identity import authenticate
from agentbus.hub.state import Hub
from tests.helpers import (
    ADMIN,
    SECRET_B,
    ack,
    assert_error,
    bearer,
    bodies,
    join,
    read,
    send,
)

SECRET_C = "secret-c-0123456789abcdefghijklmnopqrstuvwxyz"


@pytest.fixture
async def dev(client: httpx.AsyncClient) -> str:
    return await join(client, "developer")


@pytest.fixture
async def rev(client: httpx.AsyncClient) -> str:
    return await join(client, "reviewer1", secret=SECRET_B)


async def thread_with(client, dev, rev, n: int) -> str:
    """A developer→reviewer thread with n messages from the developer: m1..mn."""
    t = (await send(client, dev, "m1", to="reviewer1"))["thread"]
    for i in range(2, n + 1):
        await send(client, dev, f"m{i}", thread=t)
    return t


def count(hub: Hub, sql: str) -> int:
    return hub.db.conn().execute(sql).fetchone()[0]


# basics


async def test_empty_inbox(client, hub: Hub, dev):
    assert await read(client, dev) == {
        "delivery_id": None,
        "messages": [],
        "has_more": False,
        "timed_out": False,
        "unread_elsewhere": 0,
    }
    assert count(hub, "SELECT count(*) FROM deliveries") == 0


async def test_excludes_own_messages(client, dev, rev):
    t = (await send(client, dev, "from dev", to="reviewer1"))["thread"]
    await send(client, rev, "from rev", thread=t)
    assert bodies(await read(client, dev)) == ["from rev"]
    assert bodies(await read(client, rev)) == ["from dev"]


async def test_message_shape(client, dev, rev):
    r = await send(client, dev, "hi", to="reviewer1", kind="request")
    msg = (await read(client, rev))["messages"][0]
    assert msg == {
        "id": r["message_id"],
        "seq": r["seq"],
        "thread": r["thread"],
        "group": "default",
        "from": "developer",
        "to": "reviewer1",
        "kind": "request",
        "body": "hi",
        "refs": [],
        "created_at": "2026-01-01T00:00:00.000Z",
    }


async def test_oldest_first_limit_and_has_more(client, dev, rev):
    await thread_with(client, dev, rev, 5)
    first = await read(client, rev, limit=2)
    assert bodies(first) == ["m1", "m2"] and first["has_more"] is True
    assert first["delivery_id"].startswith("d_")
    second = await read(client, rev, limit=2)
    assert bodies(second) == ["m3", "m4"] and second["has_more"] is True
    third = await read(client, rev, limit=2)
    assert bodies(third) == ["m5"] and third["has_more"] is False


async def test_oldest_first_across_threads(client, dev, rev):
    t1 = (await send(client, dev, "a1", to="reviewer1"))["thread"]
    t2 = (await send(client, dev, "b1", to="reviewer1"))["thread"]
    await send(client, dev, "a2", thread=t1)
    await send(client, dev, "b2", thread=t2)
    assert bodies(await read(client, rev)) == ["a1", "b1", "a2", "b2"]


async def test_thread_filter(client, dev, rev):
    t1 = (await send(client, dev, "a1", to="reviewer1"))["thread"]
    await send(client, dev, "b1", to="reviewer1")
    assert bodies(await read(client, rev, thread=t1)) == ["a1"]
    assert bodies(await read(client, rev)) == ["b1"]


async def test_thread_filter_scoping(client, dev, rev):
    t = (await send(client, dev, "x", to="reviewer1"))["thread"]
    lead = await join(client, "lead", secret=SECRET_C)
    assert (await read(client, lead, thread=t))["messages"] == []  # not a participant
    other = await join(client, "o", group="other", secret=SECRET_C)
    r = await client.get("/v1/inbox", params={"thread": t}, headers=bearer(other))
    assert_error(r, 404, "thread_not_found")


@pytest.mark.parametrize("limit", [0, 101, -1])
async def test_limit_range(client, dev, limit):
    r = await client.get("/v1/inbox", params={"limit": limit}, headers=bearer(dev))
    assert_error(r, 422, "invalid_limit")


async def test_read_return_event(client, hub: Hub, dev, rev):
    await thread_with(client, dev, rev, 3)
    res = await read(client, rev, limit=2)
    ev = hub.repo.list_events(type="read_return")[-1]
    assert ev["payload"] == {
        "delivery_id": res["delivery_id"],
        "count": 2,
        "waited_ms": 0,
        "has_more": True,
    }


# leases, acks, cancel, expiry


async def test_leased_messages_hidden_until_expiry(client, hub: Hub, clock: FakeClock, dev, rev):
    await thread_with(client, dev, rev, 2)
    first = await read(client, rev)
    assert bodies(first) == ["m1", "m2"]
    assert (await read(client, rev))["messages"] == []
    clock.advance(hub.config.delivery_lease_s - 1)
    assert (await read(client, rev))["messages"] == []
    clock.advance(1)  # lease_expires == now: expired
    again = await read(client, rev)
    assert bodies(again) == ["m1", "m2"]
    assert again["delivery_id"] != first["delivery_id"]


async def test_ack_writes_receipts(client, hub: Hub, clock: FakeClock, dev, rev):
    t = await thread_with(client, dev, rev, 2)
    res = await read(client, rev)
    assert await ack(client, rev, res["delivery_id"]) == {"ok": True, "acked": 2}
    assert count(hub, "SELECT count(*) FROM receipts") == 2
    clock.advance(hub.config.delivery_lease_s + 1)
    assert (await read(client, rev))["messages"] == []  # acked: gone for good
    listed = (await client.get("/v1/threads", headers=bearer(rev))).json()
    assert {x["id"]: x["unread_count"] for x in listed}[t] == 0
    ev = hub.repo.list_events(type="delivery_acked")[-1]
    assert ev["payload"] == {"delivery_id": res["delivery_id"], "count": 2, "late": False}


async def test_ack_is_idempotent(client, hub: Hub, dev, rev):
    await thread_with(client, dev, rev, 1)
    res = await read(client, rev)
    await ack(client, rev, res["delivery_id"])
    assert await ack(client, rev, res["delivery_id"]) == {"ok": True, "acked": 0}
    assert len(hub.repo.list_events(type="delivery_acked")) == 1


async def test_ack_after_expiry_accepted(client, hub: Hub, clock: FakeClock, dev, rev):
    await thread_with(client, dev, rev, 1)
    first = await read(client, rev)
    clock.advance(hub.config.delivery_lease_s + 1)
    second = await read(client, rev)  # redelivered: the accepted duplicate case
    assert bodies(second) == ["m1"]
    assert await ack(client, rev, first["delivery_id"]) == {"ok": True, "acked": 1}
    assert hub.repo.list_events(type="delivery_acked")[-1]["payload"]["late"] is True
    assert await ack(client, rev, second["delivery_id"]) == {"ok": True, "acked": 0}
    clock.advance(hub.config.delivery_lease_s + 1)
    assert (await read(client, rev))["messages"] == []


async def test_late_ack_removes_message_from_inbox(client, hub: Hub, clock: FakeClock, dev, rev):
    await thread_with(client, dev, rev, 1)
    first = await read(client, rev)
    clock.advance(hub.config.delivery_lease_s + 1)
    await ack(client, rev, first["delivery_id"])
    assert (await read(client, rev))["messages"] == []


async def test_cancel_redelivers_immediately(client, hub: Hub, dev, rev):
    await thread_with(client, dev, rev, 2)
    first = await read(client, rev)
    r = await client.post(f"/v1/deliveries/{first['delivery_id']}/cancel", headers=bearer(rev))
    assert r.json() == {"ok": True}
    assert bodies(await read(client, rev)) == ["m1", "m2"]
    ev = hub.repo.list_events(type="delivery_cancelled")[-1]
    assert ev["payload"] == {"delivery_id": first["delivery_id"], "reason": "client"}


async def test_cancel_and_ack_conflicts(client, dev, rev):
    await thread_with(client, dev, rev, 2)
    a = (await read(client, rev, limit=1))["delivery_id"]
    b = (await read(client, rev, limit=1))["delivery_id"]
    await client.post(f"/v1/deliveries/{a}/cancel", headers=bearer(rev))
    r = await client.post(f"/v1/deliveries/{a}/cancel", headers=bearer(rev))
    assert r.json() == {"ok": True}  # cancel is idempotent
    assert_error(
        await client.post(f"/v1/deliveries/{a}/ack", headers=bearer(rev)), 409, "delivery_cancelled"
    )
    await ack(client, rev, b)
    assert_error(
        await client.post(f"/v1/deliveries/{b}/cancel", headers=bearer(rev)), 409, "delivery_acked"
    )


async def test_deliveries_are_session_scoped(client, dev, rev):
    await thread_with(client, dev, rev, 1)
    did = (await read(client, rev))["delivery_id"]
    for path in ("ack", "cancel"):
        r = await client.post(f"/v1/deliveries/{did}/{path}", headers=bearer(dev))
        assert_error(r, 404, "delivery_not_found")
        r = await client.post(f"/v1/deliveries/d_nope/{path}", headers=bearer(rev))
        assert_error(r, 404, "delivery_not_found")


async def test_replaced_session_leases_return_to_new_session(client, dev, rev):
    await thread_with(client, dev, rev, 2)
    await read(client, rev)  # leased to the old session
    rev2 = await join(client, "reviewer1", secret=SECRET_B)  # replaces it; leases cancelled
    assert bodies(await read(client, rev2)) == ["m1", "m2"]
    r = await client.post("/v1/deliveries/d_x/ack", headers=bearer(rev))
    assert_error(r, 401, "session_replaced")


async def test_out_of_order_recovery(client, hub: Hub, clock: FakeClock, dev, rev):
    """Lease A (1-20), lease B (21-40), ack B, let A expire: next read is 1-20."""
    await thread_with(client, dev, rev, 45)
    a = await read(client, rev, limit=20)
    b = await read(client, rev, limit=20)
    assert bodies(a) == [f"m{i}" for i in range(1, 21)]
    assert bodies(b) == [f"m{i}" for i in range(21, 41)]
    await ack(client, rev, b["delivery_id"])
    clock.advance(hub.config.delivery_lease_s + 1)
    again = await read(client, rev, limit=20)
    assert bodies(again) == [f"m{i}" for i in range(1, 21)]
    rest = await read(client, rev, limit=20)
    assert bodies(rest) == [f"m{i}" for i in range(41, 46)]


async def test_joining_thread_surfaces_older_messages_oldest_first(client, dev, rev):
    t = await thread_with(client, dev, rev, 3)
    lead = await join(client, "lead", secret=SECRET_C)
    await client.post(f"/v1/threads/{t}/participants", headers=bearer(lead))
    await send(client, rev, "after join", thread=t)
    assert bodies(await read(client, lead)) == ["m1", "m2", "m3", "after join"]


async def test_leaving_thread_removes_its_messages_from_inbox(client, dev, rev):
    t = await thread_with(client, dev, rev, 2)
    await client.delete(f"/v1/threads/{t}/participants/me", headers=bearer(rev))
    assert (await read(client, rev))["messages"] == []


async def test_late_ack_while_absent_survives_rejoining(client, hub, clock, dev, rev):
    t = await thread_with(client, dev, rev, 2)
    delivery = (await read(client, rev, limit=1))["delivery_id"]
    await client.delete(f"/v1/threads/{t}/participants/me", headers=bearer(rev))
    clock.advance(hub.config.delivery_lease_s)
    assert await ack(client, rev, delivery) == {"ok": True, "acked": 1}

    await client.post(f"/v1/threads/{t}/participants", headers=bearer(rev))
    assert bodies(await read(client, rev, thread=t)) == ["m2"]


# read-only


async def test_read_only_inbox_forbidden(client, hub: Hub, dev):
    ro = await join(client, "auditor", secret=SECRET_C, read_only=True)
    await send(client, dev, "fyi", to="auditor")
    r = await client.get("/v1/inbox", headers=bearer(ro))
    assert_error(r, 403, "read_only_use_history")
    assert count(hub, "SELECT count(*) FROM deliveries") == 0
    h = await client.get("/v1/history", headers=bearer(ro))
    assert [m["body"] for m in h.json()["messages"]] == ["fyi"]


async def test_inbox_forbidden_after_admin_makes_read_only(client, hub: Hub, dev, rev):
    await thread_with(client, dev, rev, 1)
    await client.post(
        "/v1/admin/identities/default/reviewer1/read-only", json={"read_only": True}, headers=ADMIN
    )
    assert_error(await client.get("/v1/inbox", headers=bearer(rev)), 403, "read_only_use_history")


# delivery creation re-verifies the session


async def test_stale_caller_gets_no_delivery(client, hub: Hub, dev, rev):
    await thread_with(client, dev, rev, 1)
    caller = authenticate(hub, rev)
    await join(client, "reviewer1", secret=SECRET_B)  # replaces caller's session
    with pytest.raises(ApiError) as e:
        reading.read_inbox(hub, caller, thread_id=None, limit=20)
    assert e.value.error == "session_replaced"
    assert count(hub, "SELECT count(*) FROM deliveries") == 0


# concurrent reads on one session


async def test_concurrent_reads_never_lease_a_message_twice(client, hub: Hub, dev, rev):
    await thread_with(client, dev, rev, 60)
    caller = authenticate(hub, rev)
    leased: list[int] = []
    per_reader: dict[int, int] = {}
    errors: list[BaseException] = []
    lock = threading.Lock()
    start = threading.Barrier(4)

    def reader(n: int) -> None:
        try:
            start.wait(timeout=10)
            for _ in range(10):
                res = reading.read_inbox(hub, caller, thread_id=None, limit=3)
                with lock:
                    leased.extend(m["seq"] for m in res["messages"])
                    per_reader[n] = per_reader.get(n, 0) + len(res["messages"])
        except BaseException as e:  # surfaced below
            errors.append(e)

    threads = [threading.Thread(target=reader, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not errors, errors
    assert len(leased) == len(set(leased)) == 60
    assert sum(1 for v in per_reader.values() if v) >= 2, per_reader  # they really competed


async def test_concurrent_global_and_filtered_reads_share_only_the_recipient_lease(
    client, hub, dev, rev
):
    thread = await thread_with(client, dev, rev, 2)
    watcher = await join(client, "watcher", secret=SECRET_C)
    response = await client.post(f"/v1/threads/{thread}/participants", headers=bearer(watcher))
    assert response.status_code == 200, response.text
    reviewer, observer = authenticate(hub, rev), authenticate(hub, watcher)
    start = threading.Barrier(3)

    def take_one(caller, scope):
        start.wait(timeout=10)
        return reading.read_inbox(hub, caller, thread_id=scope, limit=1)

    with ThreadPoolExecutor(max_workers=3) as pool:
        global_read = pool.submit(take_one, reviewer, None)
        filtered_read = pool.submit(take_one, reviewer, thread)
        watcher_read = pool.submit(take_one, observer, thread)
        reviewer_messages = bodies(global_read.result(timeout=10)) + bodies(
            filtered_read.result(timeout=10)
        )
        assert sorted(reviewer_messages) == ["m1", "m2"]
        assert bodies(watcher_read.result(timeout=10)) == ["m1"]


# a session made read-only after leasing


async def set_read_only(client: httpx.AsyncClient, name: str, on: bool) -> None:
    r = await client.post(
        f"/v1/admin/identities/default/{name}/read-only", json={"read_only": on}, headers=ADMIN
    )
    assert r.status_code == 200


async def test_session_made_read_only_cannot_ack(client, hub: Hub, clock: FakeClock, dev, rev):
    await thread_with(client, dev, rev, 2)
    did = (await read(client, rev))["delivery_id"]
    await set_read_only(client, "reviewer1", True)
    assert (await client.get("/v1/me", headers=bearer(rev))).json()["read_only"] is True
    r = await client.post(f"/v1/deliveries/{did}/ack", headers=bearer(rev))
    assert_error(r, 403, "read_only")
    assert count(hub, "SELECT count(*) FROM receipts") == 0
    assert count(hub, "SELECT count(*) FROM deliveries WHERE acked_at IS NOT NULL") == 0
    assert hub.repo.list_events(type="delivery_acked") == []
    # nothing was consumed: once writable again, the messages are still there
    await set_read_only(client, "reviewer1", False)
    clock.advance(hub.config.delivery_lease_s + 1)
    assert bodies(await read(client, rev)) == ["m1", "m2"]


async def test_session_tightened_to_read_only_cannot_ack(client, hub: Hub, dev, rev):
    """Same contract via the session flag: a read-only session never acks."""
    await thread_with(client, dev, rev, 1)
    caller = authenticate(hub, rev)
    did = reading.read_inbox(hub, caller, thread_id=None, limit=20)["delivery_id"]
    hub.db.conn().execute("UPDATE sessions SET read_only = 1 WHERE id = ?", (caller.session_id,))
    with pytest.raises(ApiError) as e:
        reading.ack(hub, caller, did)
    assert (e.value.status, e.value.error) == (403, "read_only")
    assert count(hub, "SELECT count(*) FROM receipts") == 0


async def test_session_made_read_only_can_still_cancel(client, hub: Hub, dev, rev):
    await thread_with(client, dev, rev, 1)
    did = (await read(client, rev))["delivery_id"]
    await set_read_only(client, "reviewer1", True)
    r = await client.post(f"/v1/deliveries/{did}/cancel", headers=bearer(rev))
    assert r.json() == {"ok": True}
    await set_read_only(client, "reviewer1", False)
    assert bodies(await read(client, rev)) == ["m1"]  # returned to the inbox immediately


# unread_elsewhere


async def test_unread_elsewhere_counts_other_threads(client, hub: Hub, dev, rev):
    t1 = (await send(client, dev, "a1", to="reviewer1"))["thread"]
    t2 = (await send(client, dev, "b1", to="reviewer1"))["thread"]
    await send(client, dev, "b2", thread=t2)
    r = await read(client, rev, thread=t1)
    assert bodies(r) == ["a1"] and r["unread_elsewhere"] == 2
    assert (await read(client, rev))["unread_elsewhere"] == 0  # unfiltered: nothing "elsewhere"


async def test_unread_elsewhere_excludes_leased_and_acked(client, hub: Hub, dev, rev):
    t1 = (await send(client, dev, "a1", to="reviewer1"))["thread"]
    t2 = (await send(client, dev, "b1", to="reviewer1"))["thread"]
    await send(client, dev, "b2", thread=t2)
    await ack(client, rev, (await read(client, rev, thread=t2, limit=1))["delivery_id"])  # b1
    await read(client, rev, thread=t2)  # b2 leased, not acked
    r = await read(client, rev, thread=t1)
    assert r["unread_elsewhere"] == 0
