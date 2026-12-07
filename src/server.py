"""Servidor local: SQLite + httpx + APScheduler + dashboard.

uvicorn server:app --app-dir src --reload
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI
from fastapi.responses import HTMLResponse

import tracker
from app import Services, app, is_truthy
from http_client import HttpxClient
from storage import SQLiteBackend, Storage

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("ml_tracker.server")

DASHBOARD_PATH = Path(__file__).resolve().parent.parent / "static" / "index.html"


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


def build_services() -> Services:
    return Services(
        storage=Storage(SQLiteBackend(os.getenv("ML_TRACKER_DB", "ml_prices.db"))),
        http=HttpxClient(),
        token=os.getenv("MELI_ACCESS_TOKEN", "").strip() or None,
        refresh_delay=_env_float("REFRESH_DELAY_SECONDS", 2.0),
        read_only=is_truthy(os.getenv("READ_ONLY")),
        meli_client_id=os.getenv("MELI_CLIENT_ID"),
        meli_client_secret=os.getenv("MELI_CLIENT_SECRET"),
        meli_redirect_uri=os.getenv("MELI_REDIRECT_URI") or None,
    )


async def refresh_job() -> None:
    svc: Services = app.state.services
    token = await svc.meli.get_access_token()
    await tracker.refresh_all_products(
        svc.storage, svc.http, token, svc.refresh_delay, svc.max_refresh
    )


@asynccontextmanager
async def lifespan(_: FastAPI):
    app.state.services = build_services()
    await app.state.services.storage.init()
    scheduler: AsyncIOScheduler | None = None
    if os.getenv("ENABLE_SCHEDULER", "1") != "0":
        hours = _env_float("REFRESH_HOURS", 6.0)
        scheduler = AsyncIOScheduler()
        scheduler.add_job(
            refresh_job, "interval", hours=hours, id="ml_refresh", max_instances=1, coalesce=True
        )
        scheduler.start()
        logger.info("Scheduler activo: refresco cada %s h.", hours)
    yield
    if scheduler:
        scheduler.shutdown(wait=False)


app.router.lifespan_context = lifespan


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
async def dashboard():
    # En Cloudflare, el mismo archivo lo sirve Workers Static Assets.
    return DASHBOARD_PATH.read_text(encoding="utf-8")
