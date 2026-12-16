"""Shim behavior against an in-process hub."""

import asyncio
import json

import pytest

from agentbus.clock import FakeClock
from agentbus.hub.state import Hub
from agentbus.proof import compute_proof, sha256_hex
from tests.shim.harness import SECRETS, Driver, ToolFailed, shims

DEV = {"secret": "laptop"}
REV = {"secret": "container"}


def deliveries(hub: Hub) -> list[dict]:
    rows = hub.db.conn().execute(
        "SELECT id, acked_at, cancelled_at FROM deliveries ORDER BY created_at, id"
    )
    return [dict(r) for r in rows]


async def eventually(predicate, timeout: float = 3) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        assert asyncio.get_running_loop().time() < deadline, "condition not reached"
        await asyncio.sleep(0.01)


async def pair(dev: Driver, rev: Driver) -> str:
    """developer and reviewer1 joined; one message waiting for reviewer1. Returns thread id."""
    await dev.call("join", name="developer")
    await rev.call("join", name="reviewer1")
    return (await dev.call("send", body="please review", to="reviewer1"))["thread"]


# tools and results


async def test_result_has_summary_then_json(app, hub: Hub):
    async with shims(hub, app, DEV) as (dev,):
        rid = dev.start_call("join", name="developer")
        result = await dev.result(rid)
        summary, payload = result["content"]
        assert summary["text"] == "joined default as developer; active peers: none"
        assert json.loads(payload["text"]) == result["structuredContent"]
        assert "session_token" not in result["structuredContent"]


async def test_tools_require_join(app, hub: Hub):
    async with shims(hub, app, DEV) as (dev,):
        for tool, args in [("whoami", {}), ("read", {}), ("send", {"body": "x", "to": "y"})]:
            with pytest.raises(ToolFailed, match="not_joined"):
                await dev.call(tool, **args)


async def test_join_uses_installation_proof(app, hub: Hub):
    async with shims(hub, app, DEV) as (dev,):
        await dev.call("join", name="developer", group="project")
    row = hub.db.conn().execute("SELECT proof_hash FROM identities WHERE name='developer'")
    expected = sha256_hex(compute_proof(SECRETS["laptop"], "project", "developer"))
    assert row.fetchone()[0] == expected


async def test_whoami_and_list_agents(app, hub: Hub):
    async with shims(hub, app, DEV, REV) as (dev, rev):
        await pair(dev, rev)
        me = await dev.call("whoami")
        assert me == {
            "group": "default",
            "name": "developer",
            "read_only": False,
            "active_peers": ["reviewer1"],
        }
        agents = (await dev.call("list_agents"))["items"]
        assert {a["name"]: a["active"] for a in agents} == {"developer": True, "reviewer1": True}


async def test_list_threads(app, hub: Hub):
    async with shims(hub, app, DEV, REV) as (dev, rev):
        t = await pair(dev, rev)
        threads = (await rev.call("list_threads", mine_only=True))["items"]
        assert [(x["id"], x["unread_count"]) for x in threads] == [(t, 1)]


async def test_hub_errors_become_tool_errors(app, hub: Hub):
    async with shims(hub, app, DEV) as (dev,):
        await dev.call("join", name="developer")
        with pytest.raises(ToolFailed, match="unknown_recipient"):
            await dev.call("send", body="x", to="ghost")


async def test_tool_descriptions_carry_the_required_guidance(app, hub: Hub):
    async with shims(hub, app, DEV) as (dev,):
        rid = dev.next_id
        dev.next_id += 1
        dev.stdin.send({"jsonrpc": "2.0", "id": rid, "method": "tools/list"})
        tools = {t["name"]: t for t in (await dev.response(rid))["result"]["tools"]}
    assert set(tools) >= {
        "join", "whoami", "list_agents", "list_threads", "send", "read", "history",
        "join_thread", "leave_thread",
    }  # fmt: skip
    send_doc = tools["send"]["description"]
    assert "starts a NEW thread" in send_doc and "replies in the thread" in send_doc
    assert "inactive agent fails" in send_doc
    read_doc = tools["read"]["description"]
    assert "call again" in read_doc and "ignore it" in read_doc
    assert "wait=true" in read_doc and "only after sending" in read_doc
    assert "compact=true" in read_doc and "timestamps" in read_doc
    assert tools["read"]["inputSchema"]["properties"]["compact"]["default"] is False


# send and read


@pytest.mark.parametrize("params", [{}, {"compact": False}])
async def test_send_read_strips_seq(app, hub: Hub, params):
    async with shims(hub, app, DEV, REV) as (dev, rev):
        await pair(dev, rev)
        got = await rev.call("read", **params)
        assert "thread" not in got
        msg = got["messages"][0]
        assert set(msg) == {
            "id", "thread", "group", "from", "to", "kind", "body", "refs", "created_at",
        }  # fmt: skip
        assert got["has_more"] is False and got["timed_out"] is False


async def test_read_summary_line(app, hub: Hub):
    async with shims(hub, app, DEV, REV) as (dev, rev):
        t = await pair(dev, rev)
        await dev.call("send", body="second", thread=t)
        result = await rev.result(rev.start_call("read", limit=1))
        assert result["content"][0]["text"] == f"1 unread (thread {t}, more remain)"


