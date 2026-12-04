"""The admin dashboard's bounded thread view and the separate complete export."""

from agentbus.clock import to_iso
from tests.helpers import ADMIN, SECRET_B, assert_error, bearer, bodies, join, put_blob, send


async def test_thread_view_pages_by_sequence_and_keeps_exports_complete(client):
    sender = await join(client, "sender")
    await join(client, "reviewer", secret=SECRET_B)
    blob = (await put_blob(client, sender, b"older attachment", name="review.txt")).json()[
        "blob_id"
    ]
    first = await send(client, sender, "0", to="reviewer", refs=[blob])
    thread = first["thread"]
    for i in range(1, 135):
        if i == 35:
            await send(client, sender, "another thread", to="reviewer")
        await send(client, sender, str(i), thread=thread)
    await client.post("/v1/admin/identities/default/reviewer/retire", headers=ADMIN)

    url = f"/v1/admin/threads/{thread}/view"

    async def view(**params):
        r = await client.get(url, params=params, headers=ADMIN)
        assert r.status_code == 200, r.text
        return r.json()

    latest = await view()
    assert bodies(latest) == [str(i) for i in range(35, 135)]
    assert latest["blobs"] == {}
    assert latest["has_older"] and not latest["has_newer"]
    assert latest["latest_seq"] == latest["messages"][-1]["seq"]
    assert any(p["name"] == "reviewer" and p["retired"] for p in latest["participants"])

    older = await view(before=latest["messages"][0]["seq"])
    assert bodies(older) == [str(i) for i in range(35)]
    assert not older["has_older"] and older["has_newer"]
    assert older["blobs"][blob]["name"] == "review.txt"
    assert older["messages"][0]["to_retired"]
    assert older["rev"] == latest["rev"]
    newer = await view(after=older["messages"][-1]["seq"])
    assert newer["messages"] == latest["messages"]

    anchored = await view(around=first["message_id"])
    assert bodies(anchored) == [str(i) for i in range(100)]
    assert anchored["focus_seq"] == older["messages"][0]["seq"]
    assert not anchored["has_older"] and anchored["has_newer"]
    assert (await view(around=latest["messages"][-1]["id"]))["messages"] == latest["messages"]

    export = f"/v1/admin/export/thread/{thread}"
    assert (await client.get(export, params={"format": "json"}, headers=ADMIN)).json()[
        "messages"
    ] == older["messages"] + latest["messages"]
    md = await client.get(export, params={"inline_blobs": "true"}, headers=ADMIN)
    assert "older attachment" in md.text and "\n134\n" in md.text
    assert_error(await client.get(url, headers=bearer(sender)), 401, "unauthorized")


async def test_thread_view_lands_at_the_range_start_and_counts_the_whole_thread(client, clock):
    sender = await join(client, "sender")
    await join(client, "reviewer", secret=SECRET_B)
    first = await send(client, sender, "before", to="*")
    unrelated = await send(client, sender, "outside this thread", to="*")
    thread = first["thread"]
    clock.advance(60)
    since = to_iso(clock.now())
    inside = [await send(client, sender, f"inside {i}", thread=thread) for i in range(3)]
    clock.advance(60)
    until = to_iso(clock.now())
    clock.advance(60)
    for i in range(101):
        await send(client, sender, f"after {i}", thread=thread)
    url = f"/v1/admin/threads/{thread}/view"

    r = await client.get(
        url, params={"since": since, "until": until, "focus": "range"}, headers=ADMIN
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert len(data["messages"]) == 100
    assert [m["id"] for m in data["messages"][:4]] == [
        first["message_id"],
        *(m["message_id"] for m in inside),
    ]
    assert data["focus_seq"] == data["messages"][1]["seq"]
    assert data["range"] == {"count": 3, "total": 105, "first_seq": data["focus_seq"]}
    assert data["has_newer"]

    for params, code, error in (
        ({"around": unrelated["message_id"]}, 404, "message_not_found"),
        ({"after": 1, "before": 2}, 422, "conflicting_params"),
        ({"before": 2**63}, 422, None),
        ({"focus": "range"}, 422, "missing_range"),
    ):
        r = await client.get(url, params=params, headers=ADMIN)
        if error:
            assert_error(r, code, error)
        else:
            assert r.status_code == code, r.text
