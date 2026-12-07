"""Check the pending inbox projection against its source tables and query plans."""

import random

import pytest

from agentbus.hub import activity
from agentbus.hub.identity import authenticate
from agentbus.hub.repo import pending_counts
from tests.helpers import ADMIN, SECRET_A, SECRET_B, ack, bearer, bodies, join, read, send


def _legacy_pending(c, now):
    return c.execute(
        """
        SELECT p.identity_id, p.thread_id, m.seq, EXISTS (
          SELECT 1 FROM delivery_items di JOIN deliveries d ON d.id = di.delivery_id
          WHERE di.message_seq = m.seq AND d.identity_id = p.identity_id
            AND d.acked_at IS NULL AND d.cancelled_at IS NULL AND d.lease_expires > :now
        ) AS leased
        FROM participants p JOIN messages m ON m.thread_id = p.thread_id
        WHERE m.from_identity != p.identity_id AND NOT EXISTS (
          SELECT 1 FROM receipts r WHERE r.message_seq = m.seq AND r.identity_id = p.identity_id
        )
        ORDER BY p.identity_id, m.seq
        """,
        {"now": now},
    ).fetchall()


@pytest.mark.parametrize("seed", [7, 77, 107])
def test_pending_views_match_legacy_predicates_through_mixed_lifecycle(hub, clock, seed):
    repo = hub.repo
    group = repo.get_group("default")
    rng = random.Random(seed)
    with hub.db.transaction() as c:
        agents = [
            repo.create_identity(c, group.id, name, proof_hash="proof", origin="agent").id
            for name in ("sender", "reviewer", "tester")
        ]
        human = repo.create_identity(c, group.id, "human", proof_hash=None, origin="human").id
        sessions = {i: repo.create_session(c, i, i, read_only=False).id for i in agents}
        threads = [repo.create_thread(c, group.id, agents[0]) for _ in range(3)]
        identities = [*agents, human]
        for thread in threads:
            for identity in identities:
                repo.add_participant(c, thread, identity)

    deliveries = []
    for step in range(100):
        thread, agent = rng.choice(threads), rng.choice(agents)
        action = rng.choice(("send", "send", "join", "leave", "lease", "ack", "cancel"))
        with hub.db.transaction() as c:
            if action == "send":
                repo.insert_message(
                    c, thread_id=thread, group_id=group.id, from_identity=agent,
                    to_identity=rng.choice([*agents, None]), kind=None, body=f"message {step}",
                    refs=[],
                )  # fmt: skip
            elif action == "join":
                repo.add_participant(c, thread, agent)
            elif action == "leave":
                repo.remove_participant(c, thread, agent)
            elif action == "lease":
                rows = repo.inbox(c, agent, rng.choice((None, thread)), 2)[:2]
                if rows:
                    lease = repo.create_delivery(
                        c, sessions[agent], agent, [r["seq"] for r in rows], 7
                    )
                    deliveries.append((lease, agent))
            elif deliveries:
                lease, recipient = deliveries.pop(rng.randrange(len(deliveries)))
                if action == "ack":
                    repo.ack_delivery(c, lease, recipient)
                else:
                    repo.cancel_delivery(c, lease)
        clock.advance(rng.choice((0, 1, 2, 7)))

        source = _legacy_pending(c, repo.now())
        assert [tuple(row) for row in c.execute(
            "SELECT identity_id, thread_id, message_seq FROM pending_unacked "
            "ORDER BY identity_id, message_seq"
        )] == [tuple(row)[:3] for row in source], (seed, step, action)  # fmt: skip
        for identity in identities:
            expected = [r for r in source if r["identity_id"] == identity]
            available = [r for r in expected if not r["leased"]]
            assert [(r["seq"], r["leased"]) for r in repo.pending_for(c, identity)] == [
                (r["seq"], r["leased"]) for r in expected
            ]
            thread_counts = {}
            for scope in (None, *threads):
                scoped = [r for r in expected if scope is None or r["thread_id"] == scope]
                eligible = [r["seq"] for r in scoped if not r["leased"]]
                assert [r["seq"] for r in repo.inbox(c, identity, scope, 2)] == eligible[:3]
                assert pending_counts(c, identity, repo.now(), scope) == (
                    len(scoped),
                    sum(r["leased"] for r in scoped),
                )
                if scope is not None:
                    thread_counts[scope] = (
                        len(eligible) if repo.is_participant(c, scope, identity) else None
                    )
                    assert repo.unread_elsewhere(c, identity, scope) == sum(
                        r["thread_id"] != scope for r in available
                    )
            listed = repo.list_threads(group.id, identity, mine=False, status=None)
            assert {r["id"]: r["unread_count"] for r in listed} == thread_counts


def _query_plan(c, run, match):
    statements = []
    c.set_trace_callback(statements.append)
    try:
        run()
    finally:
        c.set_trace_callback(None)
    [sql] = [s for s in statements if match in s]
    return [row[3] for row in c.execute("EXPLAIN QUERY PLAN " + sql)]


