"""The activity aggregates behind the Explore page, and the
`delivery` stream frame carrying an identity's unread count."""

import asyncio

import pytest

from agentbus.clock import FakeClock
from agentbus.hub import sweeper
from agentbus.hub.state import Hub
from tests.helpers import ADMIN, SECRET_B, assert_error, bearer, join, read, send

SECRET_C = "secret-c-0123456789abcdefghijklmnopqrstuvwxyz"
HOUR = 3600


async def _activity(client, **params) -> dict:
    r = await client.get("/v1/admin/activity", params={"group": "default", **params}, headers=ADMIN)
    assert r.status_code == 200, r.text
    return r.json()


async def _series(client, **params) -> dict:
    r = await client.get(
        "/v1/admin/activity/series", params={"group": "default", **params}, headers=ADMIN
    )
    assert r.status_code == 200, r.text
    return r.json()


def _pair(data: dict, a: str, b: str) -> dict | None:
    """The undirected pair of a and b, in either order."""
    a, b = sorted((a, b))
    return next((p for p in data["pairs"] if (p["a"], p["b"]) == (a, b)), None)


# the aggregate


async def test_edges_fan_replies_out_to_the_participants_at_the_time(client, hub, clock):
    dev = await join(client, "dev")
    rev = await join(client, "rev", secret=SECRET_B)
    third = await join(client, "third", secret=SECRET_C)
    t = (await send(client, dev, "please review", to="rev", kind="request"))["thread"]
    await send(client, rev, "on it", thread=t)  # a reply: edge rev -> dev
    await send(client, dev, "thanks", thread=t)  # edge dev -> rev
    clock.advance(1)
    r = await client.post(f"/v1/threads/{t}/participants", headers=bearer(third))
    assert r.status_code == 200, r.text
    await send(client, rev, "done", thread=t, kind="findings")  # now to dev and third
    data = await _activity(client)
    assert data["total"] == 4
    # one undirected entry per pair, both directions summed
    pair = _pair(data, "dev", "rev")
    assert pair.pop("first_at") <= pair.pop("last_at")
    assert pair == {
        "a": "dev", "b": "rev", "count": 4, "from_a": 2, "from_b": 2, "threads": [t],
        "kinds": {"request": 1, "": 2, "findings": 1},
    }  # fmt: skip
    third_pair = _pair(data, "rev", "third")  # one way: only the reply after it joined
    assert (third_pair["a"], third_pair["from_a"], third_pair["from_b"]) == ("rev", 1, 0)
    assert _pair(data, "dev", "third") is None
    assert all(p["a"] < p["b"] for p in data["pairs"]) and len(data["pairs"]) == 2
    agents = {a["name"]: a for a in data["agents"]}
    assert (agents["dev"]["sent"], agents["dev"]["received"]) == (2, 2)
    assert (agents["third"]["sent"], agents["third"]["received"]) == (0, 1)
    assert data["kinds"] == {"": 2, "request": 1, "findings": 1}
    assert data["threads"] == [{"id": t, "title": None, "status": "open", "count": 4,
                                "last_activity": data["threads"][0]["last_activity"],
                                "participants": ["dev", "rev", "third"]}]  # fmt: skip
    last = data["last_message"]
    assert (last["from"], last["to"], last["kind"], last["preview"]) == (
        "rev", None, "findings", "done")  # fmt: skip
    assert last["thread"] == t


async def test_unread_and_leased_per_recipient(client, hub: Hub):
    dev = await join(client, "dev")
    rev = await join(client, "rev", secret=SECRET_B)
    await send(client, dev, "one", to="rev")
    await send(client, dev, "two", to="rev")
    agents = {a["name"]: a for a in (await _activity(client))["agents"]}
    assert (agents["rev"]["unread"], agents["rev"]["leased"]) == (2, 0)
    assert agents["dev"]["unread"] == 0
    got = await read(client, rev, limit=1)
    agents = {a["name"]: a for a in (await _activity(client))["agents"]}
    assert (agents["rev"]["unread"], agents["rev"]["leased"]) == (2, 1)
    await client.post(f"/v1/deliveries/{got['delivery_id']}/ack", headers=bearer(rev))
    agents = {a["name"]: a for a in (await _activity(client))["agents"]}
    assert (agents["rev"]["unread"], agents["rev"]["leased"]) == (1, 0)
    assert agents["rev"]["active"] is True and agents["rev"]["listening"] is False


