"""Soak: several agents send and do blocking reads concurrently; with every delivery acked,
nothing is lost and nothing is delivered twice.

Runs for SOAK_SECONDS (default 3; the plan's full run is SOAK_SECONDS=30). SOAK_SEED fixes the
random choices for reproduction.
"""

import asyncio
import os
import random
import time
from collections import defaultdict

import httpx
import pytest

from agentbus.hub.state import Hub
from tests.helpers import ack, bearer, join, read

SECONDS = float(os.environ.get("SOAK_SECONDS", "3"))
SEED = int(os.environ.get("SOAK_SEED", str(random.randrange(1_000_000))))
AGENTS = [f"a{i}" for i in range(5)]


@pytest.mark.timeout(SECONDS + 60)
async def test_soak(client: httpx.AsyncClient, hub: Hub):
    print(f"soak: seconds={SECONDS} seed={SEED}")
    tokens = {
        name: await join(client, name, secret=f"secret-{name}-0123456789abcdefghijklmnopqrstuv")
        for name in AGENTS
    }
    received: dict[str, list[str]] = defaultdict(list)
    my_threads: dict[str, set[str]] = defaultdict(set)
    sent: list[str] = []
    stop_at = time.monotonic() + SECONDS

    async def consume(name: str, res: dict) -> None:
        received[name].extend(m["id"] for m in res["messages"])
        for m in res["messages"]:
            my_threads[name].add(m["thread"])
        if res["delivery_id"]:
            await ack(client, tokens[name], res["delivery_id"])

    async def agent(name: str, rng: random.Random) -> None:
        tok = tokens[name]
        while time.monotonic() < stop_at:
            roll = rng.random()
            others = [a for a in AGENTS if a != name]
            if roll < 0.6:
                payload: dict = {"body": f"{name}-{len(sent)}"}
                choice = rng.random()
                if my_threads[name] and choice < 0.5:
                    payload["thread"] = rng.choice(sorted(my_threads[name]))
                    if choice < 0.15:
                        payload["to"] = rng.choice(others)  # may add a participant
                elif choice < 0.55:
                    payload["to"] = "*"
                else:
                    payload["to"] = rng.choice(others)
                r = await client.post(
                    "/v1/messages",
                    json=payload,
                    headers=bearer(tok) | {"Idempotency-Key": f"{name}-{len(sent)}-{roll}"},
                )
                assert r.status_code == 200, r.text
                sent.append(r.json()["message_id"])
                my_threads[name].add(r.json()["thread"])
            else:
                r = await client.get(
                    "/v1/inbox",
                    params={"wait": "true", "timeout_s": 1, "limit": rng.randint(1, 5)},
                    headers=bearer(tok),
                )
                assert r.status_code == 200, r.text
                await consume(name, r.json())

    await asyncio.gather(*(agent(n, random.Random(SEED * 31 + i)) for i, n in enumerate(AGENTS)))

    # drain
    for name in AGENTS:
        while True:
            res = await read(client, tokens[name], limit=100)
            if not res["messages"]:
                break
            await consume(name, res)

    assert sent, "soak sent nothing"
    c = hub.db.conn()
    for name in AGENTS:
        expected = {
            r[0]
            for r in c.execute(
                """
                SELECT m.id FROM messages m
                JOIN participants p ON p.thread_id = m.thread_id
                JOIN identities i ON i.id = p.identity_id
                WHERE i.name = ? AND m.from_identity != i.id
                """,
                (name,),
            )
        }
        got = received[name]
        assert len(got) == len(set(got)), f"{name} got duplicates (seed {SEED})"
        assert set(got) == expected, f"{name} lost or extra messages (seed {SEED})"
    assert hub.notifier.waiter_count() == 0
    print(f"soak: {len(sent)} messages, {sum(len(v) for v in received.values())} deliveries")
