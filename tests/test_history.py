"""History: its two modes, the lossless cursor, and the viewing boundary."""

import threading
import time

import httpx
import pytest

from agentbus.hub import messaging
from agentbus.hub.identity import authenticate
from agentbus.hub.state import Hub
from tests.helpers import SECRET_B, assert_error, bearer, join, read, send

SECRET_C = "secret-c-0123456789abcdefghijklmnopqrstuvwxyz"


@pytest.fixture
async def dev(client: httpx.AsyncClient) -> str:
    return await join(client, "developer")


@pytest.fixture
async def rev(client: httpx.AsyncClient) -> str:
    return await join(client, "reviewer1", secret=SECRET_B)


async def history(client: httpx.AsyncClient, token: str, **params) -> dict:
    r = await client.get("/v1/history", params=params, headers=bearer(token))
    assert r.status_code == 200, r.text
    return r.json()


def bodies(res: dict) -> list[str]:
    return [m["body"] for m in res["messages"]]


async def conversation(client, dev, rev, n: int) -> str:
    """Alternating dev/rev messages b1..bn in one thread."""
    t = (await send(client, dev, "b1", to="reviewer1"))["thread"]
    for i in range(2, n + 1):
        await send(client, dev if i % 2 else rev, f"b{i}", thread=t)
    return t


# refresh mode


async def test_refresh_latest_n_chronological(client, dev, rev):
    t = await conversation(client, dev, rev, 5)
    res = await history(client, rev, thread=t, last_n=3)
    assert bodies(res) == ["b3", "b4", "b5"]
    assert res["has_more"] is True
    assert set(res) == {"messages", "has_more"}
    res = await history(client, rev, thread=t, last_n=5)
    assert bodies(res) == ["b1", "b2", "b3", "b4", "b5"] and res["has_more"] is False


async def test_refresh_default_is_20(client, dev, rev):
    await conversation(client, dev, rev, 25)
    res = await history(client, rev)
    assert len(res["messages"]) == 20 and res["has_more"] is True
    assert bodies(res)[-1] == "b25"


async def test_includes_own_messages_and_touches_nothing(client, hub: Hub, dev, rev):
    await conversation(client, dev, rev, 4)
    assert bodies(await history(client, rev)) == ["b1", "b2", "b3", "b4"]
    for table in ("deliveries", "receipts"):
        assert hub.db.conn().execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    # the inbox is unaffected by viewing
    assert [m["body"] for m in (await read(client, rev))["messages"]] == ["b1", "b3"]


async def test_group_wide_scope(client, dev, rev):
    await send(client, dev, "t1", to="reviewer1")
    lead = await join(client, "lead", secret=SECRET_C)
    await send(client, lead, "t2", to="developer")
    assert bodies(await history(client, rev)) == ["t1", "t2"]


# catch-up mode


async def test_catch_up_batches(client, dev, rev):
    t = await conversation(client, dev, rev, 7)
    first = await history(client, rev, thread=t, after=0, limit=3)
    assert bodies(first) == ["b1", "b2", "b3"] and first["has_more"] is True
    assert first["next_cursor"] == first["messages"][-1]["seq"]
    second = await history(client, rev, thread=t, after=first["next_cursor"], limit=3)
    assert bodies(second) == ["b4", "b5", "b6"] and second["has_more"] is True
    third = await history(client, rev, thread=t, after=second["next_cursor"], limit=3)
    assert bodies(third) == ["b7"] and third["has_more"] is False
    empty = await history(client, rev, thread=t, after=third["next_cursor"], limit=3)
    assert empty == {"messages": [], "next_cursor": third["next_cursor"], "has_more": False}


async def test_catch_up_default_limit_is_50(client, dev, rev):
    await conversation(client, dev, rev, 55)
    res = await history(client, rev, after=0)
    assert len(res["messages"]) == 50 and res["has_more"] is True