async def test_windows(client, hub: Hub, clock: FakeClock):
    dev = await join(client, "dev")
    await join(client, "rev", secret=SECRET_B)
    await send(client, dev, "early", to="rev")
    clock.advance(2 * HOUR)
    dev = await join(client, "dev")
    await join(client, "rev", secret=SECRET_B)
    await send(client, dev, "late", to="rev", kind="note")
    now = hub.repo.now()
    recent = await _activity(client, since=hub.repo.ago(HOUR))
    assert recent["total"] == 1 and recent["kinds"] == {"note": 1}
    assert recent["window"] == {"since": hub.repo.ago(HOUR), "until": now}
    assert (await _activity(client))["total"] == 2  # no since: everything
    early = await _activity(client, until=hub.repo.ago(HOUR))
    assert early["total"] == 1 and early["last_message"]["preview"] == "early"
    # times with an offset are normalized
    from datetime import timedelta, timezone

    from agentbus.clock import from_iso

    local = from_iso(hub.repo.ago(HOUR)).astimezone(timezone(timedelta(hours=2))).isoformat()
    assert "+02:00" in local
    assert (await _activity(client, since=local))["window"]["since"] == hub.repo.ago(HOUR)
    for params, error in [
        ({"since": "yesterday"}, "invalid_time"),
        ({"since": now, "until": now}, "invalid_window"),
        ({"since": "2020-01-01T00:00:00Z"}, "window_too_large"),
    ]:
        r = await client.get("/v1/admin/activity", params={"group": "default", **params},
                             headers=ADMIN)  # fmt: skip
        assert_error(r, 422, error)
    r = await client.get("/v1/admin/activity", params={"group": "nope"}, headers=ADMIN)
    assert_error(r, 404, "group_not_found")


async def test_activity_series_and_thread_filters_share_inclusive_millisecond_bounds(
    client, hub: Hub, clock: FakeClock
):
    sender = await join(client, "sender")
    await join(client, "recipient", secret=SECRET_B)
    other = await join(client, "sender", group="other")
    await join(client, "recipient", group="other", secret=SECRET_B)
    thread = (await send(client, sender, "before", to="recipient", kind="outside"))["thread"]
    clock.advance(0.001)
    since = hub.repo.now()
    lower = await send(client, sender, "lower", thread=thread)
    await send(client, other, "another group", to="recipient")
    clock.advance(0.001)
    until = hub.repo.now()
    upper = await send(client, sender, "upper", thread=thread)
    clock.advance(0.001)
    await send(client, sender, "after", thread=thread, kind="outside")

    bounds = {"since": since, "until": until}
    data = await _activity(client, **bounds)
    assert data["total"] == 2
    assert [r["id"] for r in data["recent"]] == [lower["message_id"], upper["message_id"]]
    assert data["last_message"]["id"] == upper["message_id"] and data["seq"] == upper["seq"]
    counts = await _series(client, **bounds, bucket=1)
    assert sum(r["total"] for r in counts["buckets"]) == 2
    assert [r["by_thread"] for r in counts["buckets"] if r["total"]] == [{thread: 2}]

    params = {"group": "default", **bounds}
    response = await client.get("/v1/admin/threads", headers=ADMIN, params=params)
    assert response.status_code == 200, response.text
    assert [(row["id"], row["in_range"]) for row in response.json()] == [(thread, 2)]
    outside = await client.get(
        "/v1/admin/threads", headers=ADMIN, params=params | {"kind": "outside"}
    )
    assert outside.status_code == 200, outside.text
    assert outside.json() == []


