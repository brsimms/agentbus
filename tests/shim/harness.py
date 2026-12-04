"""Drive in-process shims over raw JSON-RPC against an in-process hub.

The shim's stdout is a `ControlledStdout` whose write/flush can be blocked or made to fail, so
tests can check exactly when acks happen relative to the flush.
"""

import asyncio
import contextlib
import json
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

import anyio
import httpx
import mcp_types

from agentbus.hub.state import Hub
from agentbus.shim.client import HubClient
from agentbus.shim.config import ShimConfig
from agentbus.shim.server import Shim

SECRETS = {
    "laptop": "laptop-secret-0123456789abcdefghijklmnop",
    "container": "container-secret-0123456789abcdefghijklm",
}


class LineSource:
    """stdin replacement."""

    def __init__(self) -> None:
        self.queue: asyncio.Queue[str | None] = asyncio.Queue()

    def __aiter__(self):
        return self

    async def __anext__(self) -> str:
        line = await self.queue.get()
        if line is None:
            raise StopAsyncIteration
        return line

    def send(self, msg: dict) -> None:
        self.queue.put_nowait(json.dumps(msg) + "\n")

    def close(self) -> None:
        self.queue.put_nowait(None)


class ControlledStdout:
    """stdout replacement whose write/flush can be blocked or made to fail."""

    def __init__(self) -> None:
        self.write_gate = asyncio.Event()
        self.flush_gate = asyncio.Event()
        self.write_gate.set()
        self.flush_gate.set()
        self.fail_write = False
        self.fail_flush = False
        self._unflushed: list[dict] = []
        self.written: list[dict] = []
        self.flushed: list[dict] = []

    async def write(self, s: str) -> None:
        await self.write_gate.wait()
        if self.fail_write:
            raise OSError("write failed")
        frame = json.loads(s)
        self._unflushed.append(frame)
        self.written.append(frame)

    async def flush(self) -> None:
        await self.flush_gate.wait()
        if self.fail_flush:
            raise OSError("flush failed")
        frames, self._unflushed = self._unflushed, []
        self.flushed.extend(frames)


class ToolFailed(Exception):
    pass


@dataclass
class Driver:
    """One shim plus a minimal JSON-RPC client for it."""

    shim: Shim
    stdin: LineSource = field(default_factory=LineSource)
    stdout: ControlledStdout = field(default_factory=ControlledStdout)
    task: asyncio.Task | None = None
    next_id: int = 1

    async def start(self) -> None:
        self.task = asyncio.create_task(self.shim.serve(self.stdin, self.stdout))
        self.stdin.send(
            {
                "jsonrpc": "2.0",
                "id": 0,
                "method": "initialize",
                "params": {
                    "protocolVersion": mcp_types.LATEST_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "0"},
                },
            }
        )
        await self.response(0)
        self.stdin.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def start_call(self, tool: str, **args: Any) -> int:
        rid = self.next_id
        self.next_id += 1
        self.stdin.send(
            {
                "jsonrpc": "2.0",
                "id": rid,
                "method": "tools/call",
                "params": {"name": tool, "arguments": args},
            }
        )
        return rid

    def cancel(self, rid: int) -> None:
        self.stdin.send(
            {
                "jsonrpc": "2.0",
                "method": "notifications/cancelled",
                "params": {"requestId": rid, "reason": "test"},
            }
        )

    async def response(self, rid: int, timeout: float = 5, flushed: bool = True) -> dict:
        frames = (lambda: self.stdout.flushed) if flushed else (lambda: self.stdout.written)
        deadline = time.monotonic() + timeout
        while True:
            for f in frames():
                if f.get("id") == rid:
                    return f
            if self.task is not None and self.task.done():
                self.task.result()  # surface a crash
            assert time.monotonic() < deadline, f"no response for request {rid}"
            await asyncio.sleep(0.005)

    async def result(self, rid: int, timeout: float = 5) -> dict:
        frame = await self.response(rid, timeout)
        result = frame["result"]
        if result.get("isError"):
            raise ToolFailed(result["content"][0]["text"])
        return result

    async def call(self, tool: str, timeout: float = 5, **args: Any) -> dict:
        """Call a tool; return its structured content (raises ToolFailed on a tool error)."""
        result = await self.result(self.start_call(tool, **args), timeout)
        return result["structuredContent"]

    async def stop(self) -> None:
        if self.task is None:
            return
        self.stdout.write_gate.set()
        self.stdout.flush_gate.set()
        self.shim.request_shutdown()
        self.stdin.close()
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await asyncio.wait_for(self.task, 5)


class FlakyTransport(httpx.AsyncBaseTransport):
    """Wraps a transport; a predicate can drop requests (raise ConnectError) or count them."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self.inner = inner
        self.drop: Callable[[httpx.Request], bool] = lambda req: False
        self.requests: list[httpx.Request] = []
        self._active: set[asyncio.Task[httpx.Response | None]] = set()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.drop(request):
            raise httpx.ConnectError("dropped by test", request=request)
        scope = anyio.CancelScope()

        async def serve_request() -> httpx.Response | None:
            with scope:
                return await self.inner.handle_async_request(request)
            return None

        server = asyncio.create_task(serve_request())
        self._active.add(server)
        try:
            # A client cancellation must let AnyIO finish any synchronous server work.
            response = await asyncio.shield(server)
        except asyncio.CancelledError:
            scope.cancel()
            raise
        else:
            assert response is not None
            return response
        finally:
            if server.done():
                self._active.discard(server)

    async def aclose(self) -> None:
        await asyncio.gather(*self._active, return_exceptions=True)
        self._active.clear()
        await self.inner.aclose()


@contextlib.asynccontextmanager
async def shims(hub: Hub, app: Any, *specs: dict[str, Any]) -> AsyncIterator[list[Driver]]:
    """Start one in-process shim per spec: {secret: 'laptop', **ShimConfig overrides}."""
    drivers = []
    async with contextlib.AsyncExitStack() as stack:
        try:
            for spec in specs:
                spec = dict(spec)
                secret = SECRETS[spec.pop("secret", "laptop")]
                transport = FlakyTransport(httpx.ASGITransport(app=app))
                http = await stack.enter_async_context(
                    httpx.AsyncClient(transport=transport, base_url="http://hub", timeout=30)
                )
                client = HubClient("http://hub", http=http, retry_delays=(0.01, 0.01, 0.01))
                shim = Shim(ShimConfig(secret=secret, url="http://hub", **spec), hub=client)
                shim.transport = transport  # type: ignore[attr-defined]
                d = Driver(shim)
                drivers.append(d)
                await d.start()
            yield drivers
        finally:
            for d in drivers:
                await d.stop()
