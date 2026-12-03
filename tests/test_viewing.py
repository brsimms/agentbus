"""Search, events, and export."""

import httpx
import pytest

from agentbus.clock import FakeClock
from agentbus.hub.identity import ensure_human
from agentbus.hub.state import Hub
from tests.helpers import ADMIN, SECRET_B, assert_error, bearer, join, put_blob, send

SECRET_C = "secret-c-0123456789abcdefghijklmnopqrstuvwxyz"


@pytest.fixture
async def dev(client: httpx.AsyncClient) -> str:
    return await join(client, "developer")


@pytest.fixture
async def rev(client: httpx.AsyncClient) -> str:
    return await join(client, "reviewer1", secret=SECRET_B)


async def get(client, token, path, **params) -> dict:
    r = await client.get(path, params=params, headers=bearer(token))
    assert r.status_code == 200, r.text
    return r.json()


def bodies(res: dict) -> list[str]:
    return [x["message"]["body"] for x in res["results"]]


# search


@pytest.fixture
async def corpus(client, dev, rev) -> dict[str, str]:
    t1 = (await send(client, dev, "the parser drops trailing commas", to="reviewer1"))["thread"]
    await send(client, rev, "parser fixed; trailing commas now kept", thread=t1)
    t2 = (await send(client, rev, "unrelated: the lexer is slow", to="developer"))["thread"]
    await send(client, dev, 'he said "drops trailing" twice', thread=t2)
    return {"t1": t1, "t2": t2}


async def test_search_phrase(client, dev, corpus):
    res = await get(client, dev, "/v1/search", q="trailing commas")
    assert bodies(res) == [
        "the parser drops trailing commas",
        "parser fixed; trailing commas now kept",
    ]
    assert res["has_more"] is False
    assert res["results"][0]["snippet"] == "the parser drops [trailing commas]"
    assert "seq" in res["results"][0]["message"]  # HTTP shape; the shim strips it


async def test_search_is_phrase_not_words(client, dev, corpus):
    assert bodies(await get(client, dev, "/v1/search", q="commas trailing")) == []


async def test_search_escapes_quotes(client, dev, corpus):
    """Quotes in a plain query are escaped, not parsed as FTS syntax (no bad_query). The
    tokenizer ignores punctuation, so both messages containing the phrase match."""
    res = await get(client, dev, "/v1/search", q='"drops trailing"')
    assert bodies(res) == ["the parser drops trailing commas", 'he said "drops trailing" twice']
    assert (await get(client, dev, "/v1/search", q='a "b'))["results"] == []


async def test_search_raw_fts_syntax(client, dev, corpus):
    res = await get(client, dev, "/v1/search", q="lexer OR fixed", raw="true")
    assert bodies(res) == ["parser fixed; trailing commas now kept", "unrelated: the lexer is slow"]
    r = await client.get("/v1/search", params={"q": 'AND "', "raw": "true"}, headers=bearer(dev))
    assert_error(r, 400, "bad_query")
    # the same text, unquoted mode, is just a phrase
    assert (await get(client, dev, "/v1/search", q='AND "'))["results"] == []


async def test_search_filters(client, dev, corpus):
    res = await get(client, dev, "/v1/search", q="parser", thread=corpus["t1"], agent="reviewer1")
    assert bodies(res) == ["parser fixed; trailing commas now kept"]
    assert (await get(client, dev, "/v1/search", q="parser", agent="ghost"))["results"] == []


async def test_search_paging(client, dev, rev):
    t = (await send(client, dev, "item 0", to="reviewer1"))["thread"]
    for i in range(1, 6):
        await send(client, dev, f"item {i}", thread=t)
    latest = await get(client, dev, "/v1/search", q="item", last_n=2)
    assert bodies(latest) == ["item 4", "item 5"] and latest["has_more"] is True
    first = await get(client, dev, "/v1/search", q="item", after=0, limit=4)
    assert bodies(first) == ["item 0", "item 1", "item 2", "item 3"] and first["has_more"]
    rest = await get(client, dev, "/v1/search", q="item", after=first["next_cursor"], limit=4)
    assert bodies(rest) == ["item 4", "item 5"] and rest["has_more"] is False


