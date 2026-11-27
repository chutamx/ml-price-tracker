"""Servidor FastAPI, recolector automático (APScheduler) y dashboard con Chart.js."""

from __future__ import annotations

import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from tracker import (
    DEMO_PREFIX,
    DEMO_SCENARIOS,
    delete_product,
    fetch_ml_product,
    get_product_report,
    init_db,
    list_products,
    save_snapshot,
    seed_demo_data,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("ml_tracker.app")

DASHBOARD_HTML = (Path(__file__).parent / "static" / "dashboard.html").read_text(encoding="utf-8")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


def refresh_all_products() -> dict[str, int]:
    """Toma un nuevo snapshot de cada producto monitoreado (excepto demos)."""
    delay = _env_float("REFRESH_DELAY_SECONDS", 2.0)
    ok = failed = 0
    for item in list_products():
        if item["id"].startswith(DEMO_PREFIX):
            continue
        try:
            save_snapshot(fetch_ml_product(item["url"]))
            ok += 1
        except Exception as exc:  # noqa: BLE001 - un producto fallido no debe frenar al resto
            failed += 1
            logger.warning("Fallo actualizando %s: %s", item["id"], exc)
        if delay > 0:
            time.sleep(delay)  # pausa cortés para reducir bloqueos anti-bot
    logger.info("Refresco completado: %s ok, %s con error.", ok, failed)
    return {"updated": ok, "failed": failed}


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    scheduler: BackgroundScheduler | None = None
    if os.getenv("ENABLE_SCHEDULER", "1") != "0":
        hours = _env_float("REFRESH_HOURS", 6.0)
        scheduler = BackgroundScheduler()
        scheduler.add_job(
            refresh_all_products,
            "interval",
            hours=hours,
            id="ml_refresh",
            max_instances=1,
            coalesce=True,
        )
        scheduler.start()
        logger.info("Scheduler activo: refresco cada %s h.", hours)
    yield
    if scheduler:
        scheduler.shutdown(wait=False)


app = FastAPI(title="ML Price Tracker", version="1.0.0", lifespan=lifespan)


class TrackRequest(BaseModel):
    url: str = Field(..., min_length=10, max_length=2048)


@app.get("/healthz")
def healthz():
    return {"status": "ok"}


@app.post("/api/track")
def track_url(req: TrackRequest):
    try:
        product = fetch_ml_product(req.url.strip())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    save_snapshot(product)
    return get_product_report(product["id"])


@app.get("/api/products")
def api_list_products():
    return list_products()


@app.get("/api/products/{product_id}")
def api_get_product(product_id: str):
    report = get_product_report(product_id)
    if not report:
        raise HTTPException(status_code=404, detail="Producto no encontrado")
    return report


@app.post("/api/products/{product_id}/refresh")
def api_refresh_product(product_id: str):
    report = get_product_report(product_id)
    if not report:
        raise HTTPException(status_code=404, detail="Producto no encontrado")
    if product_id.startswith(DEMO_PREFIX):
        raise HTTPException(status_code=400, detail="Los productos demo no se actualizan.")
    try:
        save_snapshot(fetch_ml_product(report["product"]["url"]))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return get_product_report(product_id)


@app.delete("/api/products/{product_id}")
def api_delete_product(product_id: str):
    if not delete_product(product_id):
        raise HTTPException(status_code=404, detail="Producto no encontrado")
    return {"deleted": product_id}


@app.post("/api/refresh-all")
def api_refresh_all():
    return refresh_all_products()


@app.post("/api/demo/{scenario}")
def api_demo(scenario: str):
    if scenario not in DEMO_SCENARIOS:
        raise HTTPException(status_code=400, detail="Escenario inválido")
    return get_product_report(seed_demo_data(scenario))


@app.get("/", response_class=HTMLResponse)
def dashboard():
    return DASHBOARD_HTML
