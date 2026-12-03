"""A stdio MCP server that records its own lifecycle and what the client sends it.

Everything goes to a JSON-lines log (default logs/probe.jsonl beside this file, override with
PROBE_LOG):
process start/exit/signals, a 10s heartbeat, every inbound JSON-RPC message (incl.
notifications/cancelled), every flushed outbound frame, and tool start/cancel/finish.
"""

import atexit
import json
import os
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime
from io import TextIOWrapper
from pathlib import Path

import anyio
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.stdio import stdio_server

LOG = Path(os.environ.get("PROBE_LOG", Path(__file__).parent / "logs" / "probe.jsonl"))
LOG.parent.mkdir(parents=True, exist_ok=True)
PID = os.getpid()
STARTED = time.monotonic()


def log(event: str, **data) -> None:
    rec = {"ts": datetime.now(UTC).isoformat(timespec="milliseconds"), "pid": PID, "event": event}
    rec.update(data)
    with LOG.open("a") as f:
        f.write(json.dumps(rec) + "\n")


def parent_command() -> str:
    try:
        out = subprocess.run(
            ["ps", "-o", "command=", "-p", str(os.getppid())], capture_output=True, text=True
        )
        return out.stdout.strip()[:200]
    except OSError:
        return "?"


class LoggingStdin:
    def __init__(self, inner) -> None:
        self.inner = inner.__aiter__()

    def __aiter__(self):
        return self

    async def __anext__(self) -> str:
        try:
            line = await self.inner.__anext__()
        except StopAsyncIteration:
            log("stdin_eof")
            raise
        try:
            msg = json.loads(line)
            entry = {"id": msg.get("id"), "method": msg.get("method")}
            if msg.get("method") in ("initialize", "notifications/cancelled"):
                entry["params"] = msg.get("params")
            log("recv", **entry)
        except ValueError:
            log("recv_unparsable", line=line[:200])
        return line


class LoggingStdout:
    def __init__(self, inner) -> None:
        self.inner = inner
        self.pending: list[str] = []

    async def write(self, s: str) -> None:
        await self.inner.write(s)
        self.pending.append(s)

    async def flush(self) -> None:
        await self.inner.flush()
        frames, self.pending = self.pending, []
        for f in frames:
            msg = json.loads(f)
            log("sent_flushed", id=msg.get("id"), method=msg.get("method"), error="error" in msg)


server = MCPServer("probe")
calls = 0


@server.tool()
async def probe_info() -> dict:
    """Report this probe process's pid, uptime and call count. Harmless; call when asked."""
    global calls
    calls += 1
    info = {"pid": PID, "uptime_s": round(time.monotonic() - STARTED, 1), "calls": calls}
    log("tool_probe_info", **info)
    return info


@server.tool()
async def probe_sleep(seconds: int, ctx: Context) -> dict:
    """Sleep for `seconds` and then return. Used to test client tool timeouts. Call when asked."""
    global calls
    calls += 1
    rid = ctx.request_id
    t0 = time.monotonic()
    log("tool_sleep_start", request_id=rid, seconds=seconds)
    try:
        await anyio.sleep(seconds)
    except anyio.get_cancelled_exc_class():
        log("tool_sleep_cancelled", request_id=rid, elapsed_s=round(time.monotonic() - t0, 1))
        raise
    log("tool_sleep_done", request_id=rid, elapsed_s=round(time.monotonic() - t0, 1))
    return {"slept_s": seconds, "pid": PID}


async def heartbeat() -> None:
    while True:
        await anyio.sleep(10)
        log("alive", uptime_s=round(time.monotonic() - STARTED, 1))


async def main() -> None:
    stdin = LoggingStdin(anyio.wrap_file(TextIOWrapper(sys.stdin.buffer, encoding="utf-8")))
    stdout = LoggingStdout(anyio.wrap_file(TextIOWrapper(sys.stdout.buffer, encoding="utf-8")))
    low = server._lowlevel_server
    async with stdio_server(stdin=stdin, stdout=stdout) as (r, w):  # type: ignore[arg-type]
        async with anyio.create_task_group() as tg:
            tg.start_soon(heartbeat)
            await low.run(r, w, low.create_initialization_options())
            tg.cancel_scope.cancel()


def on_signal(signum, _frame) -> None:
    log("signal", signal=signal.Signals(signum).name)
    sys.exit(128 + signum)


if __name__ == "__main__":
    for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(s, on_signal)
    atexit.register(lambda: log("exit", uptime_s=round(time.monotonic() - STARTED, 1)))
    log(
        "start",
        ppid=os.getppid(),
        parent=parent_command(),
        cwd=os.getcwd(),
        mcp_tool_timeout=os.environ.get("MCP_TOOL_TIMEOUT"),
    )
    anyio.run(main)