@pytest.mark.parametrize(
    ("params", "status", "error"),
    [
        ({"q": "  "}, 422, "empty_query"),
        ({"q": "x", "after": 0, "last_n": 3}, 422, "conflicting_params"),
        ({"q": "x", "last_n": 0}, 422, "invalid_last_n"),
        ({"q": "x", "limit": 201}, 422, "invalid_limit"),
    ],
)
async def test_search_validation(client, dev, params, status, error):
    assert_error(await client.get("/v1/search", params=params, headers=bearer(dev)), status, error)


async def test_search_viewing_boundary(client, dev, corpus):
    lead = await join(client, "lead", secret=SECRET_C)  # in the group, in no thread
    assert len((await get(client, lead, "/v1/search", q="parser"))["results"]) == 2
    other = await join(client, "o", group="other", secret=SECRET_C)
    assert (await get(client, other, "/v1/search", q="parser"))["results"] == []
    r = await client.get(
        "/v1/search", params={"q": "parser", "thread": corpus["t1"]}, headers=bearer(other)
    )
    assert_error(r, 404, "thread_not_found")


# events


async def test_events_filters_and_paging(client, dev, rev, corpus):
    sends = await get(client, dev, "/v1/events", type="send")
    assert [e["agent"] for e in sends["events"]] == [
        "developer", "reviewer1", "reviewer1", "developer",
    ]  # fmt: skip
    e = sends["events"][0]
    assert set(e) == {
        "id", "seq", "ts", "group", "type", "agent", "session", "thread", "payload",
    }  # fmt: skip
    assert e["group"] == "default"
    mine = await get(client, dev, "/v1/events", agent="reviewer1", type="send")
    assert len(mine["events"]) == 2
    in_t1 = await get(client, dev, "/v1/events", thread=corpus["t1"])
    assert {x["thread"] for x in in_t1["events"]} == {corpus["t1"]}
    latest = await get(client, dev, "/v1/events", last_n=2)
    everything = await get(client, dev, "/v1/events", last_n=500)
    assert latest["events"] == everything["events"][-2:] and latest["has_more"]
    page = await get(client, dev, "/v1/events", after=0, limit=3)
    nxt = await get(client, dev, "/v1/events", after=page["next_cursor"], limit=3)
    assert page["events"] + nxt["events"] == everything["events"][:6]


async def test_events_group_scoped(client, dev, corpus):
    other = await join(client, "o", group="other", secret=SECRET_C)
    evs = (await get(client, other, "/v1/events", last_n=500))["events"]
    assert evs and all(e["agent"] in (None, "o") for e in evs)


# export


@pytest.fixture
async def review(client, hub: Hub, clock: FakeClock, dev, rev) -> dict:
    bid = (await put_blob(client, dev, b"-old\n+new\n", "text/x-diff", name="fix.diff")).json()[
        "blob_id"
    ]
    big = (await put_blob(client, dev, b"x" * (32 * 1024 + 1), "text/plain")).json()["blob_id"]
    t = (await send(client, rev, "1. line 3 is wrong", to="developer", kind="findings"))["thread"]
    clock.advance(1)
    await send(client, dev, "fixed, see diff", thread=t, refs=[bid, big])
    ensure_human(hub, "default", "human")
    await client.post(
        "/v1/admin/identities/default/reviewer1/retire", headers=ADMIN
    )  # retire after speaking
    await client.patch(f"/v1/threads/{t}", json={"title": "Review of foo"}, headers=bearer(dev))
    return {"thread": t, "blob": bid, "big": big}


async def test_export_json(client, dev, review):
    data = await get(client, dev, f"/v1/export/thread/{review['thread']}", format="json")
    assert data["thread"]["title"] == "Review of foo"
    assert data["thread"]["group"] == "default"
    people = {p["name"]: p for p in data["participants"]}
    assert set(people) == {"developer", "reviewer1"}
    assert people["reviewer1"]["retired"] is True and people["reviewer1"]["current"] is False
    assert people["developer"]["current"] is True
    assert [m["body"] for m in data["messages"]] == ["1. line 3 is wrong", "fixed, see diff"]
    assert data["messages"][0]["from_retired"] is True
    assert "content" not in data["blobs"][review["blob"]]
    assert "events" not in data


