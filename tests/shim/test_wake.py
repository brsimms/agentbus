"""Push wake-ups, unit level: aggregation, unread batches, dropping notices
for messages already read, and the handshake adapter."""

import asyncio
import json

import pytest

from agentbus.shim.wake import ClientStdin, Notifier, notice_text


class FakeHub:
    def __init__(self) -> None:
        self.unread: dict[str, int] = {}  # thread -> unread count
        self.checks = 0

    async def request(self, method: str, path: str, **kw):
        assert (method, path, kw["params"]) == ("GET", "/v1/threads", {"mine": "true"})
        self.checks += 1
        return [{"id": t, "unread_count": n} for t, n in self.unread.items()]


def make(interval: float = 0.4, debounce: float = 0.05, reads=lambda: 0):
    hub = FakeHub()
    delivered: list[tuple[str, dict]] = []

    async def deliver(text: str, meta: dict) -> None:
        delivered.append((text, meta))

    n = Notifier(
        hub, deliver, interval_s=interval, reads_in_progress=reads, debounce_s=debounce,
        busy_retry_s=0.05,
    )  # fmt: skip
    return n, hub, delivered


def test_notice_text():
    assert notice_text(1, 1, ["lead"]) == "agentbus: 1 unread message, latest from lead"
    assert notice_text(3, 2, ["lead", "w1"]) == (
        "agentbus: 3 unread messages in 2 threads, latest from lead, w1"
    )
    assert notice_text(2, 1, []) == "agentbus: 2 unread messages"


async def test_idle_notice_wakes_promptly_after_a_recent_bus_call():
    hub = FakeHub()
    hub.unread = {"t1": 1}
    delivered = asyncio.Event()

    async def deliver(text: str, meta: dict) -> None:
        delivered.set()

    last_activity = asyncio.get_running_loop().time()
    notifier = Notifier(
        hub, deliver, interval_s=3, reads_in_progress=lambda: 0,
        last_activity=lambda: last_activity,
    )  # fmt: skip
    try:
        notifier.hint({"from": "lead", "thread": "t1"})
        await asyncio.wait_for(delivered.wait(), timeout=0.5)
    finally:
        await notifier.aclose()


async def test_burst_is_one_notice():
    n, hub, delivered = make()
    hub.unread = {"t1": 2, "t2": 1}
    for sender in ["lead", "w1", "lead"]:
        n.hint({"from": sender, "thread": "t1"})
    await asyncio.sleep(0.15)
    assert delivered == [
        ("agentbus: 3 unread messages in 2 threads, latest from lead, w1", {"unread": "3"})
    ]
    await n.aclose()


async def test_notices_resume_after_the_inbox_drains_and_respect_the_interval():
    n, hub, delivered = make(interval=0.35)
    hub.unread = {"t1": 1}
    n.hint({"from": "lead"})
    await asyncio.sleep(0.1)
    assert len(delivered) == 1
    hub.unread = {"t1": 3}
    n.hint({"from": "w1"})
    n.update_unread(3, 0)
    await asyncio.sleep(0.08)
    assert len(delivered) == 1

    n.update_unread(0, 0)
    hub.unread = {"t2": 1}
    n.hint({"from": "w2"})
    await asyncio.sleep(0.08)
    assert len(delivered) == 1  # cooldown also covers a new batch
    await asyncio.sleep(0.25)
    assert [t for t, _ in delivered] == [
        "agentbus: 1 unread message, latest from lead",
        "agentbus: 1 unread message, latest from w2",
    ]
    await n.aclose()


async def test_unread_delivery_remains_one_batch_even_after_cooldown():
    n, hub, delivered = make(interval=0.05)
    hub.unread = {"t1": 1}
    n.hint({"from": "lead"})
    await asyncio.sleep(0.12)
    assert len(delivered) == 1
    hub.unread = {"t1": 3}
    n.hint({"from": "w1"})
    n.update_unread(3, 0)
    await asyncio.sleep(0.15)
    assert len(delivered) == 1 and hub.checks == 1
    await n.aclose()


async def test_reconnect_rechecks_backlog_after_potentially_missing_a_drain():
    n, hub, delivered = make(interval=0.05)
    hub.unread = {"t1": 1}
    n.check()
    await asyncio.sleep(0.12)
    n.check()
    await asyncio.sleep(0.12)
    assert len(delivered) == 2 and hub.checks == 2
    await n.aclose()