async def test_compact_read_uses_one_thread_and_keeps_useful_fields(app, hub: Hub):
    async with shims(hub, app, DEV, REV) as (dev, rev):
        thread = await pair(dev, rev)
        first_id = (await rev.call("history", thread=thread))["messages"][0]["id"]
        blob = (await dev.call("put_blob", content="details"))["blob_id"]
        sent = await dev.call(
            "send", body="Café\nExact text", thread=thread, kind="review", refs=[blob]
        )
        raw = await rev.result(rev.start_call("read", compact=True))
        data = raw["structuredContent"]
        assert data == {
            "thread": thread,
            "messages": [
                {"id": first_id, "from": "developer", "to": "reviewer1", "body": "please review"},
                {"id": sent["message_id"], "from": "developer", "body": "Café\nExact text",
                 "kind": "review", "refs": [blob]},
            ],
            "has_more": False,
            "timed_out": False,
            "unread_elsewhere": 0,
        }  # fmt: skip
        assert raw["content"][0]["text"] == "2 unread"
        assert json.loads(raw["content"][1]["text"]) == data
        assert "Café" in raw["content"][1]["text"]
        await eventually(lambda: deliveries(hub)[0]["acked_at"] is not None)
        assert (await rev.call("read", compact=True)) == {
            "messages": [], "has_more": False, "timed_out": False, "unread_elsewhere": 0,
        }  # fmt: skip

        full = await rev.call("history", thread=thread)
        assert full["messages"][1]["id"] == sent["message_id"]
        assert full["messages"][1]["created_at"] and full["messages"][1]["group"] == "default"


async def test_compact_read_preserves_routing_for_multiple_threads(app, hub: Hub):
    async with shims(hub, app, DEV, REV) as (dev, rev):
        first = await pair(dev, rev)
        other = await dev.call("send", to="reviewer1", body="new topic")
        third = await dev.call("send", to="reviewer1", body="third thread")
        raw = await rev.result(rev.start_call("read", compact=True, limit=2))
        data = raw["structuredContent"]
        assert "thread" not in data
        assert [m["thread"] for m in data["messages"]] == [first, other["thread"]]
        assert [m["body"] for m in data["messages"]] == ["please review", "new topic"]
        assert data["has_more"] is True
        assert raw["content"][0]["text"] == "2 unread, more remain"

        filtered = await rev.result(rev.start_call("read", compact=True, thread=first))
        assert "thread" not in filtered["structuredContent"]
        assert filtered["structuredContent"]["unread_elsewhere"] == 1
        assert filtered["content"][0]["text"] == "no unread messages; 1 unread in other threads"
        tail = await rev.call("read", compact=True)
        assert tail["thread"] == third["thread"]
        assert "thread" not in tail["messages"][0]
        assert tail["has_more"] is False


async def test_send_retries_with_same_key_then_succeeds(app, hub: Hub):
    async with shims(hub, app, DEV, REV) as (dev, rev):
        await dev.call("join", name="developer")
        await rev.call("join", name="reviewer1")
        transport = dev.shim.transport
        failures = {"left": 2}

        def drop(req) -> bool:
            if req.url.path == "/v1/messages" and failures["left"]:
                failures["left"] -= 1
                return True
            return False

        transport.drop = drop
        transport.requests.clear()
        await dev.call("send", body="hello", to="reviewer1")
    sends = [r for r in transport.requests if r.url.path == "/v1/messages"]
    assert len(sends) == 3
    assert len({r.headers["Idempotency-Key"] for r in sends}) == 1
    assert hub.db.conn().execute("SELECT count(*) FROM messages").fetchone()[0] == 1


async def test_send_never_retries_4xx(app, hub: Hub):
    async with shims(hub, app, DEV) as (dev,):
        await dev.call("join", name="developer")
        dev.shim.transport.requests.clear()
        with pytest.raises(ToolFailed):
            await dev.call("send", body="x", to="ghost")
        sends = [r for r in dev.shim.transport.requests if r.url.path == "/v1/messages"]
        assert len(sends) == 1


async def test_send_gives_up_when_hub_unreachable(app, hub: Hub):
    async with shims(hub, app, DEV) as (dev,):
        await dev.call("join", name="developer")
        dev.shim.transport.drop = lambda req: True
        with pytest.raises(ToolFailed, match="hub_unreachable"):
            await dev.call("send", body="x", to="ghost")
        dev.shim.transport.drop = lambda req: False


# ack after flush


@pytest.mark.parametrize("compact", [False, True])
async def test_ack_only_after_frame_is_flushed(app, hub: Hub, compact):
    async with shims(hub, app, DEV, REV) as (dev, rev):
        await pair(dev, rev)
        rev.stdout.flush_gate.clear()  # block flush
        rid = rev.start_call("read", compact=compact)
        await rev.response(rid, flushed=False)  # frame written...
        await asyncio.sleep(0.2)
        [d] = deliveries(hub)
        assert d["acked_at"] is None  # ...but not flushed: no ack
        rev.stdout.flush_gate.set()
        await rev.response(rid)
        await eventually(lambda: deliveries(hub)[0]["acked_at"] is not None)
        await eventually(lambda: rev.shim.acks.acked == [d["id"]])


@pytest.mark.parametrize("compact", [False, True])
async def test_blocked_write_means_no_ack(app, hub: Hub, compact):
    async with shims(hub, app, DEV, REV) as (dev, rev):
        await pair(dev, rev)
        rev.stdout.write_gate.clear()
        rev.start_call("read", compact=compact)
        await eventually(lambda: len(deliveries(hub)) == 1)
        await asyncio.sleep(0.2)
        assert deliveries(hub)[0]["acked_at"] is None
        assert rev.shim.acks.acked == []


@pytest.mark.parametrize("compact", [False, True])
async def test_failed_flush_means_no_ack_and_messages_survive(app, hub: Hub, compact):
    async with shims(hub, app, DEV, REV) as (dev, rev):
        await pair(dev, rev)
        rev.stdout.fail_flush = True
        rev.start_call("read", compact=compact)
        await eventually(lambda: rev.task.done())  # the transport dies
        [d] = deliveries(hub)
        assert d["acked_at"] is None
    # a fresh session for the same identity gets the messages
    async with shims(hub, app, REV) as (rev2,):
        await rev2.call("join", name="reviewer1")
        got = await rev2.call("read", compact=compact)
        assert [m["body"] for m in got["messages"]] == ["please review"]


