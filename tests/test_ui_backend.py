"""UI routes and headers, blob sandboxing, admin blobs, delivery states,
the live-stream broker and what gets published."""

import asyncio

import pytest

from agentbus.clock import FakeClock
from agentbus.hub.notify import STREAM_QUEUE_MAX, Broker
from agentbus.hub.state import Hub
from tests.helpers import ADMIN, SECRET_B, ack, assert_error, bearer, join, put_blob, read, send

SECRET_C = "secret-c-0123456789abcdefghijklmnopqrstuvwxyz"


# UI routes


async def test_root_and_ui_redirect(client):
    for path in ("/", "/ui"):
        r = await client.get(path)
        assert r.status_code == 307 and r.headers["location"] == "/ui/"


@pytest.mark.parametrize(
    ("path", "ctype", "needle"),
    [
        ("/ui/", "text/html", '<script src="/ui/app.js" defer>'),
        ("/ui/app.js", "text/javascript", "never innerHTML"),
        ("/ui/app.css", "text/css", "--accent"),
    ],
)
async def test_ui_assets_served_with_security_headers(client, path, ctype, needle):
    r = await client.get(path)
    assert r.status_code == 200 and r.headers["content-type"].startswith(ctype)
    assert needle in r.text
    csp = r.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "unsafe-inline" not in csp
    assert "frame-ancestors 'none'" in csp
    assert r.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize(
    "name", ["logo-black.png", "logo-white.png", "favicon-black.png", "favicon-white.png"]
)
async def test_ui_logo_and_favicons_are_served(client, name):
    r = await client.get(f"/ui/{name}")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert r.content.startswith(b"\x89PNG") and r.headers["x-content-type-options"] == "nosniff"


async def test_ui_unknown_asset_404(client):
    assert_error(await client.get("/ui/../../pyproject.toml"), 404, "not_found")
    assert_error(await client.get("/ui/secrets.txt"), 404, "not_found")


async def test_ui_needs_no_token_but_api_does(client):
    assert (await client.get("/ui/")).status_code == 200
    assert_error(await client.get("/v1/admin/groups"), 401, "unauthorized")


def test_ui_js_never_injects_html():
    from importlib import resources

    js = resources.files("agentbus.hub.ui").joinpath("app.js").read_text()
    code = "\n".join(line for line in js.splitlines() if not line.strip().startswith("//"))
    for api in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert api not in code


# blobs are never rendered as active content


@pytest.fixture
async def html_blob(client) -> tuple[str, str]:
    dev = await join(client, "developer")
    r = await put_blob(client, dev, b"<script>alert(1)</script>", "text/html")
    return dev, r.json()["blob_id"]


async def test_agent_blob_response_is_sandboxed(client, html_blob):
    dev, bid = html_blob
    r = await client.get(f"/v1/blobs/{bid}", headers=bearer(dev))
    assert r.headers["content-security-policy"] == "sandbox; default-src 'none'"
    assert r.headers["x-content-type-options"] == "nosniff"


async def test_admin_blob_access(client, html_blob):
    _, bid = html_blob
    r = await client.get(f"/v1/admin/blobs/{bid}", headers=ADMIN)
    assert r.content == b"<script>alert(1)</script>"
    assert r.headers["content-security-policy"] == "sandbox; default-src 'none'"
    r = await client.get(f"/v1/admin/blobs/{bid}", params={"max_bytes": 8}, headers=ADMIN)
    assert r.status_code == 206 and r.content == b"<script>" and r.headers["x-blob-size"] == "25"
    meta = (await client.get(f"/v1/admin/blobs/{bid}/meta", headers=ADMIN)).json()
    assert meta["mime"] == "text/html" and meta["created_by"] == "developer"
    assert_error(await client.get("/v1/admin/blobs/b_nope", headers=ADMIN), 404, "blob_not_found")
    dev_token = html_blob[0]
    assert_error(
        await client.get(f"/v1/admin/blobs/{bid}", headers=bearer(dev_token)), 401, "unauthorized"
    )


# deliveries per thread


