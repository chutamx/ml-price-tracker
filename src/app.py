"""API FastAPI compartida por el servidor local (server.py) y el Cloudflare Worker (worker.py).

Las dependencias (almacenamiento, cliente HTTP, token) se resuelven por request:
- En Workers, el runtime inyecta los bindings en ``request.scope["env"]`` → D1 + fetch nativo.
- En local, ``server.py`` deja un ``Services`` en ``app.state.services`` → SQLite + httpx.

Si el Worker tiene ``ACCESS_TEAM_DOMAIN`` y ``ACCESS_AUD``, toda petición debe traer un JWT
válido de Cloudflare Access (ver access.py); si no, se responde 401/403.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Annotated
from urllib.parse import urlencode

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

import tracker
from access import AccessError, get_verifier
from http_client import HttpClient, WorkersFetchClient
from meli_auth import DEFAULT_API_BASE, DEFAULT_AUTH_URL, MeliAuth, MeliAuthError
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
    read_only: bool = False
    meli_client_id: str | None = None
    meli_client_secret: str | None = None
    meli_redirect_uri: str | None = None
    meli_auth_url: str = DEFAULT_AUTH_URL
    meli_api_base: str = DEFAULT_API_BASE
    _meli: MeliAuth | None = field(default=None, repr=False)

    @property
    def meli(self) -> MeliAuth:
        """Gestor OAuth de Mercado Libre (token estático ``token`` como respaldo)."""
        if self._meli is None:
            self._meli = MeliAuth(
                self.storage,
                self.http,
                client_id=self.meli_client_id,
                client_secret=self.meli_client_secret,
                static_token=self.token,
                auth_url=self.meli_auth_url,
                api_base=self.meli_api_base,
            )
        return self._meli


def _env_value(env: object, name: str, default: str | None = None) -> str | None:
    """Lee una var/secret del binding env del Worker (devuelve default si no existe)."""
    try:
        value = getattr(env, name)
    except Exception:  # noqa: BLE001 - JsProxy puede lanzar distintos errores
        return default
    return default if value is None else str(value)


def is_truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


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
        read_only=is_truthy(_env_value(env, "READ_ONLY")),
        meli_client_id=_env_value(env, "MELI_CLIENT_ID"),
        meli_client_secret=_env_value(env, "MELI_CLIENT_SECRET"),
        meli_redirect_uri=_env_value(env, "MELI_REDIRECT_URI") or None,
        meli_auth_url=_env_value(env, "MELI_AUTH_URL") or DEFAULT_AUTH_URL,
        meli_api_base=_env_value(env, "MELI_API_BASE") or DEFAULT_API_BASE,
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

READ_ONLY_DETAIL = (
    "Modo demostración (solo lectura): esta instancia pública no permite agregar, actualizar ni "
    "borrar productos, ni conectar cuentas de Mercado Libre. Prueba las demos."
)


async def require_writable(svc: ServicesDep) -> None:
    """Bloquea las operaciones de escritura cuando READ_ONLY está activo (instancia pública)."""
    if svc.read_only:
        raise HTTPException(status_code=403, detail=READ_ONLY_DETAIL)


Writable = Depends(require_writable)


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
    url: str = Field(..., min_length=6, max_length=2048)  # URL, link corto o ID (MLM123…)


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}


@app.get("/api/me")
async def api_me(request: Request, svc: ServicesDep):
    return {
        "user": request.state.user,
        "access_enabled": bool(svc.access_team_domain and svc.access_aud),
        "read_only": svc.read_only,
    }


@app.post("/api/track", dependencies=[Writable])
async def track_url(req: TrackRequest, svc: ServicesDep):
    try:
        token = await svc.meli.get_access_token()
        product = await tracker.fetch_ml_product(req.url.strip(), svc.http, token)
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


@app.post("/api/products/{product_id}/refresh", dependencies=[Writable])
async def api_refresh_product(product_id: str, svc: ServicesDep):
    product = await svc.storage.get_product(product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Producto no encontrado")
    if product_id.startswith(tracker.DEMO_PREFIX):
        raise HTTPException(status_code=400, detail="Los productos demo no se actualizan.")
    try:
        token = await svc.meli.get_access_token()
        snapshot = await tracker.fetch_ml_product(product["url"], svc.http, token)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    await svc.storage.save_snapshot(snapshot)
    return await tracker.get_product_report(svc.storage, product_id)


@app.delete("/api/products/{product_id}", dependencies=[Writable])
async def api_delete_product(product_id: str, svc: ServicesDep):
    if not await svc.storage.delete_product(product_id):
        raise HTTPException(status_code=404, detail="Producto no encontrado")
    return {"deleted": product_id}


@app.post("/api/refresh-all", dependencies=[Writable])
async def api_refresh_all(svc: ServicesDep):
    token = await svc.meli.get_access_token()
    return await tracker.refresh_all_products(
        svc.storage, svc.http, token, svc.refresh_delay, svc.max_refresh
    )


@app.post("/api/demo/{scenario}")
async def api_demo(scenario: str, svc: ServicesDep):
    if scenario not in tracker.DEMO_SCENARIOS:
        raise HTTPException(status_code=400, detail="Escenario inválido")
    if svc.read_only:
        # En la instancia pública no se regenera la demo en cada clic (evita escrituras masivas):
        # solo si no existe o si su último dato tiene más de un día.
        demo_id = tracker.demo_points(scenario)[0]["id"]
        report = await tracker.get_product_report(svc.storage, demo_id)
        if report and report["history"]:
            last = datetime.fromisoformat(report["history"][-1]["recorded_at"])
            last = last if last.tzinfo else last.replace(tzinfo=UTC)
            if datetime.now(UTC) - last < timedelta(days=1):
                return report
    product_id = await tracker.seed_demo_data(svc.storage, scenario)
    return await tracker.get_product_report(svc.storage, product_id)


# ---------------------------------------------------------------------------
# Conexión OAuth con Mercado Libre
# ---------------------------------------------------------------------------

MELI_STATE_COOKIE = "meli_oauth_state"


def _meli_redirect_uri(request: Request, svc: Services) -> str:
    # Debe coincidir EXACTAMENTE con la "Redirect URI" registrada en la app de ML.
    return svc.meli_redirect_uri or str(request.url_for("meli_callback"))


@app.get("/api/meli/status")
async def meli_status(request: Request, svc: ServicesDep):
    return {**await svc.meli.status(), "redirect_uri": _meli_redirect_uri(request, svc)}


@app.get("/api/meli/connect", dependencies=[Writable])
async def meli_connect(request: Request, svc: ServicesDep):
    if not svc.meli.configured:
        raise HTTPException(
            status_code=400,
            detail="Configura MELI_CLIENT_ID y MELI_CLIENT_SECRET para conectar Mercado Libre.",
        )
    state = await svc.meli.issue_state()
    response = RedirectResponse(
        svc.meli.authorization_url(_meli_redirect_uri(request, svc), state), status_code=302
    )
    response.set_cookie(
        MELI_STATE_COOKIE,
        state,
        max_age=600,
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="lax",
        path="/api/meli",
    )
    return response


@app.get("/api/meli/callback", name="meli_callback", dependencies=[Writable])
async def meli_callback(
    request: Request,
    svc: ServicesDep,
    code: str | None = None,
    state: str = "",
    error: str | None = None,
    error_description: str | None = None,
):
    def back_to_dashboard(result: str, message: str | None = None) -> RedirectResponse:
        query = {"meli": result, **({"msg": message[:300]} if message else {})}
        response = RedirectResponse(f"/?{urlencode(query)}", status_code=302)
        response.delete_cookie(MELI_STATE_COOKIE, path="/api/meli")
        return response

    if error:
        return back_to_dashboard("error", error_description or error)
    try:
        await svc.meli.verify_state(state, request.cookies.get(MELI_STATE_COOKIE))
        if not code:
            raise MeliAuthError("Mercado Libre no devolvió el código de autorización.")
        await svc.meli.exchange_code(code, _meli_redirect_uri(request, svc))
    except MeliAuthError as exc:
        return back_to_dashboard("error", str(exc))
    return back_to_dashboard("connected")


@app.post("/api/meli/disconnect", dependencies=[Writable])
async def meli_disconnect(svc: ServicesDep):
    return {"disconnected": await svc.meli.disconnect()}
