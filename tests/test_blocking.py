"""Blocking reads, wakeups, timeouts, session end during a wait, the atomic
delivery check, and concurrent blocking reads on one session."""

import asyncio
import threading
import time

import httpx
import pytest

from agentbus.hub import identity, reading
from agentbus.hub.errors import ApiError
from agentbus.hub.identity import authenticate
from agentbus.hub.state import Hub
from tests.helpers import SECRET_B, assert_error, bearer, join, read, send

SECRET_C = "secret-c-0123456789abcdefghijklmnopqrstuvwxyz"


@pytest.fixture
async def dev(client: httpx.AsyncClient) -> str:
    return await join(client, "developer")


@pytest.fixture
async def rev(client: httpx.AsyncClient) -> str:
    return await join(client, "reviewer1", secret=SECRET_B)


def wait_read(client: httpx.AsyncClient, token: str, timeout_s: float = 10, **params):
    """Start a blocking read as a task."""
    return asyncio.create_task(
        client.get(
            "/v1/inbox",
            params={"wait": "true", "timeout_s": timeout_s, **params},
            headers=bearer(token),
        )
    )


async def until(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition not reached"
        await asyncio.sleep(0.01)


async def waiting(hub: Hub, n: int = 1) -> None:
    """Wait until n blocking readers are registered and parked."""
    await until(lambda: hub.notifier.waiter_count() == n)
    await asyncio.sleep(0.05)


def deliveries_for_session(hub: Hub, session_id: str) -> int:
    return (
        hub.db.conn()
        .execute("SELECT count(*) FROM deliveries WHERE session_id = ?", (session_id,))
        .fetchone()[0]
    )


def event_types(hub: Hub, prefix: str = "read_") -> list[str]:
    return [e["type"] for e in hub.repo.list_events() if e["type"].startswith(prefix)]


# basics


async def test_returns_immediately_when_inbox_nonempty(client, hub: Hub, dev, rev):
    await send(client, dev, "already here", to="reviewer1")
    t0 = time.monotonic()
    r = await wait_read(client, rev)
    assert time.monotonic() - t0 < 1
    assert [m["body"] for m in r.json()["messages"]] == ["already here"]
    assert r.json()["timed_out"] is False
    assert event_types(hub) == ["read_start", "read_return"]
    assert hub.notifier.waiter_count() == 0


async def test_wakes_on_insert_from_another_session(client, hub: Hub, dev, rev):
    task = wait_read(client, rev)
    await waiting(hub)
    assert not task.done()
    t0 = time.monotonic()
    await send(client, dev, "wake up", to="reviewer1")
    r = await asyncio.wait_for(task, 2)
    assert time.monotonic() - t0 < 1  # woken by notification, not the 5s fallback poll
    assert [m["body"] for m in r.json()["messages"]] == ["wake up"]
    ret = hub.repo.list_events(type="read_return")[-1]["payload"]
    assert ret["waited_ms"] >= 40 and ret["count"] == 1
    assert hub.notifier.waiter_count() == 0


async def test_timeout(client, hub: Hub, dev, rev):
    t0 = time.monotonic()
    r = await wait_read(client, rev, timeout_s=1)
    elapsed = time.monotonic() - t0
    assert 1 <= elapsed < 2
    assert r.json() == {
        "delivery_id": None,
        "messages": [],
        "has_more": False,
        "timed_out": True,
        "unread_elsewhere": 0,
    }
    assert event_types(hub) == ["read_start", "read_timeout"]
    assert hub.repo.list_events(type="read_timeout")[0]["payload"]["waited_ms"] >= 1000
    assert hub.notifier.waiter_count() == 0


async def test_timeout_clamped_up_to_one_second(client, hub: Hub, rev):
    t0 = time.monotonic()
    r = await wait_read(client, rev, timeout_s=0)
    assert r.json()["timed_out"] is True and time.monotonic() - t0 >= 1
    assert hub.repo.list_events(type="read_start")[0]["payload"]["timeout_s"] == 1


async def test_timeout_above_cap_rejected(client, hub: Hub, rev):
    cap = hub.config.read_hard_cap_s
    assert_error(await wait_read(client, rev, timeout_s=cap + 1), 422, "timeout_too_long")
    assert hub.notifier.waiter_count() == 0
    at_cap = wait_read(client, rev, timeout_s=cap)  # exactly the cap is allowed
    await waiting(hub)
    at_cap.cancel()  # abandoning the request also cleans up its waiter
    await until(lambda: hub.notifier.waiter_count() == 0)


async def test_own_messages_do_not_wake(client, hub: Hub, dev, rev):
    t = (await send(client, rev, "mine", to="developer"))["thread"]
    task = wait_read(client, rev, timeout_s=1)
    await waiting(hub)
    await send(client, rev, "also mine", thread=t)
    r = await task
    assert r.json()["timed_out"] is True


async def test_thread_scoped_wait(client, hub: Hub, dev, rev):
    t1 = (await send(client, dev, "a", to="reviewer1"))["thread"]
    await read(client, rev)  # lease "a" so the thread is empty for the wait
    task = wait_read(client, rev, thread=t1)
    await waiting(hub)
    await send(client, dev, "other thread", to="reviewer1")
    await asyncio.sleep(0.2)
    assert not task.done()
    await send(client, dev, "this thread", thread=t1)
    r = await asyncio.wait_for(task, 2)
    assert [m["body"] for m in r.json()["messages"]] == ["this thread"]


async def test_read_only_wait_forbidden(client, hub: Hub, dev):
    ro = await join(client, "auditor", secret=SECRET_C, read_only=True)
    r = await wait_read(client, ro)
    assert_error(r, 403, "read_only_use_history")
    assert hub.notifier.waiter_count() == 0


async def test_fallback_poll_finds_unnotified_messages(hub_client_with):
    """A message that bypasses notification is still found by the fallback recompute."""
    async with hub_client_with(read_poll_fallback_s=0.2) as (c, hub):
        dev = await join(c, "developer")
        rev = await join(c, "reviewer1", secret=SECRET_B)
        t = (await send(c, dev, "first", to="reviewer1"))["thread"]
        await read(c, rev)
        task = wait_read(c, rev)
        await waiting(hub)
        listeners, hub.message_listeners[:] = list(hub.message_listeners), []
        await send(c, dev, "silent", thread=t)  # no notification fired
        hub.message_listeners[:] = listeners
        r = await asyncio.wait_for(task, 2)
        assert [m["body"] for m in r.json()["messages"]] == ["silent"]


# session ends while waiting


async def test_replacement_during_wait(client, hub: Hub, dev, rev):
    s1 = authenticate(hub, rev).session_id
    task = wait_read(client, rev)
    await waiting(hub)
    t0 = time.monotonic()
    rev2 = await join(client, "reviewer1", secret=SECRET_B)  # S2 replaces S1
    r = await asyncio.wait_for(task, 2)
    assert time.monotonic() - t0 < 1  # promptly, not at the fallback poll
    assert_error(r, 401, "session_replaced")
    await send(client, dev, "after replacement", to="reviewer1")
    assert deliveries_for_session(hub, s1) == 0
    got = await read(client, rev2)
    assert [m["body"] for m in got["messages"]] == ["after replacement"]


@pytest.mark.parametrize("how", ["revoke", "end", "retire", "release"])
async def test_other_session_ends_during_wait(client, hub: Hub, dev, rev, how):
    s1 = authenticate(hub, rev).session_id
    task = wait_read(client, rev)
    await waiting(hub)
    if how == "revoke":
        identity.revoke_session(hub, s1)
    elif how == "end":
        await client.post("/v1/sessions/end", headers=bearer(rev))
    elif how == "retire":
        identity.retire(hub, "default", "reviewer1")
    else:
        identity.release(hub, "default", "reviewer1")
    r = await asyncio.wait_for(task, 2)
    assert_error(r, 401, "session_ended")
    assert deliveries_for_session(hub, s1) == 0


async def test_atomic_check_session_ended_between_wake_and_lease(client, hub: Hub, dev, rev):
    """Force the session to end after the read wakes but before it leases."""
    s1 = authenticate(hub, rev).session_id
    fired = []

    def end_session_now() -> None:
        if not fired:
            fired.append(True)
            identity.revoke_session(hub, s1)

    hub.after_wake_hook = end_session_now
    task = wait_read(client, rev)
    await waiting(hub)
    await send(client, dev, "racing", to="reviewer1")
    r = await asyncio.wait_for(task, 2)
    assert fired
    assert_error(r, 401, "session_ended")
    assert deliveries_for_session(hub, s1) == 0
    hub.after_wake_hook = None
    rev2 = await join(client, "reviewer1", secret=SECRET_B)
    assert [m["body"] for m in (await read(client, rev2))["messages"]] == ["racing"]


async def test_disconnected_client_leases_nothing(client, hub: Hub, dev, rev):
    caller = authenticate(hub, rev)
    disconnected = False

    async def is_disconnected() -> bool:
        return disconnected

    task = asyncio.create_task(
        reading.read_blocking(
            hub, caller, thread_id=None, limit=20, timeout_s=10, is_disconnected=is_disconnected
        )
    )
    await waiting(hub)
    disconnected = True
    await send(client, dev, "nobody listening", to="reviewer1")
    assert await asyncio.wait_for(task, 2) is None
    assert deliveries_for_session(hub, caller.session_id) == 0
    assert hub.notifier.waiter_count() == 0


# concurrent blocking reads on one session


async def test_concurrent_blocking_reads_share_messages_without_duplicates(
    client, hub: Hub, dev, rev
):
    a = wait_read(client, rev)
    b = wait_read(client, rev)
    await waiting(hub, 2)
    t = (await send(client, dev, "one", to="reviewer1"))["thread"]
    done, pending = await asyncio.wait({a, b}, timeout=2, return_when=asyncio.FIRST_COMPLETED)
    assert len(done) == 1 and len(pending) == 1
    await asyncio.sleep(0.2)
    assert not next(iter(pending)).done()  # the loser went back to waiting
    first = next(iter(done)).result().json()
    assert [m["body"] for m in first["messages"]] == ["one"]

    await send(client, dev, "two", thread=t)
    second = (await asyncio.wait_for(next(iter(pending)), 2)).json()
    assert [m["body"] for m in second["messages"]] == ["two"]
    assert hub.notifier.waiter_count() == 0


async def test_many_waiters_many_identities(client, hub: Hub, dev):
    tokens = {f"w{i}": await join(client, f"w{i}", secret=SECRET_B) for i in range(5)}
    tasks = {name: wait_read(client, tok) for name, tok in tokens.items()}
    await waiting(hub, 5)
    await send(client, dev, "all hands", to="*")
    results = await asyncio.wait_for(asyncio.gather(*tasks.values()), 3)
    assert all([m["body"] for m in r.json()["messages"]] == ["all hands"] for r in results)


# session expiry during a wait


async def test_session_expiring_during_wait_gets_no_delivery(client, hub: Hub, clock, dev, rev):
    """Reviewer's repro: wait, advance past expiry, send into the thread -> 401, no lease."""
    t = (await send(client, dev, "first", to="reviewer1"))["thread"]
    await read(client, rev)  # lease it so the wait parks
    s1 = authenticate(hub, rev).session_id
    task = wait_read(client, rev)
    await waiting(hub)
    clock.advance(hub.config.session_expiry_s + 1)
    dev = await join(client, "developer")  # the sender needs a fresh session too
    await send(client, dev, "after expiry", thread=t)
    r = await asyncio.wait_for(task, 2)
    body = assert_error(r, 401, "session_ended")
    assert body["detail"] == {"reason": "expired"}
    assert (
        hub.db.conn()
        .execute(
            "SELECT count(*) FROM deliveries WHERE session_id = ? AND cancelled_at IS NULL",
            (s1,),
        )
        .fetchone()[0]
        == 0
    )
    # the expiry is recorded, not just reported
    assert hub.repo.get_session(hub.db.conn(), s1).end_reason == "expired"
    assert hub.repo.list_events(type="session_ended")[-1]["payload"] == {"reason": "expired"}
    # and the message waits for the identity's next session
    rev2 = await join(client, "reviewer1", secret=SECRET_B)
    assert [m["body"] for m in (await read(client, rev2))["messages"]][-1] == "after expiry"


async def test_expiry_wakes_other_waiters_on_the_session(client, hub: Hub, clock, dev, rev):
    t = (await send(client, dev, "first", to="reviewer1"))["thread"]
    await read(client, rev)
    a = wait_read(client, rev, thread=t)
    b = wait_read(client, rev)
    await waiting(hub, 2)
    clock.advance(hub.config.session_expiry_s + 1)
    dev = await join(client, "developer")
    await send(client, dev, "after expiry", thread=t)  # wakes both; the first ends the session
    for r in await asyncio.wait_for(asyncio.gather(a, b), 2):
        assert_error(r, 401, "session_ended")


async def test_nonblocking_read_with_stale_expired_caller(client, hub: Hub, clock, dev, rev):
    await send(client, dev, "x", to="reviewer1")
    caller = authenticate(hub, rev)
    clock.advance(hub.config.session_expiry_s + 1)
    with pytest.raises(ApiError) as e:
        reading.read_inbox(hub, caller, thread_id=None, limit=20)
    assert (e.value.error, e.value.detail) == ("session_ended", {"reason": "expired"})
    assert hub.repo.get_session(hub.db.conn(), caller.session_id).end_reason == "expired"
    assert hub.db.conn().execute("SELECT count(*) FROM deliveries").fetchone()[0] == 0


async def test_mutation_with_stale_expired_caller(client, hub: Hub, clock, dev, rev):
    from agentbus.hub import messaging

    t = (await send(client, dev, "x", to="reviewer1"))["thread"]
    caller = authenticate(hub, rev)
    clock.advance(hub.config.session_expiry_s + 1)
    with pytest.raises(ApiError) as e:
        messaging.send(hub, caller, messaging.SendRequest(body="late", thread=t), None)
    assert (e.value.error, e.value.detail) == ("session_ended", {"reason": "expired"})
    assert hub.db.conn().execute("SELECT count(*) FROM messages").fetchone()[0] == 1


async def test_filtered_wait_reports_unread_elsewhere_on_timeout(client, hub: Hub, dev, rev):
    t1 = (await send(client, dev, "a1", to="reviewer1"))["thread"]
    await read(client, rev, thread=t1)
    await send(client, dev, "elsewhere", to="reviewer1")  # new thread, not t1
    r = await wait_read(client, rev, timeout_s=1, thread=t1)
    assert r.json()["timed_out"] is True and r.json()["unread_elsewhere"] == 1


async def test_shutdown_answers_waiting_reads_with_hub_restarting(client, hub: Hub, dev, rev):
    """Blocked reads answer 503 `hub_restarting` when shutdown begins, and lease
    nothing, instead of being cancelled into a bare 500 later."""
    task = wait_read(client, rev, timeout_s=30)
    await waiting(hub)
    hub.begin_shutdown()
    r = await asyncio.wait_for(task, 5)
    assert_error(r, 503, "hub_restarting")
    assert r.headers["retry-after"] == "1"
    await send(client, dev, "arrives during shutdown", to="reviewer1")
    r = await client.get("/v1/inbox", params={"wait": "true", "timeout_s": 5}, headers=bearer(rev))
    assert_error(r, 503, "hub_restarting")  # a new wait during shutdown leases nothing either
    assert hub.db.conn().execute("SELECT count(*) FROM deliveries").fetchone()[0] == 0


async def test_a_read_already_past_the_shutdown_check_still_leases_nothing(
    client, hub: Hub, dev, rev
):
    """Shutdown begins while a woken read is between its loop check
    and leasing. The check in the leasing transaction itself still refuses."""
    task = wait_read(client, rev, timeout_s=30)
    await waiting(hub)
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def hold() -> None:  # runs in a worker thread after the wake, before leasing
        loop.call_soon_threadsafe(entered.set)
        release.wait(5)

    hub.after_wake_hook = hold
    await send(client, dev, "racing shutdown", to="reviewer1")
    await asyncio.wait_for(entered.wait(), 5)
    hub.begin_shutdown()
    release.set()
    r = await asyncio.wait_for(task, 5)
    assert_error(r, 503, "hub_restarting")
    assert hub.db.conn().execute("SELECT count(*) FROM deliveries").fetchone()[0] == 0


# laptop sleep


async def test_a_wait_ends_when_the_wall_clock_passes_its_deadline(hub_client_with, clock):
    """The monotonic clock can stop while the machine sleeps, so the deadline also follows the
    wall clock: otherwise a wait outlives the client's patience by the length of the sleep."""
    async with hub_client_with(read_poll_fallback_s=0.05) as (client, hub):
        dev = await join(client, "developer")
        task = wait_read(client, dev, timeout_s=30)
        await waiting(hub)
        clock.advance(31)  # as after waking up
        r = await asyncio.wait_for(task, 3)
        assert r.status_code == 200 and r.json()["timed_out"] is True


async def test_a_wall_clock_set_back_does_not_extend_a_wait(hub_client_with, clock):
    async with hub_client_with(read_poll_fallback_s=0.05) as (client, hub):
        dev = await join(client, "developer")
        task = wait_read(client, dev, timeout_s=1)
        await waiting(hub)
        clock.advance(-3600)
        r = await asyncio.wait_for(task, 4)
        assert r.json()["timed_out"] is True