async def test_thread_deliveries_states(client, hub: Hub, clock: FakeClock):
    dev = await join(client, "developer")
    rev = await join(client, "reviewer1", secret=SECRET_B)
    lead = await join(client, "lead", secret=SECRET_C)
    t = (await send(client, dev, "m1", to="reviewer1"))["thread"]
    await client.post(f"/v1/threads/{t}/participants", headers=bearer(lead))
    a = await read(client, rev)  # leased then acked
    await ack(client, rev, a["delivery_id"])
    b = await read(client, lead)  # leased then cancelled
    await client.post(f"/v1/deliveries/{b['delivery_id']}/cancel", headers=bearer(lead))
    await read(client, lead)  # leased again, will expire
    clock.advance(hub.config.delivery_lease_s + 1)
    await send(client, dev, "m2", thread=t)
    await read(client, rev)  # leased, still live
    url = f"/v1/admin/threads/{t}/deliveries"
    states = [(d["agent"], d["state"]) for d in (await client.get(url, headers=ADMIN)).json()]
    assert states == [
        ("reviewer1", "acked"),
        ("lead", "cancelled"),
        ("lead", "expired"),
        ("reviewer1", "leased"),
    ]
    assert_error(
        await client.get("/v1/admin/threads/t_nope/deliveries", headers=ADMIN),
        404,
        "thread_not_found",
    )


# broker


async def test_broker_routes_by_group():
    b = Broker()
    b.bind(asyncio.get_running_loop())
    g1, g2, everything = b.subscribe("g1"), b.subscribe("g2"), b.subscribe(None)
    b.publish("g1", "message", {"n": 1})
    await asyncio.sleep(0.01)
    assert g1.queue.get_nowait() == ("message", {"n": 1})
    assert g2.queue.empty()
    assert everything.queue.get_nowait() == ("message", {"n": 1})
    b.unsubscribe(g1)
    b.publish("g1", "message", {"n": 2})
    await asyncio.sleep(0.01)
    assert g1.queue.empty() and b.subscriber_count() == 2


async def test_broker_marks_slow_readers_overflowed():
    b = Broker()
    b.bind(asyncio.get_running_loop())
    slow = b.subscribe("g")
    for i in range(STREAM_QUEUE_MAX + 5):
        b.publish("g", "message", {"n": i})
    await asyncio.sleep(0.05)
    assert slow.overflowed and slow.queue.qsize() == STREAM_QUEUE_MAX


async def test_publish_points(client, hub: Hub):
    sub = hub.broker.subscribe(None)
    dev = await join(client, "developer")
    await join(client, "reviewer1", secret=SECRET_B)
    lead = await join(client, "lead", secret=SECRET_C)

    async def drain() -> list[tuple[str, dict]]:
        await asyncio.sleep(0.02)
        out = []
        while not sub.queue.empty():
            item = sub.queue.get_nowait()
            # joins publish presence (covered in test_sweeper) and new identities `identity`
            # (test_explore_api)
            if item[0] not in ("presence", "identity"):
                out.append(item)
        return out

    r = await send(client, dev, "hello", to="reviewer1")
    events = await drain()
    # unread counts for the recipient, then the sender
    assert [e for e, _ in events] == ["message", "thread", "delivery", "delivery"]
    assert events[0][1]["body"] == "hello" and events[0][1]["group"] == "default"
    assert events[1][1]["id"] == r["thread"] and events[1][1]["message_count"] == 1
    t = r["thread"]
    await client.post(f"/v1/threads/{t}/participants", headers=bearer(lead))
    assert (await drain())[0][1]["participants"] == ["developer", "reviewer1", "lead"]
    await client.patch(f"/v1/threads/{t}", json={"title": "x"}, headers=bearer(dev))
    assert (await drain())[0][1]["title"] == "x"
    await client.delete(f"/v1/threads/{t}/participants/me", headers=bearer(lead))
    assert (await drain())[0][1]["participants"] == ["developer", "reviewer1"]
    await client.post(
        "/v1/admin/messages",
        json={"as": {"group": "default", "name": "human"}, "body": "hi", "thread": t},
        headers=ADMIN,
    )
    # one delivery frame per agent recipient (the human sender gets none)
    assert [e for e, _ in await drain()] == ["message", "thread", "delivery", "delivery"]
    # failures publish nothing
    await client.post("/v1/messages", json={"body": "x", "to": "ghost"}, headers=bearer(dev))
    assert await drain() == []
    hub.broker.unsubscribe(sub)