@pytest.mark.parametrize("compact", [False, True])
async def test_error_frame_for_leased_read_cancels_instead_of_acking(app, hub: Hub, compact):
    async with shims(hub, app, DEV, REV) as (dev, rev):
        await pair(dev, rev)

        async def boom() -> None:
            raise RuntimeError("handler failed after leasing")

        rev.shim.after_lease_hook = boom
        with pytest.raises(ToolFailed):
            await rev.call("read", compact=compact)
        await eventually(lambda: deliveries(hub)[0]["cancelled_at"] is not None)
        assert deliveries(hub)[0]["acked_at"] is None
        rev.shim.after_lease_hook = None
        got = await rev.call("read", compact=compact)
        assert [m["body"] for m in got["messages"]] == ["please review"]


@pytest.mark.parametrize("compact", [False, True])
async def test_lost_ack_leads_to_redelivery_after_lease(app, hub: Hub, clock: FakeClock, compact):
    async with shims(hub, app, DEV, REV) as (dev, rev):
        await pair(dev, rev)
        rev.shim.transport.drop = lambda req: req.url.path.endswith("/ack")
        first = await rev.call("read", compact=compact)
        await asyncio.sleep(0.2)  # ack retries all dropped
        assert deliveries(hub)[0]["acked_at"] is None
        assert (await rev.call("read", compact=compact))["messages"] == []  # still leased
        clock.advance(hub.config.delivery_lease_s + 1)
        rev.shim.transport.drop = lambda req: False
        again = await rev.call("read", compact=compact)
        assert [m["id"] for m in again["messages"]] == [m["id"] for m in first["messages"]]


@pytest.mark.parametrize("compact", [False, True])
async def test_cancellation_after_lease_redelivers_immediately(app, hub: Hub, compact):
    async with shims(hub, app, DEV, REV) as (dev, rev):
        await pair(dev, rev)
        leased = asyncio.Event()
        release = asyncio.Event()

        async def hold() -> None:
            leased.set()
            await release.wait()

        rev.shim.after_lease_hook = hold
        rid = rev.start_call("read", compact=compact)
        await asyncio.wait_for(leased.wait(), 3)
        rev.cancel(rid)
        await eventually(lambda: deliveries(hub)[0]["cancelled_at"] is not None)
        await asyncio.sleep(0.1)
        assert not any(f.get("id") == rid for f in rev.stdout.written)  # never answered
        rev.shim.after_lease_hook = None
        got = await rev.call("read", compact=compact)
        assert [m["body"] for m in got["messages"]] == ["please review"]
        assert deliveries(hub)[0]["acked_at"] is None


@pytest.mark.parametrize("compact", [False, True])
async def test_cancellation_while_waiting_leases_nothing(app, hub: Hub, compact):
    async with shims(hub, app, DEV, REV) as (dev, rev):
        await dev.call("join", name="developer")
        await rev.call("join", name="reviewer1")
        rid = rev.start_call("read", compact=compact, wait=True, timeout_s=10)
        await eventually(lambda: hub.notifier.waiter_count() == 1)
        rev.cancel(rid)
        await eventually(lambda: hub.notifier.waiter_count() == 0)
        await dev.call("send", body="later", to="reviewer1")
        assert deliveries(hub) == []
        got = await rev.call("read", compact=compact)
        assert [m["body"] for m in got["messages"]] == ["later"]


# client-timeout clamp


@pytest.mark.parametrize(
    ("client_timeout", "requested", "expected"),
    [(60, 300, 45), (20, 300, 5), (16, 300, 1), (600, 300, 300), (600, 9999, 540), (60, 10, 10)],
)
async def test_wait_clamped_under_client_timeout(
    app, hub: Hub, client_timeout, requested, expected
):
    shim_spec = {**REV, "client_timeout_s": client_timeout}
    async with shims(hub, app, DEV, shim_spec) as (dev, rev):
        await pair(dev, rev)  # one message waiting: the read returns immediately
        await rev.call("read", wait=True, timeout_s=requested)
    start = hub.repo.list_events(type="read_start")[-1]
    assert start["payload"]["timeout_s"] == expected


# sessions


async def test_session_replaced_error(app, hub: Hub):
    async with shims(hub, app, REV, REV) as (first, second):
        await first.call("join", name="reviewer1")
        await second.call("join", name="reviewer1")
        with pytest.raises(ToolFailed, match="replaced by a newer join"):
            await first.call("whoami")


async def test_join_different_name_refused_without_switch(app, hub: Hub):
    """A subagent's join must not silently hijack the parent's identity."""
    async with shims(hub, app, DEV) as (dev,):
        await dev.call("join", name="developer")
        with pytest.raises(ToolFailed, match="already_joined: this connection is `developer`"):
            await dev.call("join", name="worker1")
        with pytest.raises(ToolFailed, match="already_joined"):
            await dev.call("join", name="developer", group="elsewhere")
        assert (await dev.call("whoami"))["name"] == "developer"
    live = hub.db.conn().execute("SELECT count(*) FROM sessions WHERE ended_at IS NULL")
    assert live.fetchone()[0] == 0  # only developer's session existed (ended at shutdown)
    names = [r[0] for r in hub.db.conn().execute("SELECT name FROM identities")]
    assert names == ["developer"]  # worker1 was never created


async def test_join_different_name_ends_previous_session(app, hub: Hub):
    async with shims(hub, app, DEV) as (dev,):
        await dev.call("join", name="developer")
        await dev.call("join", name="lead", switch=True)
        assert (await dev.call("whoami"))["name"] == "lead"
    ended = hub.db.conn().execute(
        "SELECT s.end_reason FROM sessions s JOIN identities i ON i.id = s.identity_id "
        "WHERE i.name = 'developer'"
    )
    assert ended.fetchone()[0] == "ended"


