"""SafeChat Guardian - application factory and lifecycle.

Routes live in ``app.web``: the JSON API (``api``), WebSocket ingestion (``ingest``) and the
guardian dashboard (``dashboard``). Detection and alerting only: nothing in this app replies to,
contacts, or engages the other party, and nothing submits reports anywhere automatically.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app import devices as devmod
from app.alerts.broker import Broker
from app.config import APP_DIR, get_settings
from app.db import init_engine, session_scope
from app.detection.stream import StreamEngine
from app.web import api, dashboard, ingest, services

log = logging.getLogger("guardian")
PURGE_INTERVAL_S = 24 * 3600


async def _purge_daily() -> None:
    while True:
        await asyncio.sleep(PURGE_INTERVAL_S)
        with suppress(Exception):
            log.info("retention purge: %s", services.run_retention_purge())


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_engine(get_settings().db_url)
    services.load_saved_settings()
    log.info("retention purge on startup: %s", services.run_retention_purge())
    with session_scope() as s:
        sim_device, sim_token = devmod.ensure_simulator_device(s)
    app.state.simulator_device_id = sim_device.id
    app.state.simulator_token = sim_token
    await app.state.engine.start()
    purge_task = asyncio.create_task(_purge_daily())
    try:
        yield
    finally:
        purge_task.cancel()
        await app.state.engine.stop()


def create_app() -> FastAPI:
    app = FastAPI(title="SafeChat Guardian", version="0.1.0", lifespan=lifespan)
    app.state.broker = Broker()
    app.state.engine = StreamEngine(broker=app.state.broker)
    app.state.last_touch = {}
    app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")
    for router in (*api.routers, ingest.router, *dashboard.routers):
        app.include_router(router)
    return app


app = create_app()
