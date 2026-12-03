"""Can an MCP server (our Python SDK) wake an idle Claude Code session?

A stdio MCP server that declares the Claude Code channel capability
(`experimental: {"claude/channel": {}}`) and turns every HTTP POST to 127.0.0.1:$WAKE_PORT
(default 8799) into a `notifications/claude/channel` event:

    curl -d "wake up: you have 2 new bus messages" localhost:8799

Everything is logged as JSON lines to $WAKE_LOG (default logs/wake.jsonl beside this file): the
handshake (incl. negotiated protocol), every notification sent, and tool calls, so we can
see whether the session woke and reacted.
"""

import asyncio
import json
import os
import sys
import time
from datetime import UTC, datetime
from io import TextIOWrapper
from pathlib import Path

import anyio
import mcp_types
from mcp.server.mcpserver import MCPServer
from mcp.server.stdio import stdio_server
from mcp.shared.message import SessionMessage

LOG = Path(os.environ.get("WAKE_LOG", Path(__file__).parent / "logs" / "wake.jsonl"))
LOG.parent.mkdir(parents=True, exist_ok=True)
PORT = int(os.environ.get("WAKE_PORT", "8799"))
# Claude Code doesn't register channels on protocol 2026-07-28. With this set, the probe answers
# `server/discover` with "method not found" so the client falls back to the classic `initialize`.
FORCE_LEGACY = os.environ.get("WAKE_FORCE_LEGACY") == "1"
STARTED = time.monotonic()
wakes: list[dict] = []


def log(event: str, **data) -> None:
    rec = {"ts": datetime.now(UTC).isoformat(timespec="milliseconds"), "pid": os.getpid()}
    rec |= {"event": event, **data}
    with LOG.open("a") as f:
        f.write(json.dumps(rec) + "\n")


server = MCPServer(
    "wakeprobe",
    instructions=(
        'Wake-up events arrive as <channel source="wakeprobe" n="...">. Each one means: new '
        "messages may be waiting for you. When you receive one, call the `probe_ack` tool with "
        "the event's n, then tell the user in one line what the event said."
    ),
)


@server.tool()
async def probe_ack(n: int) -> dict:
    """Acknowledge wake-up event number n (records that the model reacted to it)."""
    log("tool_probe_ack", n=n, after_s=round(time.monotonic() - STARTED, 1))
    return {"acked": n, "wakes_sent": len(wakes)}


class LoggingStdin:
    def __init__(self, inner, out) -> None:
        self.inner = inner.__aiter__()
        self.out = out

    def __aiter__(self):
        return self

    async def __anext__(self) -> str:
        while True:
            line = await self.inner.__anext__()
            try:
                msg = json.loads(line)
            except ValueError:
                return line
            entry = {"id": msg.get("id"), "method": msg.get("method")}
            if msg.get("method") in ("initialize", "server/discover"):
                entry["params"] = msg.get("params")
            log("recv", **entry)
            if FORCE_LEGACY and msg.get("method") == "server/discover" and "id" in msg:
                err = {"code": -32601, "message": "Method not found"}
                reply = {"jsonrpc": "2.0", "id": msg["id"], "error": err}
                await self.out.write(json.dumps(reply) + "\n")
                await self.out.flush()
                log("refused_discover", id=msg["id"])
                continue
            return line


class LoggingStdout:
    def __init__(self, inner) -> None:
        self.inner = inner

    async def write(self, s: str) -> None:
        await self.inner.write(s)
        try:
            msg = json.loads(s)
            result = msg.get("result") or {}
            if isinstance(result, dict) and (
                "capabilities" in result or "protocolVersion" in result
            ):
                log("handshake_reply", protocol=result.get("protocolVersion"),
                    capabilities=result.get("capabilities"))  # fmt: skip
        except ValueError:
            pass

    async def flush(self) -> None:
        await self.inner.flush()


async def http_wakes(write_stream) -> None:
    """Minimal HTTP: every POST body becomes a channel notification."""

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await reader.readuntil(b"\r\n\r\n")
        length = 0
        for line in head.split(b"\r\n"):
            if line.lower().startswith(b"content-length:"):
                length = int(line.split(b":", 1)[1])
        body = (await reader.readexactly(length)).decode("utf-8", "replace") if length else ""
        n = len(wakes) + 1
        note = mcp_types.JSONRPCNotification(
            jsonrpc="2.0",
            method="notifications/claude/channel",
            params={"content": body or "wake", "meta": {"n": str(n)}},
        )
        await write_stream.send(SessionMessage(note))
        wakes.append({"n": n, "body": body})
        log("wake_sent", n=n, body=body[:200])
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\n\r\nok\n")
        await writer.drain()
        writer.close()

    try:
        srv = await asyncio.start_server(handle, "127.0.0.1", PORT)
    except OSError as e:  # e.g. a health check while a session holds the port: keep MCP alive
        log("http_unavailable", port=PORT, error=str(e))
        return
    log("http_listening", port=PORT)
    async with srv:
        await srv.serve_forever()


async def main() -> None:
    stdout = LoggingStdout(anyio.wrap_file(TextIOWrapper(sys.stdout.buffer, encoding="utf-8")))
    stdin = LoggingStdin(
        anyio.wrap_file(TextIOWrapper(sys.stdin.buffer, encoding="utf-8")), stdout.inner
    )
    low = server._lowlevel_server
    opts = low.create_initialization_options(experimental_capabilities={"claude/channel": {}})
    async with stdio_server(stdin=stdin, stdout=stdout) as (r, w):  # type: ignore[arg-type]
        async with anyio.create_task_group() as tg:
            tg.start_soon(http_wakes, w)
            await low.run(r, w, opts)
            tg.cancel_scope.cancel()


if __name__ == "__main__":
    log("start", argv=sys.argv, ppid=os.getppid(), force_legacy=FORCE_LEGACY)
    try:
        anyio.run(main)
    finally:
        log("exit", uptime_s=round(time.monotonic() - STARTED, 1))
