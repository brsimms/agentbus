"""The sweeper: heartbeat_lapse once per transition, presence events, delivery_expired."""

import asyncio

import pytest

from agentbus.clock import FakeClock
from agentbus.hub.state import Hub
from agentbus.hub.sweeper import sweep_once
from tests.helpers import ADMIN, SECRET_B, ack, bearer, join, read, send

SECRET_C = "secret-c-0123456789abcdefghijklmnopqrstuvwxyz"


@pytest.fixture
async def presence(hub: Hub):
    """Collects live-stream presence events."""
    sub = hub.broker.subscribe(None)
    seen: list[tuple[str, bool]] = []

    async def drain() -> list[tuple[str, bool]]:
        await asyncio.sleep(0.02)
        while not sub.queue.empty():
            event, data = sub.queue.get_nowait()
            if event == "presence":
                seen.append((data["name"], data["active"]))
        out = list(seen)
        seen.clear()
        return out

    yield drain
    hub.broker.unsubscribe(sub)


def lapses(hub: Hub) -> list[str]:
    names = dict(hub.db.conn().execute("SELECT id, name FROM identities").fetchall())
    return [names[e["identity_id"]] for e in hub.repo.list_events(type="heartbeat_lapse")]


async def test_join_and_end_publish_presence_immediately(client, hub: Hub, presence):
    await presence()  # discard anything from startup
    dev = await join(client, "developer")
    assert await presence() == [("developer", True)]
    await join(client, "developer")  # resume: still active, no change
    assert await presence() == []
    dev = await join(client, "developer")
    await client.post("/v1/sessions/end", headers=bearer(dev))
    assert await presence() == [("developer", False)]
    assert lapses(hub) == []  # an explicit end is not a heartbeat lapse


async def test_heartbeat_lapse_recorded_once_per_transition(
    client, hub: Hub, clock: FakeClock, presence
):
    observer = await join(client, "observer")
    await join(client, "worker", secret=SECRET_B)
    sweep_once(hub)
    await presence()
    clock.advance(hub.config.liveness_grace_s + 1)
    await client.post("/v1/heartbeat", headers=bearer(observer))  # observer stays alive
    sweep_once(hub)
    assert lapses(hub) == ["worker"]
    assert await presence() == [("worker", False)]
    sweep_once(hub)  # no second event for the same lapse
    assert lapses(hub) == ["worker"] and await presence() == []

    worker = await join(client, "worker", secret=SECRET_B)  # comes back: presence via join
    assert await presence() == [("worker", True)]
    clock.advance(hub.config.liveness_grace_s + 1)
    await client.post("/v1/heartbeat", headers=bearer(observer))
    sweep_once(hub)
    assert lapses(hub) == ["worker", "worker"]  # a second, separate transition
    await client.post("/v1/heartbeat", headers=bearer(worker))  # heartbeat resumes
    sweep_once(hub)
    assert await presence() == [("worker", False), ("worker", True)]


async def test_humans_never_lapse(client, hub: Hub, clock: FakeClock):
    dev = await join(client, "developer")
    await client.post(
        "/v1/admin/messages",
        json={"as": {"group": "default", "name": "human"}, "body": "hi", "to": "developer"},
        headers=ADMIN,
    )
    sweep_once(hub)
    clock.advance(hub.config.liveness_grace_s + 1)
    sweep_once(hub)
    assert "human" not in lapses(hub)
    del dev


async def test_delivery_expired_reported_once(client, hub: Hub, clock: FakeClock):
    dev = await join(client, "developer")
    rev = await join(client, "reviewer1", secret=SECRET_B)
    lead = await join(client, "lead", secret=SECRET_C)
    t = (await send(client, dev, "m1", to="reviewer1"))["thread"]
    await client.post(f"/v1/threads/{t}/participants", headers=bearer(lead))
    expiring = await read(client, rev)  # will expire
    acked = await read(client, lead)
    await ack(client, lead, acked["delivery_id"])
    sweep_once(hub)
    assert hub.repo.list_events(type="delivery_expired") == []  # still leased
    clock.advance(hub.config.delivery_lease_s + 1)
    sweep_once(hub)
    sweep_once(hub)
    events = hub.repo.list_events(type="delivery_expired")
    assert [e["payload"] for e in events] == [{"delivery_id": expiring["delivery_id"], "count": 1}]