async def test_agent_entries_carry_the_panel_stats(client, hub: Hub, clock: FakeClock):
    """joined_at, last_sent, last_received and threads in the window."""
    dev = await join(client, "dev")
    dev_joined = hub.repo.now()
    clock.advance(10)
    rev = await join(client, "rev", secret=SECRET_B)
    await join(client, "third", secret=SECRET_C)
    t1 = (await send(client, dev, "one", to="rev"))["thread"]
    sent_one = hub.repo.now()
    clock.advance(2 * HOUR)
    dev = await join(client, "dev")
    rev = await join(client, "rev", secret=SECRET_B)
    t2 = (await send(client, rev, "two", to="dev"))["thread"]
    sent_two = hub.repo.now()
    agents = {a["name"]: a for a in (await _activity(client))["agents"]}
    assert agents["dev"]["joined_at"] == dev_joined  # the identity's creation, not this session
    assert (agents["dev"]["last_sent"], agents["dev"]["last_received"]) == (sent_one, sent_two)
    assert (agents["rev"]["last_sent"], agents["rev"]["last_received"]) == (sent_two, sent_one)
    assert agents["dev"]["threads"] == 2
    assert t1 != t2
    third = agents["third"]  # joined, silent
    assert (third["threads"], third["last_sent"], third["last_received"]) == (0, None, None)
    # a window: only what happened in it
    recent = {a["name"]: a for a in (await _activity(client, since=hub.repo.ago(HOUR)))["agents"]}
    assert (recent["dev"]["last_sent"], recent["dev"]["last_received"]) == (None, sent_two)
    assert (recent["dev"]["threads"], recent["rev"]["threads"]) == (1, 1)


async def test_a_retired_name_and_its_successor_are_one_agent(client, hub: Hub, clock):
    """A retired identity frees its name; a new identity can take it. Explore keys nodes by
    name, so the two are one agent and one pair, never a duplicate or a self pair."""
    dev = await join(client, "dev")
    await join(client, "rev", secret=SECRET_B)
    await send(client, dev, "old", to="rev")
    r = await client.post("/v1/admin/identities/default/dev/retire", headers=ADMIN)
    assert r.status_code == 200, r.text
    clock.advance(5)
    dev = await join(client, "dev", secret=SECRET_C)
    new_joined = hub.repo.now()
    await send(client, dev, "new", to="rev")
    data = await _activity(client)
    devs = [a for a in data["agents"] if a["name"] == "dev"]
    assert len(devs) == 1
    assert (devs[0]["sent"], devs[0]["joined_at"], devs[0]["active"]) == (2, new_joined, True)
    assert devs[0]["unread"] == 0  # the live identity's count
    assert [(p["a"], p["b"], p["count"], p["from_a"]) for p in data["pairs"]] == [
        ("dev", "rev", 2, 2)
    ]


async def test_an_empty_group(client, hub: Hub):
    await client.post("/v1/admin/groups", json={"name": "quiet"}, headers=ADMIN)
    r = await client.get("/v1/admin/activity", params={"group": "quiet"}, headers=ADMIN)
    data = r.json()
    assert (data["total"], data["agents"], data["pairs"], data["threads"]) == (0, [], [], [])
    assert data["kinds"] == {} and data["last_message"] is None
    r = await client.get("/v1/admin/activity/series", params={"group": "quiet"}, headers=ADMIN)
    assert r.status_code == 200 and sum(b["total"] for b in r.json()["buckets"]) == 0


async def test_a_thread_archived_mid_window_drops_its_messages_keeps_its_events(client, hub):
    dev = await join(client, "dev")
    await join(client, "rev", secret=SECRET_B)
    t = (await send(client, dev, "gone soon", to="rev"))["thread"]
    await send(client, dev, "stays", to="rev")
    await client.patch(f"/v1/threads/{t}", json={"status": "closed"}, headers=bearer(dev))
    r = await client.post("/v1/admin/archive", json={"threads": [t], "dump": False},
                          headers=ADMIN)  # fmt: skip
    assert r.json()["status"] == "deleted"
    data = await _activity(client)
    assert data["total"] == 1 and [x["id"] for x in data["threads"]] != [t]
    events = await client.get("/v1/admin/events", params={"thread": t}, headers=ADMIN)
    assert events.json()["events"]  # the audit log keeps them


# the series


