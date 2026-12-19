import tomllib
from pathlib import Path

import httpx
from fastapi import FastAPI

from agentbus import __version__


async def test_health(client: httpx.AsyncClient):
    r = await client.get("/v1/health")
    assert r.status_code == 200
    assert r.json() == {
        "ok": True,
        "version": __version__,
        "read_hard_cap_s": 540,
        "delivery_lease_s": 60,
        "max_blob_bytes": 20971520,
    }


def test_version_comes_from_pyproject():
    # A stale install (pyproject changed without `uv sync`) would report the old version.
    pyproject = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())
    assert __version__ == pyproject["project"]["version"]


async def test_default_group_created_on_startup(app: FastAPI):
    g = app.state.hub.repo.get_group("default")
    assert g is not None and not g.locked
    assert g.id.startswith("g_")
    assert g.created_at == "2026-01-01T00:00:00.000Z"  # from the injected clock


async def test_default_group_not_duplicated_on_restart(app: FastAPI, config, clock):
    from agentbus.hub.app import create_app

    second = create_app(config, clock)
    async with second.router.lifespan_context(second):
        groups = second.state.hub.repo.list_groups()
    assert [g.name for g in groups] == ["default"]
    assert groups[0].id == app.state.hub.repo.get_group("default").id


async def test_unknown_route_uses_error_envelope(client: httpx.AsyncClient):
    r = await client.get("/v1/nope")
    assert r.status_code == 404
    assert r.json() == {"error": "not_found", "detail": "Not Found"}


async def test_unhandled_exception_uses_error_envelope_and_hides_detail(app: FastAPI, caplog):
    @app.get("/v1/_boom")
    def boom() -> None:
        raise RuntimeError("secret internal detail")

    # raise_app_exceptions=False: Starlette re-raises after sending the 500 response.
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://hub") as c:
        r = await c.get("/v1/_boom")
    assert r.status_code == 500
    assert r.headers["content-type"] == "application/json"
    assert r.json() == {"error": "internal_error", "detail": None}
    assert "secret internal detail" not in r.text
    assert any(
        "secret internal detail" in (rec.exc_text or str(rec.exc_info)) for rec in caplog.records
    )


def test_database_busy_is_a_retryable_503(tmp_path):
    """A locked database is transient, not an internal error."""
    import sqlite3

    from fastapi.testclient import TestClient

    from agentbus.hub.app import create_app
    from agentbus.hub.config import HubConfig

    app = create_app(
        HubConfig(admin_token="t", db_path=tmp_path / "h.sqlite", blob_dir=tmp_path / "b")
    )

    @app.get("/v1/_test_locked")
    def locked():
        raise sqlite3.OperationalError("database is locked")

    @app.get("/v1/_test_other")
    def other():
        raise sqlite3.OperationalError("no such table: nope")

    with TestClient(app, base_url="http://localhost", raise_server_exceptions=False) as tc:
        r = tc.get("/v1/_test_locked")
        assert r.status_code == 503 and r.headers["retry-after"] == "1"
        assert r.json() == {"error": "busy", "detail": "the hub's database is busy; retry shortly"}
        r = tc.get("/v1/_test_other")
        assert r.status_code == 500 and r.json()["error"] == "internal_error"
