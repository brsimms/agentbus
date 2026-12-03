"""The admin thread list's agent and time filters, which the
Threads page and Explore's links use."""

import pytest

from agentbus.clock import FakeClock
from agentbus.hub.state import Hub
from tests.helpers import ADMIN, SECRET_B, assert_error, bearer, join, send

SECRET_C = "secret-c-0123456789abcdefghijklmnopqrstuvwxyz"
MINUTE = 60


async def _list(client, **params) -> list[dict]:
    r = await client.get("/v1/admin/threads", params={"group": "default", **params}, headers=ADMIN)
    assert r.status_code == 200, r.text
    return r.json()


async def _ids(client, **params) -> set[str]:
    return {t["id"] for t in await _list(client, **params)}


@pytest.fixture
async def threads(client) -> dict[str, str]:
    """Four threads: dev+rev, dev+third, rev+third, and one with all three."""
    dev = await join(client, "dev")
    rev = await join(client, "rev", secret=SECRET_B)
    third = await join(client, "third", secret=SECRET_C)
    out = {
        "dr": (await send(client, dev, "a", to="rev"))["thread"],
        "dt": (await send(client, dev, "b", to="third"))["thread"],
        "rt": (await send(client, rev, "c", to="third"))["thread"],
        "all": (await send(client, dev, "d", to="rev"))["thread"],
    }
    r = await client.post(f"/v1/threads/{out['all']}/participants", headers=bearer(third))
    assert r.status_code == 200, r.text
    return out


async def test_agent_any_is_the_noise_filter(client, threads):
    assert await _ids(client, agent="dev") == {threads["dr"], threads["dt"], threads["all"]}
    assert await _ids(client, agent="dev", match="any") == await _ids(client, agent="dev")
    assert await _ids(client, agent=["dev", "rev"]) == set(threads.values())


async def test_agent_all_is_between(client, threads):
    assert await _ids(client, agent=["dev", "rev"], match="all") == {
        threads["dr"], threads["all"]}  # fmt: skip
    assert await _ids(client, agent=["dev", "rev", "third"], match="all") == {threads["all"]}
    # one name: any and all agree; a repeated name counts once
    assert await _ids(client, agent="dev", match="all") == await _ids(client, agent="dev")
    assert await _ids(client, agent=["dev", "dev"], match="all") == await _ids(client, agent="dev")


async def test_unknown_names_are_an_empty_list_not_an_error(client, threads):
    assert await _list(client, agent="ghost") == []
    assert await _ids(client, agent=["dev", "ghost"], match="all") == set()
    assert await _ids(client, agent=["dev", "ghost"]) == await _ids(client, agent="dev")


async def test_agent_filters_compose_with_status(client, threads):
    r = await client.patch(f"/v1/admin/threads/{threads['dr']}", json={"status": "closed"},
                           headers=ADMIN)  # fmt: skip
    assert r.status_code == 200, r.text
    assert await _ids(client, agent="dev", status="open") == {threads["dt"], threads["all"]}
    assert await _ids(client, agent=["dev", "rev"], match="all", status="closed") == {
        threads["dr"]}  # fmt: skip


async def test_match_without_agents_filters_nothing_and_bad_match_is_rejected(client, threads):
    assert await _ids(client, match="all") == set(threads.values())
    r = await client.get("/v1/admin/threads", params={"group": "default", "agent": "dev",
                         "match": "both"}, headers=ADMIN)  # fmt: skip
    assert_error(r, 422, "invalid_match")