async def test_series_buckets(client, hub: Hub, clock: FakeClock):
    dev = await join(client, "dev")
    rev = await join(client, "rev", secret=SECRET_B)
    t = (await send(client, dev, "a", to="rev"))["thread"]
    clock.advance(10 * 60)
    await send(client, rev, "b", thread=t)
    await send(client, dev, "c", to="rev")
    data = await _series(client, since=hub.repo.ago(HOUR))
    assert data["bucket_s"] == 60  # an hour fits in 60 one-minute buckets
    assert 60 <= len(data["buckets"]) <= 62
    totals = [b["total"] for b in data["buckets"]]
    assert sum(totals) == 3 and totals.count(0) >= len(totals) - 2  # zeros included
    full = [b for b in data["buckets"] if b["total"]]
    assert full[0]["by_thread"] == {t: 1} and full[0]["by_sender"] == {"dev": 1}
    assert full[-1]["by_sender"] == {"rev": 1, "dev": 1}
    assert data["buckets"] == sorted(data["buckets"], key=lambda b: b["ts"])
    # the hub picks bigger buckets for bigger windows, keeping the count bounded
    week = await _series(client, since=hub.repo.ago(7 * 86400))
    assert week["bucket_s"] == 3600 and len(week["buckets"]) <= 300
    every = await _series(client)  # no since: from the first message
    assert sum(b["total"] for b in every["buckets"]) == 3
    assert (await _series(client, since=hub.repo.ago(HOUR), bucket=600))["bucket_s"] == 600
    r = await client.get(
        "/v1/admin/activity/series",
        params={"group": "default", "since": hub.repo.ago(7 * 86400), "bucket": 60},
        headers=ADMIN,
    )
    assert_error(r, 422, "too_many_buckets")


# the delivery frame


@pytest.fixture
async def frames(hub: Hub):
    """Collect `delivery` frames from the default group's stream, checking each one is
    published outside any transaction (after commit)."""
    seen: list[dict] = []
    in_tx: list[bool] = []
    real = hub.publish

    def publish(group_id, event, data, identity_ids=None):
        if event == "delivery":
            in_tx.append(hub.db.conn().in_transaction)
            seen.append(data)
        real(group_id, event, data, identity_ids)

    hub.publish = publish  # type: ignore[method-assign]
    yield seen
    hub.publish = real  # type: ignore[method-assign]
    assert not any(in_tx), "a delivery frame was published inside a transaction"


def _last(frames: list[dict], name: str) -> tuple[int, int]:
    f = [x for x in frames if x["identity"] == name][-1]
    return f["unread"], f["leased"]


async def test_delivery_frames_follow_the_counts(client, hub: Hub, clock: FakeClock, frames):
    dev = await join(client, "dev")
    rev = await join(client, "rev", secret=SECRET_B)
    await send(client, dev, "one", to="rev")
    assert _last(frames, "rev") == (1, 0)  # sent
    got = await read(client, rev)
    assert _last(frames, "rev") == (1, 1)  # leased
    await client.post(f"/v1/deliveries/{got['delivery_id']}/ack", headers=bearer(rev))
    assert _last(frames, "rev") == (0, 0)  # acked
    await send(client, dev, "two", to="rev")
    got = await read(client, rev)
    await client.post(f"/v1/deliveries/{got['delivery_id']}/cancel", headers=bearer(rev))
    assert _last(frames, "rev") == (1, 0)  # cancelled
    await read(client, rev)
    assert _last(frames, "rev") == (1, 1)
    clock.advance(hub.config.delivery_lease_s + 1)
    n = len(frames)
    assert sweeper.report_expired_deliveries(hub) == 1
    assert len(frames) == n + 1 and _last(frames, "rev") == (1, 0)  # expired
    got = await read(client, rev := await join(client, "rev", secret=SECRET_B))
    assert _last(frames, "rev") == (1, 1)
    await client.post("/v1/sessions/end", headers=bearer(rev))
    await asyncio.sleep(0)
    assert _last(frames, "rev") == (1, 0)  # the session end cancelled the lease
    assert all(set(f) == {"identity", "unread", "leased"} for f in frames)


async def test_the_delivery_frame_reaches_the_group_stream(client, hub: Hub):
    from agentbus.hub.routes.stream import _events
    from tests.test_ui_backend import _frame

    dev = await join(client, "dev")
    await join(client, "rev", secret=SECRET_B)
    gen = _events(hub, hub.repo.get_group("default").id, {"group": "default"})  # type: ignore[union-attr]
    assert (await _frame(gen))[0] == "hello"
    await send(client, dev, "hi", to="rev")
    seen = []
    for _ in range(4):
        event, data = await _frame(gen)
        seen.append((event, data))
        if event == "delivery":
            break
    assert ("delivery", {"identity": "rev", "unread": 1, "leased": 0}) in seen
    await gen.aclose()


