"""HubClient error-body handling."""

import httpx
import pytest

from agentbus.shim.client import HubClient, HubError


@pytest.mark.parametrize(
    "content,error,detail",
    [
        (b"[]", "http_error", "[]"),
        (b"null", "http_error", "null"),
        (b'"bad gateway"', "http_error", '"bad gateway"'),
        (b"<html>bad gateway</html>", "http_error", "<html>bad gateway</html>"),
        (b'{"error": "nope", "detail": "x"}', "nope", "x"),
        (b"{}", "error", None),
    ],
)
async def test_error_bodies_become_hub_error(content, error, detail):
    transport = httpx.MockTransport(lambda req: httpx.Response(502, content=content))
    client = HubClient(
        "http://hub", http=httpx.AsyncClient(base_url="http://hub", transport=transport)
    )
    with pytest.raises(HubError) as ei:
        await client.request("GET", "/x")
    assert (ei.value.status, ei.value.error, ei.value.detail) == (502, error, detail)


async def test_long_error_body_is_bounded():
    transport = httpx.MockTransport(
        lambda req: httpx.Response(502, content=b'"' + b"a" * 1000 + b'"')
    )
    client = HubClient(
        "http://hub", http=httpx.AsyncClient(base_url="http://hub", transport=transport)
    )
    with pytest.raises(HubError) as ei:
        await client.request("GET", "/x")
    assert len(ei.value.detail) == 200


@pytest.mark.parametrize("status", [200, 201])
async def test_non_json_success_body_becomes_hub_error(status):
    """Found by the scenario-4 critique: a 2xx with a non-JSON body (e.g. a proxy page) used to
    raise ValueError, which nothing upstream expected."""
    transport = httpx.MockTransport(
        lambda req: httpx.Response(status, content=b"<html>maintenance</html>")
    )
    client = HubClient(
        "http://hub", http=httpx.AsyncClient(base_url="http://hub", transport=transport)
    )
    with pytest.raises(HubError) as ei:
        await client.request("GET", "/x")
    assert (ei.value.status, ei.value.error) == (status, "bad_response")
    with pytest.raises(HubError):
        await client.put_blob(b"x", "text/plain", None)


async def test_heartbeat_survives_bad_responses():
    import asyncio

    from agentbus.shim.config import ShimConfig
    from agentbus.shim.server import Shim

    transport = httpx.MockTransport(lambda req: httpx.Response(200, content=b"<html/>"))
    hub = HubClient(
        "http://hub", http=httpx.AsyncClient(base_url="http://hub", transport=transport)
    )
    hub.token = "t"
    shim = Shim(ShimConfig(secret="s" * 40, heartbeat_s=0.01), hub=hub)
    shim._start_heartbeat()
    await asyncio.sleep(0.1)
    assert not shim._heartbeat.done()  # still heartbeating
    shim._heartbeat.cancel()


async def test_busy_503_is_retried_only_where_retries_apply():
    """The hub answers 503 `busy` when its database is locked; send/ack retry it."""
    import httpx

    from agentbus.shim.client import HubClient, HubError

    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] <= 2:
            return httpx.Response(503, json={"error": "busy", "detail": None})
        return httpx.Response(200, json={"message_id": "m_1", "thread": "t_1"})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://hub")
    hub = HubClient("http://hub", http=http, retry_delays=(0.01, 0.01, 0.01))
    assert (await hub.send({"body": "x", "to": "y"}, idempotency_key="k"))["thread"] == "t_1"
    assert calls["n"] == 3
    calls["n"] = 0
    with pytest.raises(HubError) as e:  # no retries for calls that don't retry
        await hub.request("GET", "/v1/me")
    assert e.value.status == 503 and calls["n"] == 1


def test_shim_error_wording_for_restarts_and_bare_5xx():
    """`hub_restarting` only for the hub's explicit 503; a bare 5xx (proxy page,
    uvicorn's plain 500) is reported as an unreachable hub, not as a restart."""
    from agentbus.shim.client import HubError
    from agentbus.shim.config import ShimConfig
    from agentbus.shim.server import Shim

    shim = Shim(ShimConfig(secret="s" * 40))
    msg = str(shim._tool_error(HubError(503, "hub_restarting", "x")))
    assert msg == "hub_restarting: the hub is restarting; read again in a few seconds"
    msg = str(shim._tool_error(HubError(502, "http_error", "<html>Bad Gateway</html>")))
    assert msg.startswith("hub_unreachable: the hub didn't answer properly (HTTP 502)")
    assert "restarting" not in msg
    assert str(shim._tool_error(HubError(404, "http_error", "nope"))).startswith("http_error")


async def test_read_is_not_retried_on_hub_restarting():
    import httpx

    from agentbus.shim.client import HubClient, HubError

    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(503, json={"error": "hub_restarting", "detail": None})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://hub")
    hub = HubClient("http://hub", http=http, retry_delays=(0.01, 0.01, 0.01))
    with pytest.raises(HubError) as e:
        await hub.inbox(thread=None, limit=20, wait=True, timeout_s=30)
    assert e.value.error == "hub_restarting" and calls["n"] == 1