async def test_rejoin_same_name_keeps_session_semantics(app, hub: Hub):
    async with shims(hub, app, DEV) as (dev,):
        await dev.call("join", name="developer")
        await dev.call("join", name="developer")  # resume: replaces its own session cleanly
        assert (await dev.call("whoami"))["name"] == "developer"


@pytest.mark.parametrize("compact", [False, True])
async def test_read_only_session(app, hub: Hub, compact):
    async with shims(hub, app, DEV, REV) as (dev, rev):
        await dev.call("join", name="developer")
        await rev.call("join", name="auditor", read_only=True)
        await dev.call("send", body="fyi", to="auditor")
        with pytest.raises(ToolFailed, match="use history"):
            await rev.call("read", compact=compact)
        assert deliveries(hub) == []
        h = await rev.call("history")
        assert [m["body"] for m in h["messages"]] == ["fyi"]


async def test_heartbeat_runs_after_join(app, hub: Hub):
    async with shims(hub, app, {**DEV, "heartbeat_s": 0.05}) as (dev,):
        await dev.call("join", name="developer")
        await asyncio.sleep(0.3)
        beats = [r for r in dev.shim.transport.requests if r.url.path == "/v1/heartbeat"]
        assert len(beats) >= 3


async def test_heartbeat_stops_when_session_gone(app, hub: Hub):
    async with shims(hub, app, {**DEV, "heartbeat_s": 0.05}, DEV) as (a, b):
        await a.call("join", name="developer")
        await b.call("join", name="developer")  # replaces a's session
        await asyncio.sleep(0.2)
        assert a.shim._heartbeat is not None and a.shim._heartbeat.done()


async def test_shutdown_ends_session_and_cancels_unflushed(app, hub: Hub):
    async with shims(hub, app, DEV, REV) as (dev, rev):
        await pair(dev, rev)
        rev.stdout.flush_gate.clear()
        rev.start_call("read")
        await eventually(lambda: len(deliveries(hub)) == 1)
        rev.shim.request_shutdown()
        await eventually(lambda: deliveries(hub)[0]["cancelled_at"] is not None)
    sessions = hub.db.conn().execute(
        "SELECT s.end_reason FROM sessions s JOIN identities i ON i.id = s.identity_id "
        "WHERE i.name = 'reviewer1'"
    )
    assert sessions.fetchone()[0] == "ended"


# history translation


async def test_history_ids_not_seqs(app, hub: Hub):
    async with shims(hub, app, DEV, REV) as (dev, rev):
        t = await pair(dev, rev)
        ids = [(await dev.call("send", body=f"m{i}", thread=t))["message_id"] for i in range(4)]
        refresh = await rev.call("history", thread=t, last_n=2)
        assert [m["body"] for m in refresh["messages"]] == ["m2", "m3"]
        assert refresh["has_more"] is True and "seq" not in refresh["messages"][0]
        page = await rev.call("history", thread=t, after=ids[0], limit=2)
        assert [m["body"] for m in page["messages"]] == ["m1", "m2"]
        assert page["next_cursor"] == ids[2] and page["has_more"] is True
        last = await rev.call("history", thread=t, after=page["next_cursor"], limit=2)
        assert [m["body"] for m in last["messages"]] == ["m3"] and last["has_more"] is False
        empty = await rev.call("history", thread=t, after=ids[3])
        assert empty["messages"] == [] and empty["next_cursor"] == ids[3]
        with pytest.raises(ToolFailed, match="conflicting_params"):
            await rev.call("history", after=ids[0], last_n=3)


async def test_join_and_leave_thread(app, hub: Hub):
    async with shims(hub, app, DEV, REV, {"secret": "laptop"}) as (dev, rev, lead):
        t = await pair(dev, rev)
        await lead.call("join", name="lead")
        await lead.call("join_thread", thread=t)
        got = await lead.call("read")
        assert [m["body"] for m in got["messages"]] == ["please review"]
        await lead.call("leave_thread", thread=t)
        await dev.call("send", body="after leave", thread=t)
        assert (await lead.call("read"))["messages"] == []


async def test_slow_dying_old_shim_does_not_end_new_session(app, hub: Hub):
    """Codex restarts can leave the previous shim alive briefly after the new one joins
    (field test, 2026-10-01). When the old one finally shuts down it must only end its own,
    already-replaced session."""
    async with shims(hub, app, REV, REV) as (old, new):
        await old.call("join", name="reviewer1")
        await new.call("join", name="reviewer1")
        await old.shim.shutdown()
        me = await new.call("whoami")
        assert me["name"] == "reviewer1"
    live = hub.db.conn().execute("SELECT count(*) FROM sessions WHERE ended_at IS NULL")
    assert live.fetchone()[0] == 0  # both ended now, by their own shutdowns
    reasons = [
        r[0]
        for r in hub.db.conn().execute("SELECT end_reason FROM sessions ORDER BY created_at, id")
    ]
    assert sorted(reasons) == ["ended", "replaced"]


# regressions


async def test_cancel_while_frame_blocked_in_flush_cancels_not_acks(app, hub: Hub):
    """Reviewer's repro: block flush, let read return, cancel, unblock -> no ack."""
    async with shims(hub, app, DEV, REV) as (dev, rev):
        await pair(dev, rev)
        rev.stdout.flush_gate.clear()
        rid = rev.start_call("read")
        await rev.response(rid, flushed=False)  # handler returned; frame waits for flush
        rev.cancel(rid)
        await eventually(lambda: deliveries(hub)[0]["cancelled_at"] is not None)
        rev.stdout.flush_gate.set()
        await rev.response(rid)  # the frame does go out; the client discards it
        await asyncio.sleep(0.2)
        [d] = deliveries(hub)
        assert d["acked_at"] is None
        assert rev.shim.acks.acked == [] and rev.shim.acks.cancelled == [d["id"]]
        got = await rev.call("read")
        assert [m["body"] for m in got["messages"]] == ["please review"]