# agent streams end with their session


async def _frame(gen, timeout: float = 2.0) -> tuple[str, dict]:
    import json

    raw = await asyncio.wait_for(gen.__anext__(), timeout)
    while raw.startswith(":") or raw.startswith("event: presence"):
        raw = await asyncio.wait_for(gen.__anext__(), timeout)
    event = raw.split("\n")[0].removeprefix("event: ")
    return event, json.loads(raw.split("\n")[1].removeprefix("data: "))


@pytest.fixture
async def agent_stream(client, hub: Hub):
    from agentbus.hub.identity import authenticate
    from agentbus.hub.routes.stream import _events

    dev = await join(client, "developer")
    rev = await join(client, "reviewer1", secret=SECRET_B)
    caller = authenticate(hub, rev)
    gen = _events(hub, caller.group_id, {"group": "default"}, caller)
    assert (await _frame(gen))[0] == "hello"
    yield {"gen": gen, "dev": dev, "rev": rev, "caller": caller}
    await gen.aclose()


@pytest.mark.parametrize("how", ["replace", "revoke", "end", "retire", "release"])
async def test_agent_stream_closes_when_session_ends(client, hub: Hub, agent_stream, how):
    from agentbus.hub import identity

    s = agent_stream
    if how == "replace":
        await join(client, "reviewer1", secret=SECRET_B)
    elif how == "revoke":
        identity.revoke_session(hub, s["caller"].session_id)
    elif how == "end":
        await client.post("/v1/sessions/end", headers=bearer(s["rev"]))
    else:
        getattr(identity, how)(hub, "default", "reviewer1")
    event, data = await _frame(s["gen"])  # promptly, without any group traffic
    assert event == "error"
    assert data["error"] == ("session_replaced" if how == "replace" else "session_ended")
    with pytest.raises(StopAsyncIteration):
        await s["gen"].__anext__()


async def test_queued_event_not_emitted_after_session_ends(client, hub: Hub, agent_stream):
    """An event is already queued when the session ends."""
    s = agent_stream
    lead = await join(client, "lead", secret=SECRET_C)
    await send(client, lead, "secret after replacement", to="developer")  # queued for the stream
    await asyncio.sleep(0.05)
    with hub.db.transaction() as c:  # end the session without waking the stream
        c.execute(
            "UPDATE sessions SET ended_at = 'x', end_reason = 'revoked' WHERE id = ?",
            (s["caller"].session_id,),
        )
    event, data = await _frame(s["gen"])
    assert event == "error" and data["error"] == "session_ended"


async def test_agent_stream_closes_on_expiry(client, hub: Hub, clock: FakeClock, agent_stream):
    s = agent_stream
    clock.advance(hub.config.session_expiry_s + 1)
    dev = await join(client, "developer")  # sender and recipient need live sessions
    await join(client, "lead", secret=SECRET_C)
    await send(client, dev, "after expiry", to="lead")
    event, data = await _frame(s["gen"])
    assert (event, data["detail"]) == ("error", {"reason": "expired"})


async def test_admin_stream_unaffected_by_agent_sessions(client, hub: Hub):
    from agentbus.hub.routes.stream import _events

    gen = _events(hub, None, {"group": None})
    assert (await _frame(gen))[0] == "hello"
    dev = await join(client, "developer")
    await join(client, "reviewer1", secret=SECRET_B)
    await join(client, "reviewer1", secret=SECRET_B)  # session churn
    await send(client, dev, "still visible to admin", to="reviewer1")
    event, data = await _frame(gen)
    # unread counts from the session churn, and the new identities
    while event in ("delivery", "identity"):
        event, data = await _frame(gen)
    assert event == "message" and data["body"] == "still visible to admin"
    await gen.aclose()
