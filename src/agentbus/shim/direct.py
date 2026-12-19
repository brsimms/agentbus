"""Direct inbox delivery with confirmation before the hub settles the lease."""

import asyncio
import contextlib
import json
import logging
import os
import stat
from collections.abc import Awaitable, Callable
from pathlib import Path

from websockets.asyncio.client import ClientConnection, unix_connect
from websockets.exceptions import WebSocketException

from agentbus import __version__
from agentbus.shim.client import HubClient, HubError, HubUnavailable

log = logging.getLogger("agentbus.shim")

HANDOFF_TIMEOUT_S = 2.0
TOOL_NAME = "agentbus_inbox"


class DirectUnavailable(Exception):
    """The client can't confirm this delivery."""


def private_socket(path: Path) -> bool:
    try:
        parent = path.parent.stat()
        socket = path.stat()
    except OSError:
        return False
    uid = os.getuid()
    return (
        parent.st_uid == uid
        and not parent.st_mode & 0o077
        and stat.S_ISSOCK(socket.st_mode)
        and socket.st_uid == uid
    )


class AppServer:
    def __init__(self, wire: ClientConnection) -> None:
        self.wire = wire
        self.request_id = 0

    async def receive(self) -> dict:
        frame = json.loads(await self.wire.recv())
        if not isinstance(frame, dict):
            raise DirectUnavailable("invalid RPC frame")
        return frame

    async def request(
        self, method: str, params: dict, receipt: Callable[[dict], None] | None = None
    ):
        self.request_id += 1
        await self.wire.send(
            json.dumps({"id": self.request_id, "method": method, "params": params})
        )
        while True:
            frame = await self.receive()
            if "id" not in frame and receipt is not None:
                receipt(frame)
            if frame.get("id") == self.request_id and "method" not in frame:
                result = frame.get("result")
                if "error" in frame or not isinstance(result, dict):
                    raise DirectUnavailable(f"{method} refused")
                return result

    async def prepare(self, thread_id: str) -> bool:
        await self.request("initialize", {"clientInfo": {
            "name": "agentbus", "title": "AgentBus", "version": __version__,
        }})  # fmt: skip
        await self.wire.send('{"method":"initialized","params":{}}')
        result = await self.request("thread/read", {"threadId": thread_id, "includeTurns": False})
        if not _idle(result, thread_id):
            return False
        # Subscribe the bridge to events without fetching the conversation history.
        result = await self.request("thread/resume", {"threadId": thread_id, "excludeTurns": True})
        return _idle(result, thread_id)

    async def attach(self, thread_id: str, output: str) -> None:
        attached: set[str] = set()

        def receipt(frame: dict) -> None:
            if frame.get("method") != "item/completed":
                return
            params = frame.get("params")
            if not isinstance(params, dict) or params.get("threadId") != thread_id:
                return
            item = params.get("item")
            turn = params.get("turnId")
            if (
                isinstance(turn, str)
                and isinstance(item, dict)
                and item.get("type") == "functionCallOutput"
                and item.get("name") == TOOL_NAME
                and item.get("output") == output
            ):
                attached.add(turn)

        start = await self.request("turn/start", {
            "threadId": thread_id, "input": [],
            "toolOutput": {"name": TOOL_NAME, "output": output, "retain": True},
        }, receipt)  # fmt: skip
        turn = start.get("turn")
        turn_id = turn.get("id") if isinstance(turn, dict) else None
        if not turn_id or not isinstance(turn_id, str):
            raise DirectUnavailable("turn ID missing")
        while turn_id not in attached:
            receipt(await self.receive())


def _idle(result: dict, thread_id: str) -> bool:
    thread = result.get("thread")
    if not isinstance(thread, dict) or thread.get("id") != thread_id:
        raise DirectUnavailable("unexpected thread")
    status = thread.get("status")
    return isinstance(status, dict) and status.get("type") == "idle"


async def deliver_codex(
    hub: HubClient,
    socket_path: Path,
    thread_id: str,
    token: str,
    available: Callable[[], bool],
    compact_batch: Callable[[dict], dict],
) -> bool:
    try:
        if not private_socket(socket_path):
            return False
        async with (
            asyncio.timeout(HANDOFF_TIMEOUT_S),
            unix_connect(
                socket_path,
                close_timeout=0.1,
                max_size=4 * 1024 * 1024,
            ) as socket,
        ):
            app = AppServer(socket)
            if not await app.prepare(thread_id):
                return False

            async def send(_lease: str, response: dict) -> None:
                await app.attach(thread_id, encode_batch(compact_batch(response)))

            return await deliver_batch(hub, token, available, send)
    except (DirectUnavailable, OSError, ValueError, WebSocketException) as e:
        report_unavailable(e)
        return False


def encode_batch(batch: dict) -> str:
    return json.dumps(batch, ensure_ascii=False, separators=(",", ":"))


def report_unavailable(e: Exception) -> None:
    # Client errors and tool frames may contain message text.
    log.info("push: direct delivery unavailable", extra={"reason": type(e).__name__})


async def deliver_batch(
    hub: HubClient,
    token: str,
    available: Callable[[], bool],
    send: Callable[[str, dict], Awaitable[None]],
) -> bool:
    """Return True for a confirmed batch or when a concurrent read drained the inbox."""
    if not available():
        return False
    lease = None
    try:
        response = await hub.inbox(thread=None, limit=20, wait=False, timeout_s=0)
        lease = response.get("delivery_id")
        if not response["messages"]:
            return True
        if not lease or not available():
            return False
        await send(lease, response)
        if hub.token != token:
            return False
        await hub.ack(lease, timeout=HANDOFF_TIMEOUT_S)
        lease = None
        return True
    except (
        DirectUnavailable,
        OSError,
        ValueError,
        WebSocketException,
        HubError,
        HubUnavailable,
    ) as e:
        report_unavailable(e)
        return False
    finally:
        if lease and hub.token == token:
            with contextlib.suppress(HubError, HubUnavailable):
                await hub.cancel(lease, timeout=HANDOFF_TIMEOUT_S)