async def test_cancel_after_flush_does_not_undo_ack(app, hub: Hub):
    """Documented boundary: once the frame has left the process, the ack stands."""
    async with shims(hub, app, DEV, REV) as (dev, rev):
        await pair(dev, rev)
        rid = rev.start_call("read")
        await rev.response(rid)
        await eventually(lambda: deliveries(hub)[0]["acked_at"] is not None)
        rev.cancel(rid)
        await asyncio.sleep(0.1)
        assert deliveries(hub)[0]["cancelled_at"] is None


async def test_cancel_for_unrelated_request_is_ignored(app, hub: Hub):
    async with shims(hub, app, DEV, REV) as (dev, rev):
        await pair(dev, rev)
        rev.cancel(999)
        got = await rev.call("read")
        assert len(got["messages"]) == 1
        await eventually(lambda: deliveries(hub)[0]["acked_at"] is not None)


def live_sessions(hub: Hub) -> list[tuple[str, str]]:
    rows = hub.db.conn().execute(
        "SELECT g.name, i.name FROM sessions s JOIN identities i ON i.id = s.identity_id "
        "JOIN groups g ON g.id = i.group_id WHERE s.ended_at IS NULL"
    )
    return [tuple(r) for r in rows]


@pytest.mark.parametrize(
    "targets",
    [
        [("alpha", "developer"), ("beta", "developer")],
        [("default", "developer"), ("default", "lead"), ("project", "x")],
    ],
)
async def test_concurrent_joins_leave_one_live_session(app, hub: Hub, targets):
    """Reviewer's repro: overlapping joins must not leave extra live sessions behind."""
    async with shims(hub, app, DEV) as (dev,):
        rids = [dev.start_call("join", name=n, group=g, switch=True) for g, n in targets]
        for rid in rids:
            await dev.result(rid)
        me = await dev.call("whoami")
        assert live_sessions(hub) == [(me["group"], me["name"])]
        assert (dev.shim.group, dev.shim.name) == (me["group"], me["name"])


async def test_concurrent_joins_without_switch_one_wins(app, hub: Hub):
    async with shims(hub, app, DEV) as (dev,):
        rids = [dev.start_call("join", name=n) for n in ("a1", "a2", "a3")]
        outcomes = []
        for rid in rids:
            frame = await dev.response(rid)
            outcomes.append(frame["result"].get("isError", False))
        assert outcomes.count(False) == 1  # the first serialized join wins; the rest are refused
        me = await dev.call("whoami")
        assert live_sessions(hub) == [(me["group"], me["name"])]


async def test_read_reports_unread_elsewhere(app, hub: Hub):
    async with shims(hub, app, DEV, REV) as (dev, rev):
        t = await pair(dev, rev)
        await rev.call("read")
        await dev.call("send", body="other topic", to="reviewer1")
        result = await rev.result(rev.start_call("read", thread=t))
        assert result["structuredContent"]["unread_elsewhere"] == 1
        assert result["content"][0]["text"] == "no unread messages; 1 unread in other threads"


async def test_join_summary_flags_new_group(app, hub: Hub):
    async with shims(hub, app, DEV, REV) as (dev, rev):
        r = await dev.result(dev.start_call("join", name="lead3", group="trail2"))
        assert "NOTE: group `trail2` did not exist and was just created" in r["content"][0]["text"]
        r = await rev.result(rev.start_call("join", name="w1", group="trail2"))
        assert "NOTE" not in r["content"][0]["text"]


async def test_thread_titles(app, hub: Hub):
    async with shims(hub, app, DEV, REV) as (dev, rev):
        await dev.call("join", name="developer")
        await rev.call("join", name="reviewer1")
        t = (await dev.call("send", body="hi", to="reviewer1", title="Parser review"))["thread"]
        threads = (await rev.call("list_threads"))["items"]
        assert [(x["id"], x["title"]) for x in threads] == [(t, "Parser review")]
        with pytest.raises(ToolFailed, match="title_on_reply"):
            await rev.call("send", body="x", thread=t, title="rename")
        r = await rev.result(rev.start_call("update_thread", thread=t, title="Parser wake-ups"))
        assert r["content"][0]["text"] == f"thread {t}: open, title 'Parser wake-ups'"
        found = await dev.call("search", q="wake-ups")
        assert [x["id"] for x in found["threads"]] == [t] and found["results"] == []
        await dev.call("update_thread", thread=t, status="closed")
        with pytest.raises(ToolFailed, match="thread_closed"):
            await rev.call("send", body="late", thread=t)
        with pytest.raises(ToolFailed, match="bad_arguments"):
            await dev.call("update_thread", thread=t)


async def test_send_queue_to_offline_agent(app, hub: Hub):
    async with shims(hub, app, DEV, REV) as (dev, rev):
        await pair(dev, rev)
        await rev.call("read")
        # the ack follows the flush asynchronously; switching first would hand it back
        await eventually(lambda: all(d["acked_at"] for d in deliveries(hub)))
        await rev.call("join", name="w9", switch=True)  # reviewer1 goes offline
        with pytest.raises(ToolFailed, match="recipient_inactive"):
            await dev.call("send", body="later", to="reviewer1")
        r = await dev.result(dev.start_call("send", body="later", to="reviewer1", queue=True))
        assert r["structuredContent"]["recipient_active"] is False
        assert r["content"][0]["text"].endswith(
            "; reviewer1 is offline and will get it when they next join"
        )
        await rev.call("join", name="reviewer1", switch=True)
        assert [m["body"] for m in (await rev.call("read"))["messages"]] == ["later"]


