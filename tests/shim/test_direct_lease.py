"""Settlement rules shared by both direct delivery transports."""

import asyncio

import httpx
import pytest

from agentbus.shim.client import HubClient
from agentbus.shim.direct import deliver_batch


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("empty", ("inbox",)),
        ("read_during_lease", ("inbox", "cancel")),
        ("switched", ("inbox", "attach")),
        ("ack_error", ("inbox", "attach", "ack", "cancel")),
        ("cancelled", ("inbox", "attach", "cancel")),
        ("success", ("inbox", "attach", "ack")),
    ],
)
async def test_direct_lease_lifecycle(case, expected):
    operations = []

    async def handler(request):
        name = request.url.path.rsplit("/", 1)[-1]
        operations.append(name)
        assert request.headers["Authorization"] == "Bearer test-session"
        if name == "inbox":
            return httpx.Response(200, json={
                "delivery_id": None if case == "empty" else "delivery-1",
                "messages": [] if case == "empty" else [{"id": "sample"}],
            })  # fmt: skip
        if name == "ack" and case == "ack_error":
            return httpx.Response(409, json={"error": "delivery_cancelled"})
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(
        base_url="http://agentbus.test", transport=httpx.MockTransport(handler)
    ) as http:
        hub = HubClient("http://agentbus.test", http=http)
        hub.token = "test-session"

        async def accept(delivery_id, data):
            operations.append("attach")
            assert delivery_id == "delivery-1"
            assert data["messages"] == [{"id": "sample"}]
            if case == "switched":
                hub.token = "new-session"
            if case == "cancelled":
                raise asyncio.CancelledError()

        def available():
            return not (case == "read_during_lease" and operations)

        if case == "cancelled":
            with pytest.raises(asyncio.CancelledError):
                await deliver_batch(hub, "test-session", available, accept)
        else:
            success = await deliver_batch(hub, "test-session", available, accept)
            assert success == (case in {"empty", "success"})
    assert operations == list(expected)
