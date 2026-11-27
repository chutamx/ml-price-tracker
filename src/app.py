"""API FastAPI compartida por el servidor local (server.py) y el Cloudflare Worker (worker.py).

Las dependencias (almacenamiento, cliente HTTP, token) se resuelven por request:
- En Workers, el runtime inyecta los bindings en ``request.scope["env"]`` → D1 + fetch nativo.
- En local, ``server.py`` deja un ``Services`` en ``app.state.services`` → SQLite + httpx.

Si el Worker tiene ``ACCESS_TEAM_DOMAIN`` y ``ACCESS_AUD``, toda petición debe traer un JWT
válido de Cloudflare Access (ver access.py); si no, se responde 401/403.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

import tracker
from access import AccessError, get_verifier
from http_client import HttpClient, WorkersFetchClient
from storage import D1Backend, Storage


@dataclass
class Services:
    storage: Storage
    http: HttpClient
    token: str | None = None
    refresh_delay: float = 2.0
    max_refresh: int | None = None
    access_team_domain: str | None = None
    access_aud: str | None = None


def _env_value(env: object, name: str, default: str | None = None) -> str | None:
    """Lee una var/secret del binding env del Worker (devuelve default si no existe)."""
    try:
        value = getattr(env, name)
    except Exception:  # noqa: BLE001 - JsProxy puede lanzar distintos errores
        return default
    return default if value is None else str(value)


def services_from_worker_env(env: object) -> Services:
    max_refresh = _env_value(env, "MAX_REFRESH_PER_RUN", "40")
    return Services(
        storage=Storage(D1Backend(env.DB)),  # type: ignore[attr-defined]
        http=WorkersFetchClient(),
        token=_env_value(env, "MELI_ACCESS_TOKEN"),
        refresh_delay=float(_env_value(env, "REFRESH_DELAY_SECONDS", "2") or 2),
        max_refresh=int(max_refresh) if max_refresh else None,
        access_team_domain=_env_value(env, "ACCESS_TEAM_DOMAIN") or None,
        access_aud=_env_value(env, "ACCESS_AUD") or None,
    )


def get_services(request: Request) -> Services:
    env = request.scope.get("env")
    if env is not None:
        return services_from_worker_env(env)
    services = getattr(request.app.state, "services", None)
    if services is None:
        raise HTTPException(status_code=503, detail="Servicios no inicializados")
    return services


ServicesDep = Annotated[Services, Depends(get_services)]


async def require_access(request: Request, svc: ServicesDep) -> None:
    """Exige un JWT válido de Cloudflare Access cuando el Worker lo tiene configurado."""
    request.state.user = None
    if not svc.access_team_domain and not svc.access_aud:
        return  # Access no configurado (local, o protección solo en el edge)
    if not (svc.access_team_domain and svc.access_aud):
        raise HTTPException(
            status_code=503,
            detail="Configuración de Access incompleta: define ACCESS_TEAM_DOMAIN y ACCESS_AUD.",
        )
    token = request.headers.get("cf-access-jwt-assertion")
    if not token:
        raise HTTPException(status_code=401, detail="Inicia sesión con Cloudflare Access.")
    verifier = get_verifier(svc.access_team_domain, svc.access_aud, svc.http)
    try:
        claims = await verifier.verify(token)
    except AccessError as exc:
        raise HTTPException(status_code=403, detail=f"Acceso denegado: {exc}") from exc
    # Usuarios: email. Service tokens (p. ej. el health check del CI): common_name.
    request.state.user = claims.get("email") or claims.get("common_name")


app = FastAPI(title="ML Price Tracker", version="2.1.0", dependencies=[Depends(require_access)])


class TrackRequest(BaseModel):
    url: str = Field(..., min_length=10, max_length=2048)


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}


@app.get("/api/me")
async def api_me(request: Request, svc: ServicesDep):
    return {
        "user": request.state.user,
        "access_enabled": bool(svc.access_team_domain and svc.access_aud),
    }


@app.post("/api/track")
async def track_url(req: TrackRequest, svc: ServicesDep):
    try:
        product = await tracker.fetch_ml_product(req.url.strip(), svc.http, svc.token)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    await svc.storage.save_snapshot(product)
    return await tracker.get_product_report(svc.storage, product["id"])


@app.get("/api/products")
async def api_list_products(svc: ServicesDep):
    return await svc.storage.list_products()


@app.get("/api/products/{product_id}")
async def api_get_product(product_id: str, svc: ServicesDep):
    report = await tracker.get_product_report(svc.storage, product_id)
    if not report:
        raise HTTPException(status_code=404, detail="Producto no encontrado")
    return report


@app.post("/api/products/{product_id}/refresh")
async def api_refresh_product(product_id: str, svc: ServicesDep):
    product = await svc.storage.get_product(product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Producto no encontrado")
    if product_id.startswith(tracker.DEMO_PREFIX):
        raise HTTPException(status_code=400, detail="Los productos demo no se actualizan.")
    try:
        snapshot = await tracker.fetch_ml_product(product["url"], svc.http, svc.token)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    await svc.storage.save_snapshot(snapshot)
    return await tracker.get_product_report(svc.storage, product_id)


@app.delete("/api/products/{product_id}")
async def api_delete_product(product_id: str, svc: ServicesDep):
    if not await svc.storage.delete_product(product_id):
        raise HTTPException(status_code=404, detail="Producto no encontrado")
    return {"deleted": product_id}


@app.post("/api/refresh-all")
async def api_refresh_all(svc: ServicesDep):
    return await tracker.refresh_all_products(
        svc.storage, svc.http, svc.token, svc.refresh_delay, svc.max_refresh
    )


@app.post("/api/demo/{scenario}")
async def api_demo(scenario: str, svc: ServicesDep):
    if scenario not in tracker.DEMO_SCENARIOS:
        raise HTTPException(status_code=400, detail="Escenario inválido")
    product_id = await tracker.seed_demo_data(svc.storage, scenario)
    return await tracker.get_product_report(svc.storage, product_id)