async def test_released_messages_from_membership_or_lease_can_start_first_notice():
    n, hub, delivered = make()
    n.update_unread(2, 2)
    await asyncio.sleep(0.12)
    assert hub.checks == 0
    hub.unread = {"t1": 2}
    n.update_unread(2, 0)
    await asyncio.sleep(0.12)
    assert delivered == [("agentbus: 2 unread messages", {"unread": "2"})]
    await n.aclose()


async def test_no_notice_when_already_read():
    n, hub, delivered = make()
    hub.unread = {}  # the agent read them before the notice was due
    n.hint({"from": "lead"})
    await asyncio.sleep(0.15)
    assert delivered == [] and hub.checks == 1
    # and no reminders without new messages
    await asyncio.sleep(0.5)
    assert hub.checks == 1
    await n.aclose()


async def test_no_notice_while_a_read_is_running():
    running = [1]
    n, hub, delivered = make(reads=lambda: running[0])
    hub.unread = {"t1": 1}
    n.hint({"from": "lead"})
    await asyncio.sleep(0.2)
    assert delivered == [] and hub.checks == 0  # postponed, not even checked
    hub.unread = {}  # that read returned the message
    running[0] = 0
    await asyncio.sleep(0.15)
    assert delivered == [] and hub.checks == 1
    await n.aclose()


async def test_check_without_hint_finds_missed_messages():
    n, hub, delivered = make()
    hub.unread = {"t1": 1}
    n.check()
    await asyncio.sleep(0.15)
    assert delivered == [("agentbus: 1 unread message", {"unread": "1"})]
    await n.aclose()


async def test_failed_delivery_is_logged_not_raised():
    n, hub, _ = make()

    async def broken(text, meta):
        raise RuntimeError("Codex session id not known yet")

    n.deliver = broken
    hub.unread = {"t1": 1}
    n.hint({"from": "lead"})
    await asyncio.sleep(0.15)
    assert n.sent == []
    hub.unread = {"t1": 2}
    n.deliver = make()[0].deliver  # a later notice still works
    n.hint({"from": "w1"})
    await asyncio.sleep(0.15)
    assert n.sent == ["agentbus: 2 unread messages, latest from w1"]
    await n.aclose()


# handshake adapter


class Lines:
    def __init__(self, msgs: list[dict]) -> None:
        self.lines = [json.dumps(m) + "\n" for m in msgs]

    def __aiter__(self):
        return self

    async def __anext__(self) -> str:
        if not self.lines:
            raise StopAsyncIteration
        return self.lines.pop(0)


async def drain(stdin) -> list[dict]:
    return [json.loads(line) async for line in stdin]


DISCOVER = {"jsonrpc": "2.0", "id": "probe-1", "method": "server/discover", "params": {}}
INIT = {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}}


async def test_claude_push_refuses_discover():
    replies: list[str] = []

    async def reply(frame: str) -> None:
        replies.append(frame)

    stdin = ClientStdin(Lines([DISCOVER, INIT]), refuse_discover=True, reply=reply)
    assert [m["method"] for m in await drain(stdin)] == ["initialize"]
    assert [json.loads(r) for r in replies] == [
        {
            "jsonrpc": "2.0",
            "id": "probe-1",
            "error": {"code": -32601, "message": "Method not found"},
        }
    ]


async def test_without_claude_push_discover_passes_through():
    stdin = ClientStdin(Lines([DISCOVER, INIT]), refuse_discover=False)
    assert [m["method"] for m in await drain(stdin)] == ["server/discover", "initialize"]


@pytest.mark.parametrize(
    "meta",
    [
        {"threadId": "01a1-thread"},
        {"x-codex-turn-metadata": {"thread_id": "01a1-thread"}},
    ],
)
async def test_codex_thread_id_is_learned_from_tool_calls(meta):
    seen: list[tuple[str, str]] = []
    call = {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "join", "arguments": {}, "_meta": meta}}  # fmt: skip
    stdin = ClientStdin(
        Lines([INIT, call]),
        refuse_discover=False,
        on_thread_id=lambda t, n, i: seen.append((t, n, i)),
    )
    assert len(await drain(stdin)) == 2
    assert seen == [("01a1-thread", "join", 3)]