async def test_push_state_is_per_session(app, hub: Hub):
    """Switching identity starts a fresh notifier, and only
    the `join` call's Codex session id is used as the wake target."""
    async with shims(hub, app, {"secret": "laptop", "push": "codex"}) as (dev,):
        # only a successful join's session id becomes the wake target
        dev.shim._learn_codex_thread("subagent-thread", "whoami", 90)
        dev.shim._learn_codex_thread("parent-thread", "join", dev.next_id)
        await dev.call("join", name="developer")
        assert dev.shim.codex_thread_id == "parent-thread"
        dev.shim._learn_codex_thread("refused-thread", "join", dev.next_id)
        with pytest.raises(ToolFailed, match="already_joined"):
            await dev.call("join", name="intruder")
        assert dev.shim.codex_thread_id == "parent-thread"
        assert dev.shim._join_thread_ids == {}
        first = dev.shim.notifier
        first.hint({"from": "sender-in-old-identity"})
        await dev.call("join", name="w9", switch=True)
        assert dev.shim.notifier is not first
        assert first._timer is None or first._timer.cancelled() or first._timer.done()
        assert dev.shim.notifier._senders == []


@pytest.mark.parametrize("compact", [False, True])
async def test_read_reports_the_wait_it_actually_used(app, hub: Hub, compact):
    """A short wait must be visibly a clamp, not the agent's choice."""
    async with shims(hub, app, DEV, {**REV, "client_timeout_s": 16}) as (dev, rev):
        await dev.call("join", name="developer")
        await rev.call("join", name="reviewer1")
        r = await rev.result(
            rev.start_call("read", wait=True, timeout_s=300, compact=compact), timeout=10
        )
        data = r["structuredContent"]
        assert data["timed_out"] and data["wait_s"] == 1
        assert data["messages"] == [] and "thread" not in data
        assert data["clamped_by"] == "client tool timeout (BUS_CLIENT_TIMEOUT_S=16)"
        assert r["content"][0]["text"] == (
            "no messages (waited 1s; asked for 300s, capped by the client tool timeout "
            "(BUS_CLIENT_TIMEOUT_S=16))"
        )
        # an unclamped wait reports just what it used; a non-waiting read reports nothing
        r = await rev.result(rev.start_call("read", wait=True, timeout_s=1), timeout=10)
        assert r["content"][0]["text"] == "no messages (waited 1s)"
        assert "clamped_by" not in r["structuredContent"]
        assert "wait_s" not in (await rev.call("read"))


async def test_only_the_agents_own_tool_calls_count_as_activity(app, hub: Hub):
    """Notices wait for a quiet agent; background traffic mustn't look like activity."""
    async with shims(hub, app, {**DEV, "heartbeat_s": 0.05}) as (dev,):
        assert dev.shim.last_tool_call is None
        await dev.call("join", name="developer")
        after_join = dev.shim.last_tool_call
        assert after_join is not None
        await asyncio.sleep(0.3)  # several heartbeats
        await dev.shim.hub.request("GET", "/v1/threads", params={"mine": "true"})  # notifier-style
        assert dev.shim.last_tool_call == after_join
        await dev.call("whoami")
        assert dev.shim.last_tool_call > after_join


async def test_join_says_when_an_admin_made_the_identity_read_only(app, hub: Hub):
    from agentbus.hub import identity

    async with shims(hub, app, DEV) as (dev,):
        await dev.call("join", name="developer")
        identity.set_read_only(hub, "default", "developer", True)
        r = await dev.result(dev.start_call("join", name="developer"))
        assert "an admin made this identity read-only" in r["content"][0]["text"]
        assert "agentbus agents read-only default developer --off" in r["content"][0]["text"]
        assert r["structuredContent"]["identity_read_only"] is True


async def test_unsettled_delivery_is_logged(caplog):
    """A delivery neither acked nor cancelled within its lease gets a warning."""
    import logging

    from agentbus.shim.acks import AckTracker

    tracker = AckTracker()
    with caplog.at_level(logging.WARNING, logger="agentbus.shim"):
        tracker.register(7, "d_stuck", warn_after_s=0.05)
        tracker.register(8, "d_fine", warn_after_s=0.05)
        tracker.frame_flushed(8, delivered=True)  # settled in time
        await asyncio.sleep(0.15)
    warned = [r for r in caplog.records if "within its lease" in r.getMessage()]
    assert [r.delivery_id for r in warned] == ["d_stuck"]


# concurrent reads on one session at the shim level. Claude Code
# backgrounds a tool call that runs over 120 s, so an agent can issue a second read while the
# first is still waiting.


async def _both_waiting(dev, rev, hub, timeout_s=2) -> tuple[int, int]:
    await dev.call("join", name="developer")
    await rev.call("join", name="reviewer1")
    a = rev.start_call("read", wait=True, timeout_s=timeout_s)
    b = rev.start_call("read", wait=True, timeout_s=timeout_s)
    await eventually(lambda: hub.notifier.waiter_count() == 2)
    return a, b


async def test_overlapping_waits_one_message_goes_to_exactly_one(app, hub: Hub):
    async with shims(hub, app, DEV, REV) as (dev, rev):
        a, b = await _both_waiting(dev, rev, hub)
        await dev.call("send", body="only one", to="reviewer1")
        results = [(await rev.result(rid, timeout=10))["structuredContent"] for rid in (a, b)]
        got = [m["body"] for r in results for m in r["messages"]]
        assert got == ["only one"]
        assert sorted(r["timed_out"] for r in results) == [False, True]
        await eventually(lambda: all(d["acked_at"] for d in deliveries(hub)))
        assert len(deliveries(hub)) == 1