async def test_humans_have_no_unread_count_and_no_frames(client, hub: Hub, frames):
    """Humans never ack, so a count would only grow."""
    await join(client, "dev")
    r = await client.post("/v1/admin/messages", headers=ADMIN, json={
        "as": {"group": "default", "name": "boss"}, "body": "status?", "to": "dev"})  # fmt: skip
    t = r.json()["thread"]
    dev = await join(client, "dev")
    await send(client, dev, "all good", thread=t)  # a reply: boss is a recipient
    agents = {a["name"]: a for a in (await _activity(client))["agents"]}
    assert agents["boss"]["origin"] == "human"
    assert (agents["boss"]["unread"], agents["boss"]["leased"]) == (None, None)
    assert agents["boss"]["received"] == 1 and agents["dev"]["unread"] == 1
    assert {f["identity"] for f in frames} == {"dev"}


# ordering, windows and removals


async def test_joining_leaving_and_archiving_threads_publish_counts(client, hub: Hub, frames):
    """Anything that changes which threads count for an identity publishes."""
    dev = await join(client, "dev")
    rev = await join(client, "rev", secret=SECRET_B)
    t = (await send(client, dev, "one", to="rev"))["thread"]
    assert _last(frames, "rev") == (1, 0)
    await client.delete(f"/v1/threads/{t}/participants/me", headers=bearer(rev))
    assert _last(frames, "rev") == (0, 0)  # left
    await client.post(f"/v1/threads/{t}/participants", headers=bearer(rev))
    assert _last(frames, "rev") == (1, 0)  # back
    await client.patch(f"/v1/threads/{t}", json={"status": "closed"}, headers=bearer(dev))
    r = await client.post("/v1/admin/archive", json={"threads": [t]}, headers=ADMIN)
    assert r.json()["status"] == "archived"
    assert _last(frames, "rev") == (0, 0)  # archived
    agents = {a["name"]: a for a in (await _activity(client))["agents"]}
    assert agents["rev"]["unread"] == 0


async def test_count_frames_are_never_overtaken_by_older_counts(client, hub: Hub, frames,
                                                                 monkeypatch):  # fmt: skip
    """An ack that read its count (0) before a concurrent send committed must not
    publish after the send's newer count (1)."""
    import threading

    from agentbus.hub import activity

    dev = await join(client, "dev")
    rev = await join(client, "rev", secret=SECRET_B)
    t = (await send(client, dev, "one", to="rev"))["thread"]
    got = await read(client, rev)
    reached, go = threading.Event(), threading.Event()
    real, gate = activity._unread, {"armed": True}

    def slow_unread(c, ids, now):
        out = real(c, ids, now)
        if gate.pop("armed", False):  # the ack's count: computed, then held before publishing
            reached.set()
            go.wait(5)
        return out

    monkeypatch.setattr(activity, "_unread", slow_unread)
    ack = asyncio.create_task(
        client.post(f"/v1/deliveries/{got['delivery_id']}/ack", headers=bearer(rev)))  # fmt: skip
    while not reached.is_set():
        await asyncio.sleep(0.01)
    sending = asyncio.create_task(send(client, dev, "two", thread=t))
    await asyncio.sleep(0.3)  # the send commits, then waits for the publish lock
    go.set()
    await ack
    await sending
    agents = {a["name"]: a for a in (await _activity(client))["agents"]}
    assert agents["rev"]["unread"] == 1
    assert _last(frames, "rev") == (1, 0)  # the newest count is the last one published


async def test_series_never_exceeds_its_bucket_limit(client, hub: Hub, clock: FakeClock):
    """An aligned window can span one more bucket than span/size."""
    from agentbus.clock import to_iso

    dev = await join(client, "dev")
    await join(client, "rev", secret=SECRET_B)
    await send(client, dev, "x", to="rev")
    end = clock.now().replace(second=0, microsecond=0)
    from datetime import timedelta

    since, until = to_iso(end - timedelta(minutes=300)), to_iso(end)
    r = await client.get("/v1/admin/activity/series", headers=ADMIN, params={
        "group": "default", "since": since, "until": until, "bucket": 60})  # fmt: skip
    assert_error(r, 422, "too_many_buckets")  # 301 aligned one-minute buckets
    auto = await _series(client, since=since, until=until)
    assert len(auto["buckets"]) <= 300 and auto["bucket_s"] == 300