@pytest.mark.parametrize("drained", [False, True])
async def test_hint_during_delivery_only_follows_up_on_a_new_batch(drained):
    n, hub, delivered = make(interval=0.3)
    gate = asyncio.Event()
    inner = n.deliver

    async def slow(text, meta):
        await gate.wait()
        await inner(text, meta)

    n.deliver = slow
    hub.unread = {"t1": 1}
    n.hint({"from": "first"})
    await asyncio.sleep(0.1)  # the first notice is now blocked in delivery
    if drained:
        n.update_unread(0, 0)
    hub.unread = {"t1": 1 if drained else 2}
    n.hint({"from": "second"})
    gate.set()
    await asyncio.sleep(0.6)  # past the interval
    expected = ["agentbus: 1 unread message, latest from first"]
    if drained:
        expected.append("agentbus: 1 unread message, latest from second")
    assert [t for t, _ in delivered] == expected
    await n.aclose()


async def test_hint_during_unread_check_gets_a_follow_up():
    """The check's snapshot can predate a hint that arrives while it runs. A
    zero count must not swallow that hint."""
    n, hub, delivered = make(interval=0.3)
    gate = asyncio.Event()
    request = hub.request

    async def slow_request(*a, **kw):
        result = await request(*a, **kw)  # snapshot taken now: nothing unread
        await gate.wait()
        return result

    hub.request = slow_request
    hub.unread = {}
    n.hint({"from": "first"})
    await asyncio.sleep(0.1)  # the check has its (empty) snapshot and is paused
    hub.unread = {"t1": 1}
    n.hint({"from": "second"})  # committed after the snapshot
    gate.set()
    await asyncio.sleep(0.3)
    assert [t for t, _ in delivered] == ["agentbus: 1 unread message, latest from second"]
    await n.aclose()


async def test_codex_queue_child_is_killed_on_cancel(tmp_path):
    from agentbus.shim.wake import codex_queue

    pidfile = tmp_path / "pid"
    fake = tmp_path / "codex"
    fake.write_text(f"#!/bin/sh\necho $$ > {pidfile}\nexec sleep 30\n")
    fake.chmod(0o755)
    task = asyncio.create_task(codex_queue(str(fake), "t", "notice"))
    for _ in range(100):
        if pidfile.exists() and pidfile.read_text().strip():
            break
        await asyncio.sleep(0.02)
    pid = int(pidfile.read_text())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    import os

    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)  # gone (killed and reaped)


async def test_failed_unread_check_retries_after_the_interval():
    n, hub, delivered = make(interval=0.3)
    request = hub.request
    fail = [True]

    async def flaky(*a, **kw):
        if fail[0]:
            from agentbus.shim.client import HubUnavailable

            raise HubUnavailable("down")
        return await request(*a, **kw)

    hub.request = flaky
    hub.unread = {"t1": 1}
    n.hint({"from": "lead"})
    await asyncio.sleep(0.15)
    assert delivered == []
    fail[0] = False
    await asyncio.sleep(0.35)
    assert [t for t, _ in delivered] == ["agentbus: 1 unread message, latest from lead"]
    await n.aclose()


async def test_stopped_notifier_sends_nothing():
    """A switch/re-join stops the old session's notifier."""
    n, hub, delivered = make()
    hub.unread = {"t1": 1}
    n.hint({"from": "sender-in-old-group"})
    n.stop()
    await asyncio.sleep(0.15)
    assert delivered == [] and hub.checks == 0


async def test_notifier_goes_quiet_when_the_session_changes_mid_check():
    n, hub, delivered = make()
    hub.token = "session-a"
    n.token = "session-a"
    request = hub.request

    async def switching(*a, **kw):
        hub.token = "session-b"  # the shim switched identity while we were checking
        return await request(*a, **kw)

    hub.request = switching
    hub.unread = {"t1": 1}
    n.hint({"from": "old"})
    await asyncio.sleep(0.15)
    assert delivered == []


async def test_external_session_end_stops_an_in_flight_notice():
    """The hub ends the session (revoke, replaced elsewhere) while a check is
    in flight. The local token doesn't change, so the listener must stop the notifier."""
    from agentbus.shim.wake import InboxListener

    n, hub, delivered = make()
    hub.token = n.token = "tok"
    gate = asyncio.Event()
    request = hub.request

    async def slow_request(*a, **kw):
        result = await request(*a, **kw)
        await gate.wait()
        return result

    hub.request = slow_request
    hub.unread = {"t1": 1}

    class Scripted(InboxListener):
        async def _events(self):
            yield "hello", {}
            await asyncio.sleep(0.1)  # the hello's unread check is now in flight
            yield "error", {"error": "session_ended"}

    await Scripted(hub, n, "tok", "reader").run()  # returns on the error frame
    assert hub.checks == 1  # the check really was in flight
    gate.set()
    await asyncio.sleep(0.1)
    assert delivered == []