async def test_cancelled_delivery_not_reported_as_expired(client, hub: Hub, clock: FakeClock):
    dev = await join(client, "developer")
    rev = await join(client, "reviewer1", secret=SECRET_B)
    await send(client, dev, "m1", to="reviewer1")
    d = await read(client, rev)
    await client.post(f"/v1/deliveries/{d['delivery_id']}/cancel", headers=bearer(rev))
    clock.advance(hub.config.delivery_lease_s + 1)
    sweep_once(hub)
    assert hub.repo.list_events(type="delivery_expired") == []


async def test_first_sweep_after_restart_is_silent(config, clock: FakeClock):
    """A fresh hub adopts the current presence state without inventing transitions."""
    import httpx

    from agentbus.hub.app import create_app

    app = create_app(config, clock)
    async with app.router.lifespan_context(app):
        hub = app.state.hub
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://hub"
        ) as c:
            await join(c, "worker")
        clock.advance(hub.config.liveness_grace_s + 1)
    app2 = create_app(config, clock)  # "restart": the worker lapsed while the hub was down
    async with app2.router.lifespan_context(app2):
        hub2 = app2.state.hub
        await asyncio.sleep(0.05)  # the lifespan's first sweep runs on startup
        sweep_once(hub2)
        assert lapses(hub2) == []


def test_sweep_interval_config():
    from agentbus.hub.config import HubConfig

    c = HubConfig.from_env({"ADMIN_TOKEN": "x", "SWEEP_INTERVAL_S": "5"})
    assert c.sweep_interval_s == 5


# stale snapshots vs. explicit ends (both interleavings)


async def test_sweep_snapshot_cannot_overwrite_newer_session_end(client, hub: Hub, presence):
    """Sweep reads 'worker active' and pauses; meanwhile the worker's session is ended and its
    refresh runs (on another thread). The end must win, and it is not a heartbeat lapse."""
    import threading

    from agentbus.hub.identity import authenticate, end_own_session

    await join(client, "observer")
    worker = await join(client, "worker", secret=SECRET_B)
    sweep_once(hub)
    await presence()
    paused, resume = threading.Event(), threading.Event()
    real_current = hub.presence._current

    def snapshot_then_pause(h, only=None):
        snap = real_current(h, only)
        if only is None and not paused.is_set():
            paused.set()
            resume.wait(5)
        return snap

    hub.presence._current = snapshot_then_pause
    sweeper = threading.Thread(target=sweep_once, args=(hub,))
    sweeper.start()
    assert paused.wait(5)  # the sweep holds a snapshot in which the worker is active
    ender = threading.Thread(target=end_own_session, args=(hub, authenticate(hub, worker)))
    ender.start()  # commits the end; its refresh must wait for the sweep
    await asyncio.sleep(0.1)
    resume.set()
    sweeper.join(5)
    ender.join(5)
    hub.presence._current = real_current
    assert "worker" not in [a["name"] for a in hub.repo.list_agents(
        hub.repo.get_group("default").id) if a["active"]]  # fmt: skip
    assert (await presence())[-1] == ("worker", False)  # the last word is "inactive"
    sweep_once(hub)
    assert lapses(hub) == []  # an explicit end, never a lapse


async def test_explicit_end_seen_by_sweep_before_its_callback(client, hub: Hub, presence):
    """The end commits, the sweep runs before the end's refresh callback: still not a lapse."""
    await join(client, "observer")
    worker = await join(client, "worker", secret=SECRET_B)
    sweep_once(hub)
    await presence()
    with hub.db.transaction() as c:  # the end, with its callback "not yet run"
        c.execute(
            "UPDATE sessions SET ended_at = 'x', end_reason = 'ended' WHERE token_hash = ?",
            (__import__("agentbus.proof", fromlist=["sha256_hex"]).sha256_hex(worker),),
        )
    sweep_once(hub)
    assert await presence() == [("worker", False)]
    assert lapses(hub) == []
    wid = hub.db.conn().execute("SELECT id FROM identities WHERE name = 'worker'").fetchone()[0]
    hub.presence.refresh(hub, [wid])  # the late callback changes nothing
    assert await presence() == []