async def test_time_range_keeps_a_thread_active_mid_life(client, hub: Hub, clock: FakeClock):
    """A thread is in the range if any message is, whatever its first or last activity; each
    row says how many of its messages are in the range."""
    dev = await join(client, "dev")
    rev = await join(client, "rev", secret=SECRET_B)
    long = (await send(client, dev, "start", to="rev"))["thread"]
    short = (await send(client, rev, "early only", to="dev"))["thread"]
    clock.advance(60 * MINUTE)
    since = hub.repo.now()
    await send(client, rev, "middle 1", thread=long)
    clock.advance(1)
    await send(client, dev, "middle 2", thread=long)
    clock.advance(10 * MINUTE)
    until = hub.repo.now()
    clock.advance(60 * MINUTE)
    dev = await join(client, "dev")
    await send(client, dev, "end", thread=long)
    rows = await _list(client, since=since, until=until)
    assert [(t["id"], t["in_range"]) for t in rows] == [(long, 2)]
    assert rows[0]["message_count"] == 4
    # until alone: everything up to it; since alone: up to now
    assert {(t["id"], t["in_range"]) for t in await _list(client, until=until)} == {
        (long, 3), (short, 1)}  # fmt: skip
    assert [(t["id"], t["in_range"]) for t in await _list(client, since=since)] == [(long, 3)]
    # no range: in_range is null (one row shape)
    assert [t["in_range"] for t in await _list(client)] == [None, None]
    # a range with nothing in it (between "middle 2" and "end")
    assert await _list(client, since=hub.repo.ago(30 * MINUTE), until=hub.repo.ago(MINUTE)) == []
    # composes with the agent filter
    assert await _ids(client, since=since, until=until, agent="ghost") == set()
    assert await _ids(client, since=since, until=until, agent="rev") == {long}


async def test_time_range_pages_and_validates(client, hub: Hub, clock: FakeClock):
    dev = await join(client, "dev")
    await join(client, "rev", secret=SECRET_B)
    since = hub.repo.now()
    made = []
    for i in range(3):
        clock.advance(1)
        made.append((await send(client, dev, f"m{i}", to="rev"))["thread"])
    first = await _list(client, since=since, limit=2)
    rest = await _list(client, since=since, limit=2, before=first[-1]["id"])
    assert [t["id"] for t in first + rest] == made[::-1]
    assert all(t["in_range"] == 1 for t in first + rest)
    now = hub.repo.now()
    for params, error in [
        ({"since": "yesterday"}, "invalid_time"),
        ({"until": "soon"}, "invalid_time"),
        ({"since": now, "until": now}, "invalid_window"),
    ]:
        r = await client.get("/v1/admin/threads", params={"group": "default", **params},
                             headers=ADMIN)  # fmt: skip
        assert_error(r, 422, error)
    # since alone runs to now, so a since in the future is an empty range
    r = await client.get("/v1/admin/threads", params={"group": "default",
                         "since": "2100-01-01T00:00:00Z"}, headers=ADMIN)  # fmt: skip
    assert_error(r, 422, "invalid_window")
    # a long range is a legitimate filter here (the list is paged), unlike activity's window
    assert len(await _list(client, since="2020-01-01T00:00:00Z")) == 3


# a kind is a filter


async def test_kind_filter(client, hub: Hub, clock: FakeClock):
    """Threads with a message of any of the kinds ("" is untagged); with a range, one message
    must match both. `in_range` still counts the range only."""
    dev = await join(client, "dev")
    rev = await join(client, "rev", secret=SECRET_B)
    asked = (await send(client, dev, "please review", to="rev", kind="request"))["thread"]
    plain = (await send(client, dev, "fyi", to="rev"))["thread"]
    clock.advance(60 * MINUTE)
    since = hub.repo.now()
    clock.advance(1)  # a since alone runs to now, which must be later
    await join(client, "dev")  # presence lapsed meanwhile
    rev = await join(client, "rev", secret=SECRET_B)
    await send(client, rev, "untagged reply", thread=asked)
    reviewed = (await send(client, rev, "findings", to="dev", kind="review"))["thread"]
    assert await _ids(client, kind="request") == {asked}
    assert await _ids(client, kind="") == {asked, plain}
    assert await _ids(client, kind=["request", "review"]) == {asked, reviewed}
    assert await _list(client, kind="nothing") == []
    assert all(t["in_range"] is None for t in await _list(client, kind="request"))
    # with a range: the request was before it, so `asked` only matches untagged
    assert await _ids(client, kind="request", since=since) == set()
    rows = await _list(client, kind="", since=since)
    assert [(t["id"], t["in_range"]) for t in rows] == [(asked, 1)]
    assert [t["id"] for t in await _list(client, kind="review", since=since)] == [reviewed]
    # composes with the agent filter and status
    assert await _ids(client, kind="", agent="rev", match="all", status="open") == {asked, plain}