# deferral while the agent is active


async def test_active_agent_defers_the_notice_until_quiet():
    activity = [asyncio.get_running_loop().time()]  # the agent just made a bus call
    n, hub, delivered = make(debounce=0.05)
    n.last_activity, n.quiet_s = (lambda: activity[0]), 0.4
    hub.unread = {"t1": 1}
    n.hint({"from": "lead"})
    await asyncio.sleep(0.2)
    assert delivered == [] and hub.checks == 0  # deferred, not checked yet
    hub.unread = {"t1": 3}
    n.hint({"from": "w1"})  # more arrive meanwhile: aggregated
    await asyncio.sleep(0.4)
    assert delivered == [("agentbus: 3 unread messages, latest from lead, w1", {"unread": "3"})]
    await n.aclose()


async def test_activity_during_deferral_extends_it_and_reading_cancels_it():
    loop = asyncio.get_running_loop()
    activity = [loop.time()]
    n, hub, delivered = make(debounce=0.05)
    n.last_activity, n.quiet_s = (lambda: activity[0]), 0.3
    hub.unread = {"t1": 1}
    n.hint({"from": "lead"})
    await asyncio.sleep(0.2)
    activity[0] = loop.time()  # still working
    await asyncio.sleep(0.2)
    assert delivered == []  # the quiet period restarted
    hub.unread = {}  # it read the message itself
    await asyncio.sleep(0.3)
    assert delivered == [] and hub.checks == 1  # checked once quiet: nothing to say
    await n.aclose()


async def test_activity_during_the_unread_check_defers_again():
    """The agent makes a bus call (e.g. reads) while the check is in flight; the
    snapshot may be stale, so don't send; check again after it's quiet."""
    loop = asyncio.get_running_loop()
    activity = [None]
    n, hub, delivered = make(debounce=0.05)
    n.last_activity, n.quiet_s = (lambda: activity[0]), 0.3
    request = hub.request

    async def racing(*a, **kw):
        result = await request(*a, **kw)  # snapshot: 1 unread
        activity[0] = loop.time()  # meanwhile the agent reads it
        hub.unread = {}
        return result

    hub.request = racing
    hub.unread = {"t1": 1}
    n.hint({"from": "lead"})
    await asyncio.sleep(0.6)
    assert delivered == []  # not sent from the stale snapshot; the recheck found nothing
    assert hub.checks == 2
    await n.aclose()


async def test_activity_during_the_check_still_notifies_once_quiet_if_unread():
    """The deferred work survives: no new hint is needed for the eventual notice."""
    loop = asyncio.get_running_loop()
    activity = [None]
    n, hub, delivered = make(debounce=0.05)
    n.last_activity, n.quiet_s = (lambda: activity[0]), 0.3
    request = hub.request
    first = [True]

    async def racing(*a, **kw):
        result = await request(*a, **kw)
        if first[0]:
            first[0] = False
            activity[0] = loop.time()  # the agent did something else, didn't read
        return result

    hub.request = racing
    hub.unread = {"t1": 1}
    n.hint({"from": "lead"})
    await asyncio.sleep(0.15)
    assert delivered == []  # not sent from the racing snapshot
    await asyncio.sleep(0.4)
    assert delivered == [("agentbus: 1 unread message, latest from lead", {"unread": "1"})]
    await n.aclose()


async def test_listener_rearms_only_from_own_delivery_events():
    from agentbus.shim.wake import InboxListener

    n, hub, delivered = make(interval=0.05)
    hub.token = n.token = "tok"
    hub.unread = {"first": 1}

    class Scripted(InboxListener):
        async def _events(self):
            yield "hello", {}
            await asyncio.sleep(0.12)
            assert len(delivered) == 1
            yield "delivery", {"identity": "someone-else", "unread": 0, "leased": 0}
            yield "inbox", {"from": "peer"}
            await asyncio.sleep(0.12)
            assert len(delivered) == 1

            yield "delivery", {"identity": "reader", "unread": 0, "leased": 0}
            hub.unread = {"new": 1}
            yield "delivery", {"identity": "reader", "unread": 1, "leased": 0}
            yield "inbox", {"from": "peer"}
            await asyncio.sleep(0.12)
            assert len(delivered) == 2
            yield "error", {"error": "session_ended"}

    try:
        await Scripted(hub, n, "tok", "reader").run()
        assert [t for t, _ in delivered] == [
            "agentbus: 1 unread message",
            "agentbus: 1 unread message, latest from peer",
        ]
    finally:
        await n.aclose()