async def test_overlapping_waits_share_two_messages_without_duplicates(app, hub: Hub):
    async with shims(hub, app, DEV, REV) as (dev, rev):
        a, b = await _both_waiting(dev, rev, hub)
        await dev.call("send", body="first", to="reviewer1")
        await dev.call("send", body="second", to="reviewer1")
        results = [(await rev.result(rid, timeout=10))["structuredContent"] for rid in (a, b)]
        ids = [m["id"] for r in results for m in r["messages"]]
        assert len(ids) == len(set(ids)) == 2
        await eventually(lambda: all(d["acked_at"] for d in deliveries(hub)))
        assert all(d["cancelled_at"] is None for d in deliveries(hub))


@pytest.mark.parametrize(
    "first_compact,second_compact", [(False, False), (False, True), (True, False), (True, True)]
)
async def test_overlapping_reads_settle_their_own_deliveries(
    app, hub: Hub, first_compact, second_compact
):
    """Each delivery is settled by its own frame: A's error frame cancels A's delivery only,
    while B's result acks B's. (Frames can't be flushed together: the SDK's writer flushes after
    every frame, so a blocked flush holds back every later frame too.)"""
    async with shims(hub, app, DEV, REV) as (dev, rev):
        await pair(dev, rev)
        await dev.call("send", body="second", to="reviewer1")
        a_leased, a_release = asyncio.Event(), asyncio.Event()
        calls = {"n": 0}

        async def hold_then_fail_first() -> None:
            calls["n"] += 1
            if calls["n"] == 1:
                a_leased.set()
                await a_release.wait()  # A holds its lease while B runs
                raise RuntimeError("A fails after leasing")

        rev.shim.after_lease_hook = hold_then_fail_first
        a = rev.start_call("read", limit=1, compact=first_compact)
        await asyncio.wait_for(a_leased.wait(), 3)
        b = rev.start_call("read", limit=1, compact=second_compact)
        frame_b = await rev.response(b)
        await eventually(lambda: any(d["acked_at"] for d in deliveries(hub)))
        a_release.set()
        frame_a = await rev.response(a)
        assert frame_a["result"].get("isError") and not frame_b["result"].get("isError")
        # The ack worker records its local results after the hub settles both leases.
        await eventually(lambda: bool(rev.shim.acks.acked and rev.shim.acks.cancelled))
        first, second = deliveries(hub)
        assert first["cancelled_at"] is not None and first["acked_at"] is None  # A's
        assert second["acked_at"] is not None and second["cancelled_at"] is None  # B's
        data = frame_b["result"]["structuredContent"]
        assert [m["body"] for m in data["messages"]] == ["second"]
        assert ("thread" in data) is second_compact
        assert rev.shim.acks.acked == [second["id"]]
        assert rev.shim.acks.cancelled == [first["id"]]


async def test_cancelling_a_waiting_read_leaves_the_other_reads_lease(app, hub: Hub):
    async with shims(hub, app, DEV, REV) as (dev, rev):
        await pair(dev, rev)
        leased, release = asyncio.Event(), asyncio.Event()

        async def hold() -> None:
            leased.set()
            await release.wait()

        rev.shim.after_lease_hook = hold
        b = rev.start_call("read")  # B leases the waiting message and holds it
        await asyncio.wait_for(leased.wait(), 3)
        rev.shim.after_lease_hook = None
        a = rev.start_call("read", wait=True, timeout_s=10)  # A waits for more
        await eventually(lambda: hub.notifier.waiter_count() == 1)
        rev.cancel(a)
        await eventually(lambda: hub.notifier.waiter_count() == 0)
        [d] = deliveries(hub)
        assert d["cancelled_at"] is None  # B's lease untouched by A's cancellation
        release.set()
        got = (await rev.result(b))["structuredContent"]
        assert [m["body"] for m in got["messages"]] == ["please review"]
        await eventually(lambda: deliveries(hub)[0]["acked_at"] is not None)
        assert len(deliveries(hub)) == 1  # A leased nothing


@pytest.mark.parametrize("modes", [(True, True, True), (True, False, True)])
async def test_inbox_paging_can_change_formats_and_routes_each_reply(app, hub: Hub, modes):
    async with shims(hub, app, DEV, REV) as (dev, rev):
        first = await pair(dev, rev)
        await dev.call("send", thread=first, body="same thread")
        second = (await dev.call("send", to="reviewer1", body="second thread"))["thread"]
        await dev.call("send", thread=first, body="back to first")
        third = (await dev.call("send", to="reviewer1", body="third thread"))["thread"]
        await dev.call("send", thread=third, body="still third")

        original = (await rev.call("history", last_n=6))["messages"]
        seen = []
        for page, compact in enumerate(modes):
            result = await rev.call("read", limit=2, compact=compact)
            expected = original[page * 2 : page * 2 + 2]
            assert result["has_more"] is (page < 2)
            top_level_thread = expected[0]["thread"] if compact and page != 1 else None
            assert result.get("thread") == top_level_thread
            for message, source in zip(result["messages"], expected, strict=True):
                thread = message.get("thread", result.get("thread"))
                assert thread == source["thread"]
                assert message["id"] == source["id"]
                if top_level_thread is not None:
                    assert "thread" not in message
                if compact:
                    assert "created_at" not in message and "group" not in message
                else:
                    assert message == source
                seen.append(thread)

        assert seen == [first, first, second, first, third, third]
        for thread in dict.fromkeys(seen):
            assert (await rev.call("send", thread=thread, body="reply"))["thread"] == thread
        assert (await rev.call("read", compact=True))["messages"] == []
        delivered = await dev.call("read", compact=True)
        assert {message["thread"] for message in delivered["messages"]} == {first, second, third}
        assert [message["body"] for message in delivered["messages"]] == ["reply"] * 3


