"""Two scripted agents hold a review conversation over plain HTTP against a
real hub process, using blocking reads, acks, and idempotent sends. No human relays anything."""

import asyncio
import uuid
from pathlib import Path

import httpx

from agentbus.proof import compute_proof
from tests.hubproc import running_hub

SECRETS = {
    "developer": "laptop-secret-0123456789abcdefghijklmnop",
    "reviewer1": "container-secret-0123456789abcdefghijklm",
}
FINDINGS = ["parser drops trailing commas", "off-by-one in range()"]


class Agent:
    def __init__(self, http: httpx.AsyncClient, name: str) -> None:
        self.http, self.name, self.token = http, name, ""
        self.seen: list[dict] = []

    async def join(self) -> dict:
        proof = compute_proof(SECRETS[self.name], "project", self.name)
        r = await self.http.post(
            "/v1/join", json={"group": "project", "name": self.name, "proof": proof}
        )
        r.raise_for_status()
        self.token = r.json()["session_token"]
        return r.json()

    @property
    def auth(self) -> dict:
        return {"Authorization": f"Bearer {self.token}"}

    async def send(self, body: str, **kw) -> dict:
        headers = self.auth | {"Idempotency-Key": uuid.uuid4().hex}
        r = await self.http.post("/v1/messages", json={"body": body, **kw}, headers=headers)
        r.raise_for_status()
        return r.json()

    async def wait(self) -> dict:
        """Blocking read; ack what arrives; return the single message."""
        r = await self.http.get(
            "/v1/inbox", params={"wait": "true", "timeout_s": 10}, headers=self.auth
        )
        r.raise_for_status()
        res = r.json()
        assert not res["timed_out"], f"{self.name} timed out waiting"
        a = await self.http.post(f"/v1/deliveries/{res['delivery_id']}/ack", headers=self.auth)
        a.raise_for_status()
        assert len(res["messages"]) == 1, res
        self.seen.extend(res["messages"])
        return res["messages"][0]


async def reviewer(a: Agent) -> None:
    await a.join()
    request = await a.wait()
    assert request["kind"] == "request"
    thread = request["thread"]
    for finding in FINDINGS:
        await a.send(finding, thread=thread, kind="finding")
        fix = await a.wait()
        assert fix["kind"] == "fixed"
    await a.send("LGTM", thread=thread, kind="done")
    assert (await a.wait())["kind"] == "done"


async def developer(a: Agent) -> None:
    peers = (await a.join())["active_peers"]
    while "reviewer1" not in peers:  # recipient must be active
        await asyncio.sleep(0.05)
        r = await a.http.post("/v1/heartbeat", headers=a.auth)
        peers = r.json()["active_peers"]
    await a.send("please review foo", to="reviewer1", kind="request")
    while True:
        msg = await a.wait()
        if msg["kind"] == "done":
            await a.send("agreed, done", thread=msg["thread"], kind="done")
            return
        await a.send(f"fixed: {msg['body']}", thread=msg["thread"], kind="fixed")


async def test_two_agents_converse_over_http(tmp_path: Path):
    with running_hub(tmp_path) as hub:
        async with (
            httpx.AsyncClient(base_url=hub.url, timeout=20) as h1,
            httpx.AsyncClient(base_url=hub.url, timeout=20) as h2,
        ):
            dev, rev = Agent(h1, "developer"), Agent(h2, "reviewer1")
            await asyncio.wait_for(asyncio.gather(reviewer(rev), developer(dev)), 30)

            r = await h1.get("/v1/history", params={"last_n": 50}, headers=dev.auth)
            transcript = [(m["from"], m["kind"], m["body"]) for m in r.json()["messages"]]
            assert transcript == [
                ("developer", "request", "please review foo"),
                ("reviewer1", "finding", FINDINGS[0]),
                ("developer", "fixed", f"fixed: {FINDINGS[0]}"),
                ("reviewer1", "finding", FINDINGS[1]),
                ("developer", "fixed", f"fixed: {FINDINGS[1]}"),
                ("reviewer1", "done", "LGTM"),
                ("developer", "done", "agreed, done"),
            ]
            # each side received exactly the other's messages, once, in order
            assert [m["body"] for m in rev.seen] == [
                t[2] for t in transcript if t[0] == "developer"
            ]
            assert [m["body"] for m in dev.seen] == [
                t[2] for t in transcript if t[0] == "reviewer1"
            ]
            for a in (dev, rev):
                res = (await a.http.get("/v1/inbox", headers=a.auth)).json()
                assert res["messages"] == []
    assert hub.stdout == ""
