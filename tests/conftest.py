import dataclasses
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from agentbus.clock import FakeClock
from agentbus.hub.app import create_app
from agentbus.hub.config import HubConfig
from agentbus.hub.state import Hub
from tests.helpers import ADMIN_TOKEN


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "hub.sqlite"


@pytest.fixture
def config(tmp_path: Path, db_path: Path) -> HubConfig:
    return HubConfig(
        admin_token=ADMIN_TOKEN,
        db_path=db_path,
        blob_dir=tmp_path / "blobs",
        archive_dir=tmp_path / "archive",
        allowed_hosts=frozenset({"hub"}),  # the in-process clients' base_url
    )


@pytest.fixture
async def app(config: HubConfig, clock: FakeClock) -> AsyncIterator[FastAPI]:
    app = create_app(config, clock)
    async with app.router.lifespan_context(app):
        yield app


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://hub") as c:
        yield c


@pytest.fixture
def hub(app: FastAPI) -> Hub:
    return app.state.hub


AppClient = Callable[..., AbstractAsyncContextManager[httpx.AsyncClient]]


@pytest.fixture
def client_with(config: HubConfig, clock: FakeClock) -> AppClient:
    """Build a client for an app with config overrides: `async with client_with(x=1) as c:`."""

    @asynccontextmanager
    async def make(**overrides) -> AsyncIterator[httpx.AsyncClient]:
        app = create_app(dataclasses.replace(config, **overrides), clock)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://hub") as c:
                yield c

    return make


HubClient = Callable[..., AbstractAsyncContextManager[tuple[httpx.AsyncClient, Hub]]]


@pytest.fixture
def hub_client_with(config: HubConfig, clock: FakeClock) -> HubClient:
    """Like `client_with`, but yields `(client, hub)`."""

    @asynccontextmanager
    async def make(**overrides) -> AsyncIterator[tuple[httpx.AsyncClient, Hub]]:
        app = create_app(dataclasses.replace(config, **overrides), clock)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://hub") as c:
                yield c, app.state.hub

    return make