@pytest.mark.parametrize("filtered", [False, True])
def test_inbox_query_starts_with_an_indexed_pending_lookup(hub, filtered):
    c = hub.db.conn()
    thread = "t_unknown" if filtered else None
    plan = _query_plan(
        c, lambda: hub.repo.inbox(c, "i_unknown", thread, 10), "JOIN pending_unacked"
    )
    lookup = plan[0]
    assert lookup.startswith("SEARCH p ") and "identity_id=?" in lookup
    assert ("thread_id=?" in lookup) == filtered


@pytest.mark.parametrize("bounded", [False, True])
def test_explore_uses_available_group_and_timestamp_constraints(hub, bounded):
    c = hub.db.conn()
    until = hub.repo.now()
    since = hub.repo.ago(60) if bounded else None
    plan = _query_plan(
        c, lambda: activity.activity(hub, "default", since, until), "count(m.seq) AS count"
    )
    lookup = next(detail for detail in plan if "messages_group_created" in detail)
    assert "group_id=?" in lookup and "created_at<?" in lookup
    assert ("created_at>?" in lookup) == bounded


def test_series_uses_the_timestamp_index_for_both_bounds(hub):
    repo = hub.repo
    plan = _query_plan(
        hub.db.conn(),
        lambda: activity.series(hub, "default", repo.ago(60), repo.now(), None),
        "i.name AS sender",
    )
    assert any(
        "messages_group_created" in row and "group_id=? AND created_at>? AND created_at<?" in row
        for row in plan
    )


async def test_pending_rows_roll_back_with_their_source_mutations(client, hub):
    sender = await join(client, "sender")
    recipient = await join(client, "recipient")
    thread = (await send(client, sender, "leased", to="recipient"))["thread"]
    await send(client, sender, "pending", thread=thread)
    leased = await read(client, recipient, limit=1)
    recipient_id = authenticate(hub, recipient).identity_id
    sender_id = authenticate(hub, sender).identity_id
    repo = hub.repo

    class Abort(Exception):
        pass

    with pytest.raises(Abort), hub.db.transaction() as c:
        repo.ack_delivery(c, leased["delivery_id"], recipient_id)
        repo.remove_participant(c, thread, recipient_id)
        assert not repo.pending_for(c, recipient_id)
        repo.add_participant(c, thread, recipient_id)
        repo.insert_message(
            c, thread_id=thread, group_id=repo.get_group("default").id, from_identity=sender_id,
            to_identity=None, kind=None, body="temporary", refs=[],
        )  # fmt: skip
        assert [r["body"] for r in repo.pending_for(c, recipient_id)] == ["pending", "temporary"]
        raise Abort

    assert [(r["body"], r["leased"]) for r in repo.pending_for(c, recipient_id)] == [
        ("leased", 1), ("pending", 0)
    ]  # fmt: skip
    assert not c.execute("SELECT 1 FROM receipts").fetchall()


async def test_retired_identity_and_reused_name_have_independent_pending_rows(client, hub):
    sender = await join(client, "sender")
    old = await join(client, "recipient", secret=SECRET_A)
    thread = (await send(client, sender, "acknowledged by old identity", to="recipient"))["thread"]
    await ack(client, old, (await read(client, old))["delivery_id"])
    await send(client, sender, "unacknowledged by old identity", thread=thread)
    await read(client, old)
    old_id = authenticate(hub, old).identity_id

    retired = await client.post("/v1/admin/identities/default/recipient/retire", headers=ADMIN)
    assert retired.status_code == 200, retired.text
    assert not hub.repo.pending_for(hub.db.conn(), old_id)
    new = await join(client, "recipient", secret=SECRET_B)
    assert authenticate(hub, new).identity_id != old_id
    assert bodies(await read(client, new)) == []
    joined = await client.post(f"/v1/threads/{thread}/participants", headers=bearer(new))
    assert joined.status_code == 200, joined.text
    assert bodies(await read(client, new)) == [
        "acknowledged by old identity", "unacknowledged by old identity"
    ]  # fmt: skip


async def test_group_delete_only_clears_matching_pending_rows(client, hub):
    group_threads = {}
    for group in ("default", "discard"):
        sender = await join(client, "sender", group=group)
        recipient = await join(client, "recipient", group=group)
        thread = (await send(client, sender, "acked", to="recipient"))["thread"]
        await ack(client, recipient, (await read(client, recipient))["delivery_id"])
        await send(client, sender, "pending", thread=thread)
        group_threads[group] = thread

    result = await client.delete(
        "/v1/admin/groups/discard", params={"force": True, "dump": False}, headers=ADMIN
    )
    assert result.status_code == 200, result.text
    c = hub.db.conn()
    assert [r[0] for r in c.execute("SELECT thread_id FROM pending_unacked")] == [
        group_threads["default"]
    ]
    assert not c.execute("PRAGMA foreign_key_check").fetchall()