async def test_filtered_compact_wait_preserves_messages_from_other_threads(app, hub: Hub):
    async with shims(hub, app, DEV, REV) as (dev, rev):
        thread = await pair(dev, rev)
        await rev.call("read")
        other = await dev.call("send", to="reviewer1", body="leave unread for now")
        pending = rev.start_call("read", compact=True, wait=True, thread=thread, timeout_s=10)
        await eventually(lambda: hub.notifier.waiter_count() == 1)
        reply = await dev.call("send", thread=thread, body="matching thread")
        result = (await rev.result(pending))["structuredContent"]
        assert result["thread"] == thread
        assert [m["id"] for m in result["messages"]] == [reply["message_id"]]
        assert result["unread_elsewhere"] == 1
        assert result["wait_s"] == 10 and result["timed_out"] is False
        await eventually(lambda: hub.notifier.waiter_count() == 0)
        result = await rev.call("read", compact=True)
        assert result["thread"] == other["thread"]
        assert [m["id"] for m in result["messages"]] == [other["message_id"]]


async def test_compact_read_preserves_special_characters_and_attachment_order(app, hub: Hub):
    async with shims(hub, app, DEV, REV) as (dev, rev):
        thread = await pair(dev, rev)
        await rev.call("read")
        first = (await dev.call("put_blob", content="attachment one"))["blob_id"]
        second = (await dev.call("put_blob", content="attachment two"))["blob_id"]
        body = '  "quoted" \\ tab\t\n👩🏾‍💻 漢字 a\u0301\u2028x\u2029y\x01  '
        sent = await dev.call(
            "send", thread=thread, body=body, to="reviewer1", kind="", refs=[second, first]
        )
        result = await rev.result(rev.start_call("read", compact=True))
        data = result["structuredContent"]
        assert json.loads(result["content"][1]["text"]) == data
        assert data["messages"] == [
            {
                "id": sent["message_id"], "from": "developer", "body": body, "kind": "",
                "to": "reviewer1", "refs": [second, first],
            }
        ]  # fmt: skip


@pytest.mark.parametrize("invalid", [None, [], {"enabled": True}])
async def test_invalid_compact_argument_cannot_lease_messages(app, hub: Hub, invalid):
    async with shims(hub, app, DEV, REV) as (dev, rev):
        thread = await pair(dev, rev)
        with pytest.raises(ToolFailed):
            await rev.call("read", compact=invalid)
        assert deliveries(hub) == []
        result = await rev.call("read", compact=True)
        assert result["thread"] == thread
        assert [m["body"] for m in result["messages"]] == ["please review"]


async def test_compact_inbox_max_page_retains_delivery_order_and_remaining_flag(app, hub: Hub):
    async with shims(hub, app, DEV, REV) as (dev, rev):
        thread = await pair(dev, rev)
        first = (await rev.call("history", thread=thread))["messages"][0]["id"]
        expected = [first]
        for number in range(100):
            sent = await dev.call("send", thread=thread, body=f"message {number}")
            expected.append(sent["message_id"])
        page = await rev.call("read", compact=True, limit=100)
        assert page["thread"] == thread and page["has_more"]
        assert [m["id"] for m in page["messages"]] == expected[:100]
        assert all("thread" not in m for m in page["messages"])
        tail = await rev.call("read", limit=100)
        assert not tail["has_more"] and "thread" not in tail
        assert [m["id"] for m in tail["messages"]] == expected[100:]
        assert tail["messages"][0]["thread"] == thread


async def test_path_segments_are_encoded_and_normal_ids_round_trip(app, hub: Hub):
    """Untrusted IDs must never traverse to other hub routes, while normal IDs still work."""
    async with shims(hub, app, DEV, REV) as (dev, rev):
        thread = await pair(dev, rev)
        # Normal thread IDs round-trip cleanly.
        updated = await dev.call("update_thread", thread=thread, title="renamed")
        assert updated["id"] == thread and updated["title"] == "renamed"
        await dev.call("leave_thread", thread=thread)
        await dev.call("join_thread", thread=thread)
        # Path traversal must stay inside the intended endpoint (404, never ending the session).
        with pytest.raises(ToolFailed, match="not_found"):
            await dev.call("join_thread", thread="../sessions/end#")
        with pytest.raises(ToolFailed, match="not_found"):
            await dev.call("leave_thread", thread="../sessions/end#")
        with pytest.raises(ToolFailed, match="not_found"):
            await dev.call("update_thread", thread="../sessions/end#", title="x")
        # Empty and dot-segments are rejected before building a URL so httpx can't normalize them.
        for bad in ("", ".", ".."):
            with pytest.raises(ToolFailed, match="bad_arguments"):
                await dev.call("join_thread", thread=bad)
            with pytest.raises(ToolFailed, match="bad_arguments"):
                await dev.call("leave_thread", thread=bad)
            with pytest.raises(ToolFailed, match="bad_arguments"):
                await dev.call("update_thread", thread=bad, title="x")
            with pytest.raises(ToolFailed, match="bad_arguments"):
                await rev.call("get_blob", blob_id=bad)
        # Session is still alive after traversal attempts.
        assert (await dev.call("whoami"))["name"] == "developer"
        # get_blob traversal must not hit /v1/inbox and lease rev's unread message.
        with pytest.raises(ToolFailed, match="not_found"):
            await rev.call("get_blob", blob_id="../inbox?wait=false#")
        assert deliveries(hub) == []
        got = await rev.call("read", compact=True)
        assert [m["body"] for m in got["messages"]] == ["please review"]
