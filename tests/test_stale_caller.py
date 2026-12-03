"""A caller authenticated in one transaction may be stale by the time its mutation runs.

Reproduces the window between authentication and the write: authenticate, then change the
session/identity (retire, release, revoke, replace, read-only), then run the mutation with the
stale Caller. Every mutation must refuse and write nothing.
"""

from collections.abc import Awaitable, Callable

import httpx
import pytest

from agentbus.hub import messaging
from agentbus.hub.errors import ApiError
from agentbus.hub.identity import Caller, authenticate
from agentbus.hub.state import Hub
from tests.helpers import ADMIN, SECRET_B, join, send

SECRET_C = "secret-c-0123456789abcdefghijklmnopqrstuvwxyz"


def snapshot(hub: Hub) -> dict:
    c = hub.db.conn()
    return {
        "messages": c.execute("SELECT count(*) FROM messages").fetchone()[0],
        "threads": [tuple(r) for r in c.execute("SELECT id, title, status FROM threads")],
        "participants": sorted(
            tuple(r) for r in c.execute("SELECT thread_id, identity_id FROM participants")
        ),
    }


async def admin(client: httpx.AsyncClient, path: str, **kw) -> None:
    r = await client.post(f"/v1/admin/{path}", headers=ADMIN, **kw)
    assert r.status_code == 200, r.text


# each: (description, change applied after authentication, expected status, expected error)
Change = Callable[[httpx.AsyncClient, Hub, Caller], Awaitable[None]]

CHANGES: list[tuple[str, Change, int, str]] = [
    (
        "retired",
        lambda c, h, caller: admin(c, "identities/default/developer/retire"),
        401,
        "session_ended",
    ),
    (
        "released",
        lambda c, h, caller: admin(c, "identities/default/developer/release"),
        401,
        "session_ended",
    ),
    (
        "revoked",
        lambda c, h, caller: admin(c, f"sessions/{caller.session_id}/revoke"),
        401,
        "session_ended",
    ),
    ("replaced", lambda c, h, caller: join(c, "developer"), 401, "session_replaced"),
    (
        "made read-only",
        lambda c, h, caller: admin(
            c, "identities/default/developer/read-only", json={"read_only": True}
        ),
        403,
        "read_only",
    ),
]


@pytest.fixture
async def setup(client: httpx.AsyncClient, hub: Hub):
    dev = await join(client, "developer")
    await join(client, "reviewer1", secret=SECRET_B)
    lead = await join(client, "lead", secret=SECRET_C)
    mine = (await send(client, dev, "hi", to="reviewer1"))["thread"]
    others = (await send(client, lead, "hi", to="reviewer1"))["thread"]
    caller = authenticate(hub, dev)
    return caller, mine, others


MUTATIONS = {
    "send new thread": lambda h, caller, mine, others: messaging.send(
        h, caller, messaging.SendRequest(body="x", to="reviewer1"), None
    ),
    "send to thread": lambda h, caller, mine, others: messaging.send(
        h, caller, messaging.SendRequest(body="x", thread=others), None
    ),
    "send with idempotency key": lambda h, caller, mine, others: messaging.send(
        h, caller, messaging.SendRequest(body="x", thread=mine), "k1"
    ),
    "join_thread": lambda h, caller, mine, others: messaging.join_thread(h, caller, others),
    "update_thread": lambda h, caller, mine, others: messaging.update_thread(
        h, caller, mine, title="t", status="closed"
    ),
}


@pytest.mark.parametrize("mutation", list(MUTATIONS))
@pytest.mark.parametrize(
    ("change", "apply", "status", "error"), CHANGES, ids=[c[0] for c in CHANGES]
)
async def test_stale_caller_cannot_mutate(
    client, hub: Hub, setup, mutation, change, apply, status, error
):
    caller, mine, others = setup
    await apply(client, hub, caller)
    before = snapshot(hub)
    with pytest.raises(ApiError) as e:
        MUTATIONS[mutation](hub, caller, mine, others)
    assert (e.value.status, e.value.error) == (status, error)
    # in particular, a retired caller (whose participations retire removed) is not re-added
    assert snapshot(hub) == before


@pytest.mark.parametrize(
    ("change", "apply", "status", "error"),
    [c for c in CHANGES if c[0] != "made read-only"],
    ids=[c[0] for c in CHANGES if c[0] != "made read-only"],
)
async def test_stale_caller_cannot_leave_thread(
    client, hub: Hub, setup, change, apply, status, error
):
    caller, mine, _ = setup
    await apply(client, hub, caller)
    before = snapshot(hub)
    with pytest.raises(ApiError) as e:
        messaging.leave_thread(hub, caller, mine)
    assert (e.value.status, e.value.error) == (status, error)
    assert snapshot(hub) == before


async def test_caller_made_read_only_can_still_leave(client, hub: Hub, setup):
    caller, mine, _ = setup
    await admin(client, "identities/default/developer/read-only", json={"read_only": True})
    messaging.leave_thread(hub, caller, mine)
    assert "developer" not in hub.repo.participant_names(hub.db.conn(), mine)


async def test_retired_sender_is_not_readded_to_threads(client, hub: Hub, setup):
    """The reviewer's reproduction: retire between auth and send, then resume the send."""
    caller, mine, _ = setup
    await admin(client, "identities/default/developer/retire")
    with pytest.raises(ApiError):
        messaging.send(hub, caller, messaging.SendRequest(body="x", thread=mine), None)
    assert "developer" not in hub.repo.participant_names(hub.db.conn(), mine)
    failed = hub.repo.list_events(type="send_failed")[-1]
    assert failed["payload"]["reason"] == "session_ended"


def test_recheck_refuses_an_identityless_viewer(hub):
    """The admin group viewer can only read; a write path given it fails clearly."""
    from agentbus.hub import identity

    viewer = identity.admin_viewer(hub, "default")
    with hub.db.transaction() as c, pytest.raises(ValueError, match="needs an identity"):
        identity.recheck(hub, c, viewer, write=True)