async def test_export_markdown(client, dev, review):
    r = await client.get(
        f"/v1/export/thread/{review['thread']}",
        params={"inline_blobs": "true"},
        headers=bearer(dev),
    )
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/markdown")
    md = r.text
    t = review["thread"]
    assert md.startswith("# Review of foo\n")
    assert f"Thread `{t}` in group `default` · status open" in md
    assert "**Participants:** developer, reviewer1†" in md
    assert "† retired: reviewer1 2026-01-01" in md
    assert "**reviewer1† → developer** · findings · 2026-01-01T00:00:00.000Z · `m_" in md
    assert "**developer** · 2026-01-01T00:00:01.000Z" in md
    # small text blob inlined, large one listed
    assert "````\n-old\n+new\n````" in md
    assert f"- blob `{review['big']}`: {review['big']} (text/plain, 32769 bytes)" in md


async def test_export_with_events(client, dev, review):
    data = await get(
        client, dev, f"/v1/export/thread/{review['thread']}", format="json", events="true"
    )
    assert [e["type"] for e in data["events"]][:1] == ["send"]
    r = await client.get(
        f"/v1/export/thread/{review['thread']}", params={"events": "true"}, headers=bearer(dev)
    )
    assert "\n## Events\n" in r.text and " send reviewer1 " in r.text


async def test_export_marks_humans_and_leavers(client, hub: Hub, dev, rev):
    ensure_human(hub, "default", "human")
    t = (await send(client, dev, "decide?", to="human"))["thread"]
    lead = await join(client, "lead", secret=SECRET_C)
    await send(client, lead, "chiming in", thread=t)
    await client.delete(f"/v1/threads/{t}/participants/me", headers=bearer(lead))
    md = (await client.get(f"/v1/export/thread/{t}", headers=bearer(dev))).text
    assert "**Participants:** developer, human (human), lead (left)" in md


async def test_export_boundaries(client, dev, review):
    other = await join(client, "o", group="other", secret=SECRET_C)
    r = await client.get(f"/v1/export/thread/{review['thread']}", headers=bearer(other))
    assert_error(r, 404, "thread_not_found")
    lead = await join(client, "lead", secret=SECRET_C)  # non-participant in the group
    r = await client.get(f"/v1/export/thread/{review['thread']}", headers=bearer(lead))
    assert r.status_code == 200
    r = await client.get(
        f"/v1/export/thread/{review['thread']}", params={"format": "pdf"}, headers=bearer(dev)
    )
    assert_error(r, 422, "invalid_format")


async def test_export_events_stay_in_group(client, hub: Hub, dev, rev):
    """A failed send from another group naming this thread must not leak into
    this thread's export or events."""
    t = (await send(client, dev, "private", to="reviewer1"))["thread"]
    outsider = await join(client, "spy", group="other", secret=SECRET_C)
    r = await client.post(
        "/v1/messages", json={"body": "hi", "thread": t, "to": "secret-name"},
        headers=bearer(outsider),
    )  # fmt: skip
    assert_error(r, 404, "thread_not_found")

    data = await get(client, dev, f"/v1/export/thread/{t}", format="json", events="true")
    assert {e["agent"] for e in data["events"]} <= {"developer", "reviewer1"}
    assert "secret-name" not in str(data)
    md = (
        await client.get(f"/v1/export/thread/{t}", params={"events": "true"}, headers=bearer(dev))
    ).text
    assert "secret-name" not in md and "spy" not in md
    in_thread = await get(client, dev, "/v1/events", thread=t)
    assert all(e["agent"] != "spy" for e in in_thread["events"])

    # the outsider still sees its own failure, unlinked from the foreign thread
    mine = (await get(client, outsider, "/v1/events", type="send_failed"))["events"]
    assert len(mine) == 1
    assert mine[0]["thread"] is None and mine[0]["payload"]["thread"] == t


async def test_send_failed_links_own_group_thread(client, hub: Hub, dev, rev):
    t = (await send(client, dev, "x", to="reviewer1"))["thread"]
    r = await client.post(
        "/v1/messages", json={"body": "x", "thread": t, "to": "ghost"}, headers=bearer(dev)
    )
    assert_error(r, 404, "unknown_recipient")
    ev = (await get(client, dev, "/v1/events", type="send_failed"))["events"][0]
    assert ev["thread"] == t
