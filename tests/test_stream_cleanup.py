"""Streams must not leak pending asyncio tasks when the client goes away (the hub
once logged "Task was destroyed but it is pending!" after browser tabs closed)."""

import asyncio
import gc
import logging

import pytest

from agentbus.hub.identity import authenticate
from agentbus.hub.routes.stream import _events
from agentbus.hub.state import Hub
from tests.helpers import SECRET_B, join


async def _consume(gen, started: asyncio.Event):
    async for frame in gen:
        if frame.startswith("event: hello"):
            started.set()


@pytest.mark.parametrize("kind", ["admin", "agent"])
async def test_disconnect_leaves_no_pending_tasks(client, hub: Hub, caplog, kind):
    caplog.set_level(logging.ERROR, logger="asyncio")
    caller = None
    if kind == "agent":
        await join(client, "developer")
        caller = authenticate(hub, await join(client, "reviewer1", secret=SECRET_B))
    before = len(asyncio.all_tasks())
    for _ in range(5):  # several tabs opening and closing
        started = asyncio.Event()
        gen = _events(hub, caller.group_id if caller else None, {}, caller)
        task = asyncio.create_task(_consume(gen, started))
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.sleep(0.05)  # now parked waiting for an event
        task.cancel()  # what Starlette does when the client disconnects
        with pytest.raises(asyncio.CancelledError):
            await task
        await gen.aclose()
    for _ in range(3):
        await asyncio.sleep(0.01)
        gc.collect()
    leaked = [t for t in asyncio.all_tasks() if "Queue.get" in repr(t) or "Event.wait" in repr(t)]
    assert leaked == []
    assert len(asyncio.all_tasks()) <= before
    assert not [r for r in caplog.records if "Task was destroyed" in r.getMessage()]
    assert hub.broker.subscriber_count() == 0
