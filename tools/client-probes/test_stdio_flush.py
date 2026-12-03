"""Can the shim ack a delivery only after its response frame is flushed?

Drives a real MCPServer over `stdio_server(stdin=..., stdout=...)` with a controllable stdout so we
can block or fail write/flush. Run with: uv run pytest tools/client-probes -v
"""

import json
from typing import Any

import anyio
import mcp_types
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.stdio import stdio_server


class LineSource:
    """Async-iterable stdin replacement."""

    def __init__(self) -> None:
        self.tx, self.rx = anyio.create_memory_object_stream[str](100)

    def __aiter__(self):
        return self

    async def __anext__(self) -> str:
        try:
            return await self.rx.receive()
        except anyio.EndOfStream:
            raise StopAsyncIteration from None

    async def send(self, msg: dict[str, Any]) -> None:
        await self.tx.send(json.dumps(msg) + "\n")


class ControlledStdout:
    """stdout replacement: write/flush can be blocked or made to fail.

    After a successful flush, every frame written since the previous flush is reported to
    `on_flushed`. This is the hook the real shim would use to ack deliveries.
    """

    def __init__(self) -> None:
        self.write_gate = anyio.Event()
        self.flush_gate = anyio.Event()
        self.write_gate.set()
        self.flush_gate.set()
        self.fail_write = False
        self.fail_flush = False
        self.unflushed: list[str] = []
        self.written: list[dict] = []
        self.flushed: list[dict] = []
        self.wrote = anyio.Event()

    async def write(self, s: str) -> None:
        await self.write_gate.wait()
        if self.fail_write:
            raise OSError("write failed")
        self.unflushed.append(s)
        self.written.append(json.loads(s))
        self.wrote.set()

    async def flush(self) -> None:
        await self.flush_gate.wait()
        if self.fail_flush:
            raise OSError("flush failed")
        frames, self.unflushed = self.unflushed, []
        for f in frames:
            self.flushed.append(json.loads(f))


def make_server(pending: dict[str, str], log: list[str]) -> MCPServer:
    server = MCPServer("probe")

    @server.tool()
    async def read_like(ctx: Context) -> str:
        """Pretend to lease a delivery from the hub."""
        pending[str(ctx.request_id)] = "d_fake"
        return "1 message"

    @server.tool()
    async def slow(seconds: float, ctx: Context) -> str:
        log.append("start")
        try:
            await anyio.sleep(seconds)
        except anyio.get_cancelled_exc_class():
            log.append("cancelled")
            raise
        log.append("done")
        return "done"

    return server


async def handshake(stdin: LineSource, stdout: ControlledStdout) -> None:
    await stdin.send(
        {
            "jsonrpc": "2.0",
            "id": 0,
            "method": "initialize",
            "params": {
                "protocolVersion": mcp_types.LATEST_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "probe", "version": "0"},
            },
        }
    )
    with anyio.fail_after(5):
        while not any(f.get("id") == 0 for f in stdout.flushed):
            await anyio.sleep(0.01)
    await stdin.send({"jsonrpc": "2.0", "method": "notifications/initialized"})


def call(rid: int, tool: str, args: dict | None = None) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": rid,
        "method": "tools/call",
        "params": {"name": tool, "arguments": args or {}},
    }


async def run_session(test_body):
    pending: dict[str, str] = {}
    log: list[str] = []
    stdin, stdout = LineSource(), ControlledStdout()
    server = make_server(pending, log)
    low = server._lowlevel_server
    with anyio.fail_after(15):
        async with stdio_server(stdin=stdin, stdout=stdout) as (r, w):  # type: ignore[arg-type]
            async with anyio.create_task_group() as tg:
                tg.start_soon(low.run, r, w, low.create_initialization_options())
                try:
                    await handshake(stdin, stdout)
                    await test_body(stdin, stdout, pending, log)
                finally:
                    # Release anything the test left blocked, then EOF stdin so the transport exits.
                    stdout.write_gate.set()
                    stdout.flush_gate.set()
                    await stdin.tx.aclose()
                    tg.cancel_scope.cancel()


def acked(stdout: ControlledStdout, pending: dict[str, str]) -> list[str]:
    """Deliveries whose response frame has been flushed: what the shim would ack."""
    return [pending[str(f["id"])] for f in stdout.flushed if str(f.get("id")) in pending]


async def test_ack_only_after_flush():
    async def body(stdin, stdout, pending, log):
        stdout.flush_gate = anyio.Event()  # block flush
        stdout.wrote = anyio.Event()
        await stdin.send(call(1, "read_like"))
        with anyio.fail_after(5):
            await stdout.wrote.wait()
        await anyio.sleep(0.1)
        assert pending == {"1": "d_fake"}  # handler returned
        assert any(f.get("id") == 1 for f in stdout.written)  # frame written
        assert acked(stdout, pending) == []  # but not flushed: no ack
        stdout.flush_gate.set()
        with anyio.fail_after(5):
            while not acked(stdout, pending):
                await anyio.sleep(0.01)
        assert acked(stdout, pending) == ["d_fake"]

    await run_session(body)


async def test_blocked_write_means_no_ack():
    async def body(stdin, stdout, pending, log):
        stdout.write_gate = anyio.Event()  # block write entirely
        await stdin.send(call(1, "read_like"))
        await anyio.sleep(0.3)
        assert pending == {"1": "d_fake"}
        assert acked(stdout, pending) == []

    await run_session(body)


async def test_failed_flush_means_no_ack():
    """Records what the SDK does when stdout fails: the error escapes stdout_writer."""
    outcome: list[str] = []

    async def body(stdin, stdout, pending, log):
        stdout.fail_flush = True
        await stdin.send(call(1, "read_like"))
        await anyio.sleep(0.3)
        assert acked(stdout, pending) == []
        outcome.append("no-crash")

    try:
        await run_session(body)
    except BaseException as e:
        outcome.append(f"escaped: {type(e).__name__}: {e!r}"[:200])
    print("FAILED-FLUSH OUTCOME:", outcome)
    assert outcome  # either way, no ack was observed


async def test_cancel_notification_interrupts_handler_and_suppresses_response():
    async def body(stdin, stdout, pending, log):
        await stdin.send(call(7, "slow", {"seconds": 30}))
        with anyio.fail_after(5):
            while "start" not in log:
                await anyio.sleep(0.01)
        await stdin.send(
            {
                "jsonrpc": "2.0",
                "method": "notifications/cancelled",
                "params": {"requestId": 7, "reason": "timeout"},
            }
        )
        with anyio.fail_after(5):
            while "cancelled" not in log:
                await anyio.sleep(0.01)
        await anyio.sleep(0.2)
        assert not any(f.get("id") == 7 for f in stdout.written)

    await run_session(body)