async def test_archive_counts_are_published_even_if_the_rename_fails(client, hub, frames,
                                                                    monkeypatch):  # fmt: skip
    """Published right after the commit, before the fallible rename."""
    from agentbus.hub import archive as archive_mod

    dev = await join(client, "dev")
    await join(client, "rev", secret=SECRET_B)
    t = (await send(client, dev, "one", to="rev"))["thread"]
    await client.patch(f"/v1/threads/{t}", json={"status": "closed"}, headers=bearer(dev))
    assert _last(frames, "rev") == (1, 0)

    def failing(src, dst):
        raise OSError("rename failed")

    monkeypatch.setattr(archive_mod.os, "replace", failing)
    with pytest.raises(OSError):
        archive_mod.archive(hub, None, False, threads=[t])
    assert _last(frames, "rev") == (0, 0)  # committed, and said so


async def test_an_all_time_series_stays_within_the_limit_for_any_span(client, hub):
    """With no `since`, the span is unbounded; the bucket size grows instead."""
    dev = await join(client, "dev")
    await join(client, "rev", secret=SECRET_B)
    await send(client, dev, "x", to="rev")
    data = await _series(client, until="2055-01-01T00:00:00Z")
    assert len(data["buckets"]) <= 300 and data["bucket_s"] % 86400 == 0
    assert sum(b["total"] for b in data["buckets"]) == 1


async def test_the_snapshot_says_which_messages_it_counts(client, hub: Hub, clock: FakeClock):
    """`seq` marks the newest message an aggregate reflects, and `recent` is
    the window's latest messages from the same snapshot, oldest first."""
    dev = await join(client, "dev")
    await join(client, "rev", secret=SECRET_B)
    old = await send(client, dev, "old\nsecond line", to="rev", kind="note")
    clock.advance(2 * HOUR)
    dev = await join(client, "dev")
    await join(client, "rev", secret=SECRET_B)
    new = await send(client, dev, "new", to="rev")
    data = await _activity(client, since=hub.repo.ago(HOUR))
    assert data["seq"] == new["seq"] and (await _series(client))["seq"] == new["seq"]
    assert [m["id"] for m in data["recent"]] == [new["message_id"]]  # only the window
    whole = await _activity(client)
    assert [m["id"] for m in whole["recent"]] == [old["message_id"], new["message_id"]]
    first = whole["recent"][0]
    assert (first["from"], first["to"], first["kind"], first["preview"]) == (
        "dev", "rev", "note", "old")  # fmt: skip
    assert "body" not in first


async def test_the_watermark_and_open_threads_describe_the_counted_snapshot(client, hub, clock):
    """A message after `until` is in the database but not counted, so the watermark
    must not include it; open threads are the group's, for the Explore tile."""
    dev = await join(client, "dev")
    await join(client, "rev", secret=SECRET_B)
    early = await send(client, dev, "early", to="rev")
    cut = hub.repo.now()
    clock.advance(1)
    late = await send(client, dev, "late", to="rev")
    data = await _activity(client, until=cut)
    assert data["total"] == 1 and data["seq"] == early["seq"] < late["seq"]
    assert (await _series(client, until=cut))["seq"] == early["seq"]
    assert set(data["open_threads"]) == {early["thread"], late["thread"]}


async def test_archives_announce_removed_threads_after_commit(client, hub: Hub, monkeypatch):
    """Live views learn that threads went (one frame per group, after the commit,
    before the fallible rename)."""
    from agentbus.hub import archive as archive_mod

    dev = await join(client, "dev")
    await join(client, "rev", secret=SECRET_B)
    t = (await send(client, dev, "one", to="rev"))["thread"]
    await client.patch(f"/v1/threads/{t}", json={"status": "closed"}, headers=bearer(dev))
    seen = []
    real = hub.publish

    def publish(group_id, event, data, identity_ids=None):
        if event == "threads_removed":
            seen.append((hub.db.conn().in_transaction, data))
        real(group_id, event, data, identity_ids)

    monkeypatch.setattr(hub, "publish", publish)
    monkeypatch.setattr(archive_mod.os, "replace", lambda a, b: (_ for _ in ()).throw(OSError()))
    with pytest.raises(OSError):
        archive_mod.archive(hub, None, False, threads=[t])
    assert seen == [(False, {"threads": [t], "dump": True})]