async def test_shutdown_waits_for_in_flight_sweep(config, clock: FakeClock, monkeypatch):
    """The database must stay open until a running sweep finishes, and no
    sweep may start once shutdown has begun."""
    import dataclasses
    import threading

    import agentbus.hub.app as app_module
    from agentbus.hub.app import create_app

    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    errors: list[BaseException] = []
    calls = {"n": 0}

    def slow_sweep(hub: Hub) -> None:
        calls["n"] += 1
        if calls["n"] < 2:
            return  # the startup sweep
        started.set()
        release.wait(5)
        try:
            hub.db.conn().execute("SELECT count(*) FROM events").fetchone()  # still open?
        except BaseException as e:
            errors.append(e)
        finished.set()

    monkeypatch.setattr(app_module, "sweep_once", slow_sweep)
    app = create_app(dataclasses.replace(config, sweep_interval_s=0.05), clock)
    ctx = app.router.lifespan_context(app)
    await ctx.__aenter__()
    assert await asyncio.to_thread(started.wait, 5)  # a sweep is now in flight
    exiting = asyncio.create_task(ctx.__aexit__(None, None, None))
    await asyncio.sleep(0.2)
    assert not exiting.done()  # shutdown waits for the sweep
    release.set()
    await asyncio.wait_for(exiting, 5)
    assert finished.is_set() and errors == []  # the sweep finished on an open database
    assert calls["n"] == 2  # and no new sweep started after shutdown began


async def test_end_then_fresh_rejoin_during_sweep_is_not_a_lapse(client, hub: Hub, presence):
    """An explicit end, then a rejoin that commits after the sweep's snapshot
    (its refresh blocked on the tracker lock), must not be recorded as a heartbeat lapse."""
    import threading

    from agentbus.proof import sha256_hex

    await join(client, "observer")
    worker = await join(client, "worker", secret=SECRET_B)
    sweep_once(hub)
    await presence()
    with hub.db.transaction() as c:  # explicit end, callback not yet run
        c.execute(
            "UPDATE sessions SET ended_at = 'x', end_reason = 'ended' WHERE token_hash = ?",
            (sha256_hex(worker),),
        )
    paused, resume = threading.Event(), threading.Event()
    real_current = hub.presence._current

    def snapshot_then_pause(h, only=None):
        snap = real_current(h, only)
        if only is None and not paused.is_set():
            paused.set()
            resume.wait(5)
        return snap

    hub.presence._current = snapshot_then_pause
    sweeper = threading.Thread(target=sweep_once, args=(hub,))
    sweeper.start()
    assert await asyncio.to_thread(paused.wait, 5)  # snapshot: worker inactive
    rejoin = asyncio.create_task(join(client, "worker", secret=SECRET_B))
    sessions = "SELECT count(*) FROM sessions WHERE ended_at IS NULL"
    for _ in range(100):  # the rejoin commits; its refresh then waits for the tracker lock
        if hub.db.conn().execute(sessions).fetchone()[0] == 2:
            break
        await asyncio.sleep(0.02)
    resume.set()
    await asyncio.to_thread(sweeper.join, 5)
    await asyncio.wait_for(rejoin, 5)
    hub.presence._current = real_current
    assert lapses(hub) == []
    assert (await presence())[-1] == ("worker", True)


def test_sweeper_checkpoints_the_wal_hourly(hub, clock, monkeypatch):
    """Keep the on-disk shape tidy for backups; a busy checkpoint is harmless."""
    from agentbus.hub import sweeper

    calls = []
    monkeypatch.setattr(hub.db, "checkpoint", lambda: calls.append(1) or False)
    sweeper.sweep_once(hub)
    sweeper.sweep_once(hub)  # within the hour: no second checkpoint
    assert len(calls) == 1
    clock.advance(sweeper.CHECKPOINT_EVERY_S)
    sweeper.sweep_once(hub)
    assert len(calls) == 2
