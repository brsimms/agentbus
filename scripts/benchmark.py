"""Measure AgentBus against synthetic history in a disposable SQLite database."""

import argparse
import asyncio
import math
import sqlite3
import tempfile
from collections import Counter, defaultdict
from datetime import timedelta
from pathlib import Path
from statistics import median
from time import perf_counter

import httpx

from agentbus.clock import FakeClock, to_iso
from agentbus.hub.app import create_app
from agentbus.hub.config import HubConfig
from agentbus.hub.state import Hub
from agentbus.proof import compute_proof

ADMIN = {"Authorization": "Bearer benchmark-admin-token"}
GROUP = "default"


def seed(hub: Hub, pairs: list[tuple[str, str, str]], count: int, clock: FakeClock) -> None:
    """Insert old acknowledged messages without timing the fixture setup."""
    with hub.db.transaction() as conn:
        for pair, (thread, sender, receiver) in enumerate(pairs):
            group, from_id, to_id = conn.execute(
                """SELECT f.group_id, f.id, t.id FROM identities f
                   JOIN identities t ON t.group_id = f.group_id
                   WHERE f.name = ? AND t.name = ?""",
                (sender, receiver),
            ).fetchone()
            conn.executemany(
                """INSERT INTO messages
                   (id, thread_id, group_id, from_identity, to_identity, body, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    (
                        f"m_benchmark_{i}",
                        thread,
                        group,
                        from_id,
                        to_id,
                        "benchmark message " * 9,
                        to_iso(clock.now() - timedelta(minutes=count - i)),
                    )
                    for i in range(pair, count, len(pairs))
                ),
            )
            conn.execute(
                """INSERT INTO receipts(message_seq, identity_id, acked_at, delivery_id)
                   SELECT seq, ?, created_at, 'benchmark-receipt'
                   FROM messages WHERE thread_id = ?""",
                (to_id, thread),
            )


async def join(client: httpx.AsyncClient, name: str) -> dict[str, str]:
    proof = compute_proof("benchmark-only-client-secret", GROUP, name)
    response = await client.post("/v1/join", json={"group": GROUP, "name": name, "proof": proof})
    response.raise_for_status()
    return {"Authorization": f"Bearer {response.json()['session_token']}"}


async def run(history: int, agents: int, rounds: int) -> None:
    print(f"\n{history:,} historical messages, {agents} active agents", flush=True)
    clock = FakeClock()
    timings: defaultdict[str, list[float]] = defaultdict(list)
    failures: Counter[int] = Counter()

    async def request(operation: str, method: str, path: str, **kwargs) -> httpx.Response:
        started = perf_counter()
        response = await client.request(method, path, **kwargs)
        elapsed_ms = (perf_counter() - started) * 1000
        if response.is_success:
            timings[operation].append(elapsed_ms)
        else:
            failures[response.status_code] += 1
        return response

    async def exchange(thread: str, sender: dict[str, str], receiver: dict[str, str]) -> None:
        for _ in range(rounds):
            sent = await request(
                "send",
                "POST",
                "/v1/messages",
                headers=sender,
                json={"thread": thread, "body": "hi"},
            )
            if not sent.is_success:
                return
            result = await request(
                "read", "GET", "/v1/inbox", headers=receiver, params={"thread": thread}
            )
            if not result.is_success:
                return
            delivery = result.json()
            assert [m["id"] for m in delivery["messages"]] == [sent.json()["message_id"]]
            ack = await request(
                "ack", "POST", f"/v1/deliveries/{delivery['delivery_id']}/ack", headers=receiver
            )
            if not ack.is_success:
                return

    with tempfile.TemporaryDirectory(prefix="agentbus-bench-") as temp:
        base = Path(temp)
        config = HubConfig(
            admin_token=ADMIN["Authorization"].removeprefix("Bearer "),
            db_path=base / "hub.sqlite",
            blob_dir=base / "blobs",
            archive_dir=base / "archive",
            allowed_hosts=frozenset({"benchmark"}),
            sweep_interval_s=600,
        )
        app = create_app(config, clock)
        transport = httpx.ASGITransport(app=app)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=transport, base_url="http://benchmark") as client,
        ):
            pairs = []
            connections = []
            for pair in range(agents // 2):
                sender, receiver = f"sender-{pair}", f"receiver-{pair}"
                from_headers, to_headers = await join(client, sender), await join(client, receiver)
                initial = await client.post(
                    "/v1/messages", headers=from_headers, json={"to": receiver, "body": "setup"}
                )
                initial.raise_for_status()
                thread = initial.json()["thread"]
                pairs.append((thread, sender, receiver))
                connections.append((thread, from_headers, to_headers))
            seed(app.state.hub, pairs, history, clock)

            await asyncio.gather(*(exchange(*connection) for connection in connections))
            if not failures:
                thread, _, receiver = connections[0]
                for _ in range(rounds):
                    empty = await request(
                        "empty read",
                        "GET",
                        "/v1/inbox",
                        headers=receiver,
                        params={"thread": thread},
                    )
                    if empty.is_success:
                        assert empty.json()["messages"] == []
                params = {
                    "group": GROUP,
                    "since": to_iso(clock.now() - timedelta(hours=1)),
                    "until": to_iso(clock.now()),
                    "bucket": 60,
                }
                for _ in range(rounds):
                    await request(
                        "series (1h)",
                        "GET",
                        "/v1/admin/activity/series",
                        headers=ADMIN,
                        params=params,
                    )
                for operation, route, query in (
                    ("full export", f"/v1/admin/export/thread/{thread}", {"format": "json"}),
                    ("thread page", f"/v1/admin/threads/{thread}/view", {}),
                ):
                    response = await client.get(route, headers=ADMIN, params=query)
                    if operation == "thread page" and response.status_code == 404:
                        continue  # The baseline checkout has no thread view route.
                    response.raise_for_status()
                    for _ in range(5):
                        await request(operation, "GET", route, headers=ADMIN, params=query)
                    print(f"{operation:>12} {len(response.content):>9,} bytes")

    print(f"HTTP 503: {failures[503]}")
    for name, samples in timings.items():
        p95 = sorted(samples)[math.ceil(len(samples) * 0.95) - 1]
        print(f"{name:>12} p50 {median(samples):6.2f} ms   p95 {p95:6.2f} ms   n={len(samples)}")
    if failures:
        raise SystemExit(f"Unexpected HTTP status counts: {dict(failures)}")


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=25)
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("--rounds must be positive")
    print(f"SQLite {sqlite3.sqlite_version}")
    for history in (1_000, 50_000):
        for agents in (2, 10):
            await run(history, agents, args.rounds)


if __name__ == "__main__":
    asyncio.run(main())