# a revision orders thread states


async def test_thread_rev_orders_states_in_frames_and_list_rows(client, hub: Hub, monkeypatch):
    """Every change to a thread (a message, a rename or close, a join or leave) raises its
    `rev`; a frame and a list row for the same state carry the same one."""
    frames = []
    real = hub.publish

    def publish(group_id, event, data, identity_ids=None):
        if event == "thread":
            frames.append(data)
        real(group_id, event, data, identity_ids)

    monkeypatch.setattr(hub, "publish", publish)
    dev = await join(client, "dev")
    await join(client, "rev", secret=SECRET_B)
    third = await join(client, "third", secret=SECRET_C)
    t = (await send(client, dev, "one", to="rev"))["thread"]
    await send(client, dev, "two", thread=t)
    r = await client.patch(f"/v1/admin/threads/{t}", json={"status": "closed"}, headers=ADMIN)
    assert r.status_code == 200, r.text
    r = await client.post(f"/v1/threads/{t}/participants", headers=bearer(third))
    assert r.status_code == 200, r.text
    r = await client.delete(f"/v1/threads/{t}/participants/me", headers=bearer(third))
    assert r.status_code == 200, r.text
    revs = [f["rev"] for f in frames if f["id"] == t]
    assert len(revs) >= 4 and revs == sorted(revs) and len(set(revs)) == len(revs), revs
    row = (await _list(client))[0]
    assert row["rev"] == revs[-1]


async def test_the_export_and_activity_carry_the_same_rev(client, hub: Hub):
    """The open thread view and Explore order frames against their own snapshots."""
    dev = await join(client, "dev")
    await join(client, "rev", secret=SECRET_B)
    t = (await send(client, dev, "one", to="rev"))["thread"]
    await client.patch(f"/v1/admin/threads/{t}", json={"title": "x"}, headers=ADMIN)
    row = (await _list(client))[0]
    r = await client.get(f"/v1/admin/export/thread/{t}", params={"format": "json"}, headers=ADMIN)
    assert r.json()["rev"] == row["rev"]
    r = await client.get("/v1/admin/activity", params={"group": "default"}, headers=ADMIN)
    assert r.json()["thread_revs"] == {t: row["rev"]}


async def test_activity_revs_cover_every_thread_of_the_group(client, hub: Hub, clock: FakeClock):
    """The open count covers threads outside the window, so a quiet closed thread must
    have a baseline too, or a stale "open" summary would reopen it."""
    dev = await join(client, "dev")
    await join(client, "rev", secret=SECRET_B)
    quiet = (await send(client, dev, "old", to="rev"))["thread"]
    await client.patch(f"/v1/admin/threads/{quiet}", json={"status": "closed"}, headers=ADMIN)
    clock.advance(2 * 3600)
    dev = await join(client, "dev")
    await join(client, "rev", secret=SECRET_B)
    busy = (await send(client, dev, "new", to="rev"))["thread"]
    r = await client.get("/v1/admin/activity", params={"group": "default",
                         "since": hub.repo.ago(3600)}, headers=ADMIN)  # fmt: skip
    data = r.json()
    assert [t["id"] for t in data["threads"]] == [busy] and data["open_threads"] == [busy]
    rows = {t["id"]: t["rev"] for t in await _list(client)}
    assert data["thread_revs"] == rows  # the quiet closed one included
