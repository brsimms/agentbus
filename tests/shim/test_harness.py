"""The in-process transport models separate client and server task lifetimes."""

import asyncio
import contextlib
import threading

import anyio
import httpx
import pytest

from tests.shim.harness import FlakyTransport


async def test_cancelled_client_does_not_abandon_an_asgi_worker():
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    finished = threading.Event()

    def authenticate():
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        finished.set()

    async def app(scope, receive, send):
        await anyio.to_thread.run_sync(authenticate)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    transport = FlakyTransport(httpx.ASGITransport(app=app))
    async with httpx.AsyncClient(transport=transport, base_url="http://hub") as client:
        request = asyncio.create_task(client.get("/"))
        try:
            await asyncio.wait_for(started.wait(), 3)
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request

            draining = asyncio.create_task(client.aclose())
            await asyncio.sleep(0)
            assert not draining.done()
            assert not finished.is_set()
        finally:
            release.set()
            with contextlib.suppress(asyncio.CancelledError):
                await request
        await asyncio.wait_for(draining, 3)
        assert finished.is_set()
