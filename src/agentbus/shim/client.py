"""HTTP client for the hub API."""

import asyncio
import logging
from typing import Any

import httpx

from agentbus.url import seg

log = logging.getLogger("agentbus.shim")

RETRY_DELAYS_S = (0.2, 0.5, 1.0)  # three retries after the first attempt


class HubError(Exception):
    """The hub answered with an error response."""

    def __init__(self, status: int, error: str, detail: Any = None) -> None:
        super().__init__(f"{status} {error}: {detail}")
        self.status, self.error, self.detail = status, error, detail


class HubUnavailable(Exception):
    """The hub could not be reached (after retries, where retries apply)."""


def _json(resp: httpx.Response) -> Any:
    """A success body that isn't JSON (e.g. a proxy's maintenance page) becomes a HubError,
    which callers already handle, rather than an unexpected ValueError."""
    try:
        return resp.json()
    except ValueError:
        raise HubError(resp.status_code, "bad_response", resp.text[:200]) from None


class HubClient:
    def __init__(
        self,
        base_url: str,
        http: httpx.AsyncClient | None = None,
        retry_delays: tuple[float, ...] = RETRY_DELAYS_S,
    ) -> None:
        self.base_url = base_url
        self.http = http or httpx.AsyncClient(base_url=base_url, timeout=30)
        self.retry_delays = retry_delays
        self.token: str | None = None

    async def aclose(self) -> None:
        await self.http.aclose()

    async def request(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
        retry: bool = False,
        auth: bool = True,
    ) -> Any:
        hdrs = dict(headers or {})
        if auth and self.token:
            hdrs["Authorization"] = f"Bearer {self.token}"
        params = {k: v for k, v in (params or {}).items() if v is not None}
        delays = list(self.retry_delays) if retry else []
        while True:
            try:
                kw: dict[str, Any] = {"json": json, "params": params, "headers": hdrs}
                if timeout is not None:
                    kw["timeout"] = timeout
                resp = await self.http.request(method, path, **kw)
                if resp.status_code == 503 and delays:
                    # The hub's database is momentarily busy: retry like a transport
                    # failure. Only calls that already retry (idempotent send, ack) get here.
                    delay = delays.pop(0)
                    log.warning("hub busy; retrying", extra={"path": path, "in_s": delay})
                    await asyncio.sleep(delay)
                    continue
                break
            except httpx.TransportError as e:
                if not delays:
                    raise HubUnavailable(f"{method} {path}: {type(e).__name__}") from e
                delay = delays.pop(0)
                log.warning("hub request failed; retrying", extra={"path": path, "in_s": delay})
                await asyncio.sleep(delay)
        if resp.status_code >= 400:
            try:
                body = resp.json()
            except ValueError:
                body = None
            if isinstance(body, dict):
                raise HubError(resp.status_code, body.get("error", "error"), body.get("detail"))
            raise HubError(resp.status_code, "http_error", resp.text[:200])
        return _json(resp)

    # endpoints

    async def health(self) -> dict:
        return await self.request("GET", "/v1/health", auth=False, timeout=5)

    async def join(
        self, group: str, name: str, proof: str, read_only: bool, push: str | None = None
    ) -> dict:
        body = {"group": group, "name": name, "proof": proof, "read_only": read_only}
        if push:
            body["push"] = push
        return await self.request("POST", "/v1/join", json=body, auth=False)

    async def heartbeat(self) -> dict:
        return await self.request("POST", "/v1/heartbeat", timeout=10)

    async def end_session(self, timeout: float) -> dict:
        return await self.request("POST", "/v1/sessions/end", timeout=timeout)

    async def send(self, payload: dict, idempotency_key: str) -> dict:
        return await self.request(
            "POST",
            "/v1/messages",
            json=payload,
            headers={"Idempotency-Key": idempotency_key},
            retry=True,
        )

    async def inbox(self, *, thread: str | None, limit: int, wait: bool, timeout_s: float) -> dict:
        params = {"thread": thread, "limit": limit, "wait": str(wait).lower()}
        if wait:
            params["timeout_s"] = timeout_s
        return await self.request(
            "GET", "/v1/inbox", params=params, timeout=(timeout_s if wait else 0) + 30
        )

    async def ack(self, delivery_id: str, timeout: float | None = None) -> dict:
        return await self.request(
            "POST", f"/v1/deliveries/{seg(delivery_id)}/ack", retry=True, timeout=timeout
        )

    async def cancel(self, delivery_id: str, timeout: float | None = None) -> dict:
        return await self.request(
            "POST", f"/v1/deliveries/{seg(delivery_id)}/cancel", timeout=timeout
        )

    # blobs (raw bodies, so not through `request`)

    async def _raw(self, method: str, path: str, **kw: Any) -> httpx.Response:
        headers = dict(kw.pop("headers", {}))
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        try:
            resp = await self.http.request(method, path, headers=headers, **kw)
        except httpx.TransportError as e:
            raise HubUnavailable(f"{method} {path}: {type(e).__name__}") from e
        if resp.status_code >= 400:
            try:
                body = resp.json()
            except ValueError:
                body = None
            if isinstance(body, dict):
                raise HubError(resp.status_code, body.get("error", "error"), body.get("detail"))
            raise HubError(resp.status_code, "http_error", resp.text[:200])
        return resp

    async def put_blob(self, data: bytes, mime: str, name: str | None) -> dict:
        headers = {"Content-Type": mime}
        if name:
            headers["X-Blob-Name"] = name
        resp = await self._raw("POST", "/v1/blobs", content=data, headers=headers, timeout=120)
        return _json(resp)

    async def blob_meta(self, blob_id: str) -> dict:
        return await self.request("GET", f"/v1/blobs/{seg(blob_id)}/meta")

    async def get_blob(
        self, blob_id: str, offset: int | None = None, max_bytes: int | None = None
    ) -> bytes:
        params = {k: v for k, v in (("offset", offset), ("max_bytes", max_bytes)) if v is not None}
        resp = await self._raw("GET", f"/v1/blobs/{seg(blob_id)}", params=params, timeout=120)
        return resp.content
