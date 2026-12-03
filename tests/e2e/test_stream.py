"""Live streams over a real hub process (StreamingResponse needs a real server)."""

import asyncio
import json
from pathlib import Path

import httpx

from agentbus.proof import compute_proof
from tests.hubproc import running_hub

SECRETS = ["s-one-0123456789abcdefghijklmnopqrstuvw", "s-two-0123456789abcdefghijklmnopqrstuvw"]


async def collect(
    http: httpx.AsyncClient, path: str, headers: dict, out: list, ready: asyncio.Event
):
    async with http.stream("GET", path, headers=headers) as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        event = None
        async for line in r.aiter_lines():
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                out.append((event, json.loads(line[5:])))
                if event == "hello":
                    ready.set()


async def until(pred, timeout=5.0):
    async with asyncio.timeout(timeout):
        while not pred():
            await asyncio.sleep(0.02)


async def test_session_and_admin_streams(tmp_path: Path):
    with running_hub(tmp_path) as hub:
        async with httpx.AsyncClient(base_url=hub.url, timeout=10) as http:

            async def join(name, group, secret):
                proof = compute_proof(secret, group, name)
                r = await http.post("/v1/join", json={"group": group, "name": name, "proof": proof})
                return {"Authorization": "Bearer " + r.json()["session_token"]}

            a = await join("a", "default", SECRETS[0])
            b = await join("b", "default", SECRETS[1])
            x = await join("x", "other", SECRETS[0])
            await join("y", "other", SECRETS[1])  # recipient must be active
            admin = {"Authorization": "Bearer t"}

            mine, all_groups, other_only = [], [], []
            readies = [asyncio.Event() for _ in range(3)]
            tasks = [
                asyncio.create_task(collect(http, "/v1/stream", b, mine, readies[0])),
                asyncio.create_task(
                    collect(http, "/v1/admin/stream", admin, all_groups, readies[1])
                ),
                asyncio.create_task(
                    collect(http, "/v1/admin/stream?group=other", admin, other_only, readies[2])
                ),
            ]
            for r in readies:
                await asyncio.wait_for(r.wait(), 5)

            await http.post("/v1/messages", json={"body": "in default", "to": "b"}, headers=a)
            await http.post("/v1/messages", json={"body": "in other", "to": "y"}, headers=x)
            await until(lambda: len([e for e in all_groups if e[0] == "message"]) == 2)
            await until(lambda: any(e[0] == "message" for e in other_only))
            await asyncio.sleep(0.2)
            for t in tasks:
                t.cancel()

    assert mine[0] == ("hello", {"group": "default"})
    bodies = lambda evs: [d["body"] for e, d in evs if e == "message"]  # noqa: E731
    assert bodies(mine) == ["in default"]  # own group only
    assert sorted(bodies(all_groups)) == ["in default", "in other"]
    assert bodies(other_only) == ["in other"]
    # b is the recipient: its own stream also gets a content-free inbox hint
    # plus the recipient's unread count, which the shim ignores
    assert [e for e, _ in mine] == [
        "hello", "message", "inbox", "thread", "delivery", "delivery"
    ]  # fmt: skip
    inbox = next(d for e, d in mine if e == "inbox")
    msg = next(d for e, d in mine if e == "message")
    assert inbox == {"message": msg["id"], "thread": msg["thread"], "from": "a"}
    assert not [e for e, _ in all_groups + other_only if e == "inbox"]  # never on admin streams


async def test_stream_requires_auth(tmp_path: Path):
    with running_hub(tmp_path) as hub:
        async with httpx.AsyncClient(base_url=hub.url) as http:
            assert (await http.get("/v1/stream")).status_code == 401
            r = await http.get("/v1/admin/stream", headers={"Authorization": "Bearer nope"})
            assert r.status_code == 401