async def test_cursor_chain_is_lossless_across_interleaved_writers(client, hub: Hub, dev, rev):
    """Paginate with a small limit while three writers send concurrently; every message in the
    group must appear exactly once, in seq order."""
    lead = await join(client, "lead", secret=SECRET_C)
    threads = [(await send(client, dev, "seed", to="reviewer1"))["thread"]]
    threads.append((await send(client, lead, "seed", to="developer"))["thread"])
    callers = [authenticate(hub, tok) for tok in (dev, rev, lead)]
    errors: list[BaseException] = []

    def writer(caller, n: int) -> None:
        try:
            for i in range(n):
                req = messaging.SendRequest(body=f"{caller.name}-{i}", thread=threads[i % 2])
                messaging.send(hub, caller, req, None)
                time.sleep(0.003)  # spread writes out so pagination genuinely overlaps them
        except BaseException as e:
            errors.append(e)

    workers = [threading.Thread(target=writer, args=(c, 40)) for c in callers]
    for w in workers:
        w.start()
    seen: list[int] = []
    cursor = 0
    pages_during_writes = 0
    while True:
        pages_during_writes += any(w.is_alive() for w in workers)
        res = await history(client, rev, after=cursor, limit=7)
        seen.extend(m["seq"] for m in res["messages"])
        cursor = res["next_cursor"]
        if not res["has_more"] and not any(w.is_alive() for w in workers):
            # one final pass after all writers finished
            res = await history(client, rev, after=cursor, limit=200)
            seen.extend(m["seq"] for m in res["messages"])
            break
    for w in workers:
        w.join()
    assert not errors, errors
    assert pages_during_writes >= 3, "pagination did not overlap the writers"
    all_seqs = [r[0] for r in hub.db.conn().execute("SELECT seq FROM messages ORDER BY seq")]
    assert len(all_seqs) == 2 + 120
    assert seen == all_seqs


# validation


async def test_after_and_last_n_conflict(client, dev):
    r = await client.get("/v1/history", params={"after": 0, "last_n": 5}, headers=bearer(dev))
    assert_error(r, 422, "conflicting_params")


@pytest.mark.parametrize(
    "params,error",
    [
        ({"last_n": 0}, "invalid_last_n"),
        ({"last_n": 201}, "invalid_last_n"),
        ({"after": 0, "limit": 0}, "invalid_limit"),
        ({"after": 0, "limit": 201}, "invalid_limit"),
        ({"after": -1}, "invalid_after"),
    ],
)
async def test_ranges(client, dev, params, error):
    r = await client.get("/v1/history", params=params, headers=bearer(dev))
    assert_error(r, 422, error)


async def test_limit_ignored_in_refresh_mode(client, dev, rev):
    await conversation(client, dev, rev, 3)
    res = await history(client, rev, limit=1)
    assert len(res["messages"]) == 3


# viewing boundary


async def test_non_participant_can_view_thread(client, dev, rev):
    t = await conversation(client, dev, rev, 2)
    lead = await join(client, "lead", secret=SECRET_C)
    assert bodies(await history(client, lead, thread=t)) == ["b1", "b2"]


async def test_other_group_cannot_view(client, dev, rev):
    t = await conversation(client, dev, rev, 2)
    other = await join(client, "o", group="other", secret=SECRET_C)
    r = await client.get("/v1/history", params={"thread": t}, headers=bearer(other))
    assert_error(r, 404, "thread_not_found")
    assert bodies(await history(client, other)) == []


# resolve


async def test_resolve(client, dev, rev):
    r = await send(client, dev, "x", to="reviewer1")
    res = await client.get(
        "/v1/history/resolve", params={"id": r["message_id"]}, headers=bearer(rev)
    )
    assert res.json() == {"seq": r["seq"]}
    res = await client.get("/v1/history/resolve", params={"id": "m_nope"}, headers=bearer(rev))
    assert_error(res, 404, "message_not_found")
    other = await join(client, "o", group="other", secret=SECRET_C)
    res = await client.get(
        "/v1/history/resolve", params={"id": r["message_id"]}, headers=bearer(other)
    )
    assert_error(res, 404, "message_not_found")
