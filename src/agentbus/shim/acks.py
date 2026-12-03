"""Ack-after-flush.

A delivery is acked only after the JSON-RPC response frame for the `read` request that carried
it has been written AND flushed to stdout. `AckingStdout` wraps the stream the MCP stdio
transport writes to: when `flush()` returns, every frame written since the previous flush is on
the wire, and any frame whose id belongs to a pending `read` releases that delivery for acking.
(Verified against mcp 2.2 in tools/client-probes/test_stdio_flush.py.)
"""

import asyncio
import json
import logging
from typing import Any

from agentbus.shim.client import HubClient, HubError, HubUnavailable

log = logging.getLogger("agentbus.shim")


class AckTracker:
    def __init__(self) -> None:
        self._pending: dict[str, str] = {}  # JSON-RPC request id (as str) -> delivery id
        # (delivery id, delivered?) for frames that have left the process
        self._ready: asyncio.Queue[tuple[str, bool]] = asyncio.Queue()
        self.acked: list[str] = []  # for tests and logs
        self.cancelled: list[str] = []

    def register(
        self, request_id: Any, delivery_id: str, warn_after_s: float | None = None
    ) -> None:
        self._pending[str(request_id)] = delivery_id
        if warn_after_s is not None:
            # The frame carrying a delivery should be flushed (handing it to the ack worker) or
            # the delivery cancelled within its lease. If neither happened, the flush path is
            # broken (e.g. an SDK change in how frames are written): say so, with the id,
            # instead of failing silently into redelivery. A failed ack after the flush
            # is logged separately by the ack worker.
            loop = asyncio.get_running_loop()
            loop.call_later(warn_after_s, self._warn_if_unsettled, str(request_id), delivery_id)

    def _warn_if_unsettled(self, request_id: str, delivery_id: str) -> None:
        if self._pending.get(request_id) == delivery_id:
            log.warning(
                "delivery's frame neither flushed nor cancelled within its lease; it will be "
                "redelivered",
                extra={"delivery_id": delivery_id, "request_id": request_id},
            )

    def forget(self, request_id: Any) -> str | None:
        return self._pending.pop(str(request_id), None)

    def has_pending(self) -> bool:
        return bool(self._pending)

    def unflushed(self) -> list[str]:
        return list(self._pending.values())

    def request_cancelled(self, request_id: Any) -> None:
        """The client cancelled a request. If its frame has not been flushed yet (e.g. stdout
        is blocked), the client will discard it: cancel the delivery instead of acking it."""
        delivery_id = self._pending.pop(str(request_id), None)
        if delivery_id is not None:
            self._ready.put_nowait((delivery_id, False))

    def frame_flushed(self, frame_id: Any, delivered: bool) -> None:
        """`delivered` is False when the frame was an error rather than the read's result."""
        delivery_id = self._pending.pop(str(frame_id), None)
        if delivery_id is not None:
            self._ready.put_nowait((delivery_id, delivered))

    async def worker(self, hub: HubClient) -> None:
        while True:
            delivery_id, delivered = await self._ready.get()
            await self._settle(hub, delivery_id, delivered)

    async def drain(self, hub: HubClient, timeout: float) -> None:
        """Settle everything already flushed (shutdown path)."""
        while not self._ready.empty():
            delivery_id, delivered = self._ready.get_nowait()
            await self._settle(hub, delivery_id, delivered, timeout=timeout)

    async def _settle(
        self, hub: HubClient, delivery_id: str, delivered: bool, timeout: float | None = None
    ) -> None:
        try:
            if delivered:
                await hub.ack(delivery_id, timeout=timeout)
                self.acked.append(delivery_id)
            else:
                await hub.cancel(delivery_id, timeout=timeout)
                self.cancelled.append(delivery_id)
        except (HubError, HubUnavailable) as e:
            # The lease will expire and the messages will be redelivered (a duplicate, not loss).
            log.warning("ack/cancel failed", extra={"delivery_id": delivery_id, "err": str(e)})


class AckingStdout:
    """Wraps the transport's stdout. Interface: `async write(str)`, `async flush()`."""

    def __init__(self, inner: Any, tracker: AckTracker) -> None:
        self.inner = inner
        self.tracker = tracker
        self._unflushed: list[str] = []

    async def write(self, data: str) -> None:
        await self.inner.write(data)
        self._unflushed.append(data)

    async def flush(self) -> None:
        await self.inner.flush()
        frames, self._unflushed = self._unflushed, []
        if not self.tracker.has_pending():
            return
        for frame in frames:
            try:
                msg = json.loads(frame)
            except ValueError:
                continue
            if msg.get("id") is None:
                continue
            result = msg.get("result")
            delivered = isinstance(result, dict) and not result.get("isError", False)
            self.tracker.frame_flushed(msg["id"], delivered)


class CancelWatchingStdin:
    """Wraps the transport's stdin to see `notifications/cancelled` as soon as it arrives.

    The SDK only applies a cancellation while the handler runs; once the handler has returned,
    a late cancel is ignored there even though the response frame may still be waiting to be
    flushed. Watching the input closes that window (see `AckTracker.request_cancelled`).
    """

    def __init__(self, inner: Any, tracker: AckTracker) -> None:
        self.inner = inner.__aiter__()
        self.tracker = tracker

    def __aiter__(self) -> "CancelWatchingStdin":
        return self

    async def __anext__(self) -> str:
        line = await self.inner.__anext__()
        if "notifications/cancelled" in line:
            try:
                msg = json.loads(line)
            except ValueError:
                return line
            if msg.get("method") == "notifications/cancelled":
                request_id = (msg.get("params") or {}).get("requestId")
                if request_id is not None:
                    self.tracker.request_cancelled(request_id)
        return line