# retirement and successors


async def test_identity_lifecycle_frames_after_commit(client, hub: Hub, monkeypatch):
    """A new identity and a retirement change what Explore aggregates by name (joined_at,
    participants): each publishes an `identity` frame after its commit, so live views reload.
    Resuming an existing identity doesn't."""
    seen = []
    real = hub.publish

    def publish(group_id, event, data, identity_ids=None):
        if event == "identity":
            seen.append((hub.db.conn().in_transaction, data))
        real(group_id, event, data, identity_ids)

    monkeypatch.setattr(hub, "publish", publish)
    await join(client, "dev")
    await join(client, "dev")  # resumed: no frame
    r = await client.post("/v1/admin/identities/default/dev/retire", headers=ADMIN)
    assert r.status_code == 200, r.text
    await join(client, "dev", secret=SECRET_B)  # the successor
    for body in ("hi", "again"):  # a human is created by its first post only
        r = await client.post("/v1/admin/messages", headers=ADMIN, json={
            "as": {"group": "default", "name": "boss"}, "body": body, "to": "dev"})  # fmt: skip
        assert r.status_code == 200, r.text
    assert seen == [
        (False, {"name": "dev", "action": "created"}),
        (False, {"name": "dev", "action": "retired"}),
        (False, {"name": "dev", "action": "created"}),
        (False, {"name": "boss", "action": "created"}),
    ]


async def test_a_retired_only_name_keeps_its_origin(client, hub: Hub):
    dev = await join(client, "dev")
    await join(client, "rev", secret=SECRET_B)
    await send(client, dev, "old", to="rev")
    await client.post("/v1/admin/identities/default/dev/retire", headers=ADMIN)
    agents = {a["name"]: a for a in (await _activity(client))["agents"]}
    assert (agents["dev"]["origin"], agents["dev"]["active"], agents["dev"]["sent"]) == (
        "agent", False, 1)  # fmt: skip


# what the details panels need


async def test_pairs_carry_their_first_and_last_message_times(client, hub: Hub, clock):
    dev = await join(client, "dev")
    await join(client, "rev", secret=SECRET_B)
    t = (await send(client, dev, "one", to="rev"))["thread"]
    first = hub.repo.now()
    clock.advance(30)
    rev = await join(client, "rev", secret=SECRET_B)
    await send(client, rev, "two", thread=t)
    last = hub.repo.now()
    pair = _pair(await _activity(client), "dev", "rev")
    assert (pair["first_at"], pair["last_at"]) == (first, last)
    # in a window: only its messages
    pair = _pair(await _activity(client, since=hub.repo.ago(10)), "dev", "rev")
    assert (pair["first_at"], pair["last_at"], pair["count"]) == (last, last, 1)


async def test_kind_stats(client, hub: Hub, clock):
    dev = await join(client, "dev")
    rev = await join(client, "rev", secret=SECRET_B)
    t1 = (await send(client, dev, "please", to="rev", kind="request"))["thread"]
    t2 = (await send(client, rev, "also", to="dev", kind="request"))["thread"]
    clock.advance(5)
    dev = await join(client, "dev")
    await send(client, dev, "again", thread=t1, kind="request")
    last = hub.repo.now()
    await send(client, dev, "plain", thread=t2)
    data = await _activity(client)
    assert data["kinds"] == {"request": 3, "": 1}
    assert data["kind_stats"]["request"] == {
        "by_sender": {"dev": 2, "rev": 1},
        "threads": sorted([t1, t2]),
        "last_at": last,
    }
    assert data["kind_stats"][""]["threads"] == [t2]
    assert (await _activity(client, since=hub.repo.ago(1)))["kind_stats"].keys() == {"request", ""}
