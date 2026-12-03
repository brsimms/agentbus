"""Hub application factory and `agentbus-hub` entry point."""

import asyncio
import contextlib
import logging
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from starlette.concurrency import run_in_threadpool

from agentbus.clock import Clock, SystemClock
from agentbus.hub.activity import publish_unread
from agentbus.hub.config import ConfigError, HubConfig
from agentbus.hub.db import Database
from agentbus.hub.errors import BodyLimit, install_error_handlers
from agentbus.hub.hosts import HostCheck
from agentbus.hub.repo import Repo
from agentbus.hub.routes import admin, health, identity, messaging, reading, stream, ui, viewing
from agentbus.hub.state import Hub
from agentbus.hub.sweeper import PresenceTracker, sweep_once
from agentbus.logsetup import configure_logging

log = logging.getLogger("agentbus.hub")

DEFAULT_GROUP = "default"
SHUTDOWN_GRACE_S = 3


def create_app(config: HubConfig, clock: Clock | None = None) -> FastAPI:
    clock = clock or SystemClock()
    db = Database(config.db_path)
    hub = Hub(
        config=config,
        clock=clock,
        db=db,
        repo=Repo(db, clock, config.liveness_grace_s, config.session_expiry_s),
    )

    hub.presence = PresenceTracker()

    async def sweeper(stop: asyncio.Event) -> None:
        """Sweep now, then every interval, until `stop` is set. Never cancelled mid-sweep: the
        sweep runs in a worker thread that cancellation couldn't stop anyway, and the database
        must stay open until it finishes."""
        while not stop.is_set():
            try:
                await run_in_threadpool(sweep_once, hub)
            except Exception:  # bookkeeping must never take the hub down
                log.exception("sweep failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), config.sweep_interval_s)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        db.migrate()
        hub.repo.ensure_group(DEFAULT_GROUP)
        hub.notifier.bind(asyncio.get_running_loop())
        hub.broker.bind(asyncio.get_running_loop())
        stop = asyncio.Event()
        task = asyncio.create_task(sweeper(stop))
        log.info("hub started", extra={"db_path": str(config.db_path)})
        try:
            yield
        finally:
            stop.set()  # wakes the interval wait
            await task  # lets an in-flight sweep finish before the database closes
            with contextlib.suppress(Exception):
                db.checkpoint()  # leave a tidy main file (and an empty WAL) behind
            db.close()

    hub.message_listeners.append(lambda _msg, recipients: hub.notifier.messages_for(recipients))
    hub.sessions_ended_listeners.append(hub.notifier.sessions_ended)
    hub.sessions_ended_listeners.append(
        lambda sids: hub.presence.refresh(hub, _identities_of(hub, sids))
    )
    # Ending a session cancels its leases, so those messages are no longer leased.
    hub.sessions_ended_listeners.append(lambda sids: publish_unread(hub, _identities_of(hub, sids)))

    app = FastAPI(title="agentbus hub", lifespan=lifespan, docs_url=None, redoc_url=None,
                  openapi_url=None)  # fmt: skip
    app.state.hub = hub
    install_error_handlers(app)
    app.add_middleware(BodyLimit)
    # Added last, so it runs first.
    app.add_middleware(HostCheck, allowed=config.allowed_hosts | {config.host.lower()})
    app.include_router(health.router)
    app.include_router(identity.router)
    app.include_router(messaging.router)
    app.include_router(reading.router)
    app.include_router(viewing.router)
    app.include_router(stream.router)
    app.include_router(ui.router)
    app.include_router(admin.router)
    return app


def _identities_of(hub: Hub, session_ids: list[str]) -> list[str]:
    marks = ",".join("?" * len(session_ids))
    rows = (
        hub.db.conn()
        .execute(f"SELECT DISTINCT identity_id FROM sessions WHERE id IN ({marks})", session_ids)
        .fetchall()
    )
    return [r[0] for r in rows]


def main() -> None:
    try:
        config = HubConfig.from_env()
    except ConfigError as e:
        print(f"agentbus-hub: {e}", file=sys.stderr)
        sys.exit(2)
    configure_logging()

    import uvicorn

    app = create_app(config)

    class HubServer(uvicorn.Server):
        async def shutdown(self, sockets=None) -> None:
            # uvicorn waits up to the graceful timeout for open requests and only then runs the
            # app's lifespan shutdown, so wake blocked reads here, first.
            app.state.hub.begin_shutdown()
            await super().shutdown(sockets=sockets)

    # Single worker is required: blocking reads are woken by in-process events.
    HubServer(
        uvicorn.Config(
            app,
            host=config.host,
            port=config.port,
            workers=1,
            log_config=None,
            access_log=False,
            # Live streams (UI, agents) never finish on their own; without a cap, shutdown
            # waits for every open browser tab to disconnect.
            timeout_graceful_shutdown=SHUTDOWN_GRACE_S,
        )
    ).run()
