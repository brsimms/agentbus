"""Small helpers for driving the hub API in tests."""

import httpx

from agentbus.proof import compute_proof

ADMIN_TOKEN = "test-admin-token"
SECRET_A = "secret-a-0123456789abcdefghijklmnopqrstuvwxyz"
SECRET_B = "secret-b-0123456789abcdefghijklmnopqrstuvwxyz"
ADMIN = {"Authorization": f"Bearer {ADMIN_TOKEN}"}


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def join_raw(
    client: httpx.AsyncClient,
    name: str,
    group: str = "default",
    secret: str = SECRET_A,
    read_only: bool = False,
) -> httpx.Response:
    return await client.post(
        "/v1/join",
        json={
            "group": group,
            "name": name,
            "proof": compute_proof(secret, group, name),
            "read_only": read_only,
        },
    )


async def join(client: httpx.AsyncClient, name: str, **kw) -> str:
    """Join and return the session token, asserting success."""
    r = await join_raw(client, name, **kw)
    assert r.status_code == 200, r.text
    return r.json()["session_token"]


def assert_error(r: httpx.Response, status: int, error: str) -> dict:
    assert r.status_code == status, r.text
    body = r.json()
    assert body["error"] == error, body
    return body


async def send_raw(
    client: httpx.AsyncClient,
    token: str,
    body: str = "hello",
    *,
    to: str | None = None,
    thread: str | None = None,
    kind: str | None = None,
    refs: list[str] | None = None,
    key: str | None = None,
    title: str | None = None,
    queue: bool | None = None,
) -> httpx.Response:
    payload: dict = {"body": body}
    if queue is not None:
        payload["queue"] = queue
    for k, v in (("to", to), ("thread", thread), ("kind", kind), ("refs", refs), ("title", title)):
        if v is not None:
            payload[k] = v
    headers = bearer(token) | ({"Idempotency-Key": key} if key else {})
    return await client.post("/v1/messages", json=payload, headers=headers)


async def send(client: httpx.AsyncClient, token: str, body: str = "hello", **kw) -> dict:
    r = await send_raw(client, token, body, **kw)
    assert r.status_code == 200, r.text
    return r.json()


async def read(client: httpx.AsyncClient, token: str, **params) -> dict:
    r = await client.get("/v1/inbox", params=params, headers=bearer(token))
    assert r.status_code == 200, r.text
    return r.json()


async def ack(client: httpx.AsyncClient, token: str, delivery_id: str) -> dict:
    r = await client.post(f"/v1/deliveries/{delivery_id}/ack", headers=bearer(token))
    assert r.status_code == 200, r.text
    return r.json()


def bodies(result: dict) -> list[str]:
    return [m["body"] for m in result["messages"]]


async def put_blob(
    client: httpx.AsyncClient,
    token: str,
    data: bytes,
    mime: str = "text/plain",
    name: str | None = None,
) -> httpx.Response:
    headers = bearer(token) | {"Content-Type": mime}
    if name:
        headers["X-Blob-Name"] = name
    return await client.post("/v1/blobs", content=data, headers=headers)
