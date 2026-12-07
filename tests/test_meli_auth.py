"""Conexión OAuth con Mercado Libre: autorización, intercambio, renovación y uso del token."""

import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
from conftest import FakeD1, FakeHttp
from fastapi.testclient import TestClient

import app as app_module
import server
from meli_auth import PROVIDER, MeliAuth, MeliAuthError

TOKEN_URL = "https://api.mercadolibre.com/oauth/token"
ME_URL = "https://api.mercadolibre.com/users/me"
REDIRECT = "https://tracker.example.workers.dev/api/meli/callback"


def token_body(n=1, refresh=True, expires_in=21600):
    body = {"access_token": f"APP_USR-access-{n}", "expires_in": expires_in, "user_id": 123}
    if refresh:
        body["refresh_token"] = f"TG-refresh-{n}"
    return body


def make_auth(storage, responses=None, **kw):
    http = FakeHttp(responses or {})
    params = {"client_id": "cid", "client_secret": "csecret", **kw}
    return MeliAuth(storage, http, **params), http


async def expire_token(storage, minutes=0):
    record = await storage.get_oauth_token(PROVIDER)
    record["expires_at"] = (datetime.now(UTC) + timedelta(minutes=minutes)).isoformat()
    await storage.save_oauth_token(PROVIDER, record)


# -- state anti-CSRF -----------------------------------------------------------------


async def test_state_roundtrip_and_rejections(storage):
    auth, _ = make_auth(storage)
    state = auth.new_state()
    auth.check_state(state, state)
    auth.check_state(state, None)  # sin cookie (otro navegador): se valida firma y vigencia
    with pytest.raises(MeliAuthError, match="no coincide"):
        auth.check_state(state, auth.new_state())
    forged = state.rsplit(".", 1)[0] + ".firmafalsa"
    with pytest.raises(MeliAuthError, match="Firma"):
        auth.check_state(forged, forged)
    with pytest.raises(MeliAuthError, match="mal formado"):
        auth.check_state("x", "x")
    old = auth.new_state(now=time.time() - 3600)
    with pytest.raises(MeliAuthError, match="demasiado"):
        auth.check_state(old, old)


async def test_authorization_url(storage):
    auth, _ = make_auth(storage)
    url = urlparse(auth.authorization_url(REDIRECT, "st"))
    assert url.netloc == "auth.mercadolibre.com.mx"
    qs = parse_qs(url.query)
    assert qs == {
        "response_type": ["code"],
        "client_id": ["cid"],
        "redirect_uri": [REDIRECT],
        "state": ["st"],
    }
    unconfigured, _ = make_auth(storage, client_id=None)
    with pytest.raises(MeliAuthError, match="MELI_CLIENT_ID"):
        unconfigured.authorization_url(REDIRECT, "st")


# -- intercambio, renovación y uso ---------------------------------------------------


async def test_exchange_code_saves_tokens_and_nickname(storage):
    auth, http = make_auth(
        storage, {TOKEN_URL: (200, token_body(1)), ME_URL: (200, {"nickname": "COMPRADOR"})}
    )
    await auth.exchange_code("TG-code", REDIRECT)
    url, sent = http.calls[0]
    assert url == TOKEN_URL
    assert sent["POST"] == {
        "client_id": "cid",
        "client_secret": "csecret",
        "grant_type": "authorization_code",
        "code": "TG-code",
        "redirect_uri": REDIRECT,
    }
    assert http.calls[1][1]["Authorization"] == "Bearer APP_USR-access-1"
    status = await auth.status()
    assert status["connected"] and status["source"] == "oauth"
    assert status["nickname"] == "COMPRADOR" and status["user_id"] == "123"
    assert status["can_refresh"] is True
    assert await auth.get_access_token() == "APP_USR-access-1"


async def test_exchange_code_error(storage):
    auth, _ = make_auth(
        storage, {TOKEN_URL: (400, {"error": "invalid_grant", "message": "code expired"})}
    )
    with pytest.raises(MeliAuthError, match="code expired"):
        await auth.exchange_code("viejo", REDIRECT)
    assert await storage.get_oauth_token(PROVIDER) is None


async def test_refresh_rotates_single_use_refresh_token(storage):
    auth, http = make_auth(
        storage,
        {TOKEN_URL: [(200, token_body(1)), (200, token_body(2))], ME_URL: (200, {"nickname": "N"})},
    )
    await auth.exchange_code("code", REDIRECT)
    await expire_token(storage, minutes=5)  # dentro del margen → se renueva
    assert await auth.get_access_token() == "APP_USR-access-2"
    refresh_call = http.calls[-1][1]["POST"]
    assert refresh_call["grant_type"] == "refresh_token"
    assert refresh_call["refresh_token"] == "TG-refresh-1"
    record = await storage.get_oauth_token(PROVIDER)
    assert record["refresh_token"] == "TG-refresh-2"  # el nuevo reemplaza al usado
    assert record["nickname"] == "N"  # se conserva entre renovaciones


async def test_refresh_keeps_previous_refresh_token_if_not_returned(storage):
    auth, _ = make_auth(
        storage, {TOKEN_URL: [(200, token_body(1)), (200, token_body(2, refresh=False))]}
    )
    await auth.exchange_code("code", REDIRECT)
    await expire_token(storage)
    assert await auth.get_access_token() == "APP_USR-access-2"
    assert (await storage.get_oauth_token(PROVIDER))["refresh_token"] == "TG-refresh-1"


async def test_refresh_failure_falls_back_to_static_token(storage):
    auth, _ = make_auth(
        storage,
        {TOKEN_URL: [(200, token_body(1)), (400, {"error": "invalid_grant"})]},
        static_token="APP_USR-estatico",
    )
    await auth.exchange_code("code", REDIRECT)
    await expire_token(storage, minutes=-1)
    assert await auth.get_access_token() == "APP_USR-estatico"


async def test_refresh_failure_uses_token_renewed_concurrently(storage):
    auth, _ = make_auth(storage, {TOKEN_URL: [(200, token_body(1))]})
    await auth.exchange_code("code", REDIRECT)
    await expire_token(storage, minutes=5)  # aún vigente pero en margen de renovación

    async def failing_refresh(record):
        # Simula que otra petición ya usó el refresh token y guardó uno nuevo.
        await storage.save_oauth_token(
            PROVIDER,
            {
                **record,
                "access_token": "APP_USR-otro",
                "expires_at": (datetime.now(UTC) + timedelta(hours=6)).isoformat(),
            },
        )
        raise MeliAuthError("invalid_grant")

    auth.refresh = failing_refresh
    assert await auth.get_access_token() == "APP_USR-otro"


async def test_without_refresh_token_or_credentials(storage):
    auth, _ = make_auth(storage, {TOKEN_URL: (200, token_body(1, refresh=False))})
    await auth.exchange_code("code", REDIRECT)
    with pytest.raises(MeliAuthError, match="offline_access"):
        await auth.refresh(await storage.get_oauth_token(PROVIDER))

    no_creds, _ = make_auth(storage, client_id=None, static_token="estatico")
    await expire_token(storage, minutes=-1)
    assert await no_creds.get_access_token() == "estatico"


async def test_static_token_and_disconnect(storage):
    auth, _ = make_auth(storage, static_token=" APP_USR-fijo ")
    assert await auth.get_access_token() == "APP_USR-fijo"
    assert (await auth.status())["source"] == "static"
    assert await auth.disconnect() is False
    bare, _ = make_auth(storage, client_id=None, client_secret=None)
    assert (await bare.status())["source"] is None
    assert await bare.get_access_token() is None


async def test_nickname_failure_is_not_fatal(storage):
    auth, _ = make_auth(storage, {TOKEN_URL: (200, token_body(1)), ME_URL: (0, OSError("timeout"))})
    record = await auth.exchange_code("code", REDIRECT)
    assert record["nickname"] is None


# -- Flujo completo por la API (como en el Worker) -----------------------------------


@pytest.fixture
def worker_env(monkeypatch, product_html):
    http = FakeHttp(
        {
            TOKEN_URL: [(200, token_body(1)), (200, token_body(2))],
            ME_URL: (200, {"nickname": "COMPRADOR"}),
            "https://api.mercadolibre.com/items/MLM1234567890": (
                200,
                {"title": "Vía API", "price": 999, "currency_id": "MXN"},
            ),
        }
    )
    monkeypatch.setattr(app_module, "WorkersFetchClient", lambda: http)
    env = SimpleNamespace(DB=FakeD1(), MELI_CLIENT_ID="cid", MELI_CLIENT_SECRET="csecret")
    return env, http


def client_for(env):
    async def asgi_with_env(scope, receive, send):
        scope["env"] = env
        await app_module.app(scope, receive, send)

    return TestClient(asgi_with_env, base_url="https://tracker.example.workers.dev")


def test_oauth_flow_end_to_end(worker_env):
    env, http = worker_env
    with client_for(env) as c:
        status = c.get("/api/meli/status").json()
        assert status["configured"] and not status["connected"]
        assert status["redirect_uri"] == REDIRECT

        res = c.get("/api/meli/connect", follow_redirects=False)
        assert res.status_code == 302
        location = urlparse(res.headers["location"])
        state = parse_qs(location.query)["state"][0]
        cookie = res.headers["set-cookie"]
        assert "meli_oauth_state=" in cookie and "HttpOnly" in cookie and "Secure" in cookie
        # El cliente guarda la cookie del Set-Cookie y la envía en el callback (como el navegador).

        res = c.get(
            "/api/meli/callback",
            params={"code": "TG-code", "state": state},
            follow_redirects=False,
        )
        assert res.status_code == 302
        assert res.headers["location"] == "/?meli=connected"

        status = c.get("/api/meli/status").json()
        assert status["connected"] and status["nickname"] == "COMPRADOR"

        # Con el token OAuth, /api/track usa la API oficial (sin scraping).
        body = c.post(
            "/api/track", json={"url": "https://articulo.mercadolibre.com.mx/MLM-1234567890-x"}
        ).json()
        assert body["product"]["title"] == "Vía API"
        api_call = [h for u, h in http.calls if u.endswith("/items/MLM1234567890")][0]
        assert api_call["Authorization"] == "Bearer APP_USR-access-1"

        assert c.post("/api/meli/disconnect").json() == {"disconnected": True}
        assert c.get("/api/meli/status").json()["connected"] is False


def test_callback_rejects_bad_state_and_ml_errors(worker_env):
    env, _ = worker_env
    with client_for(env) as c:
        c.cookies.set("meli_oauth_state", "otro", path="/api/meli")
        res = c.get(
            "/api/meli/callback",
            params={"code": "x", "state": "a.b.c"},
            follow_redirects=False,
        )
        assert res.headers["location"].startswith("/?meli=error")
        assert "CSRF" in parse_qs(urlparse(res.headers["location"]).query)["msg"][0]

        res = c.get(
            "/api/meli/callback",
            params={"error": "access_denied", "error_description": "El usuario canceló"},
            follow_redirects=False,
        )
        assert parse_qs(urlparse(res.headers["location"]).query)["msg"] == ["El usuario canceló"]

        c.cookies.clear()
        state = c.get("/api/meli/connect", follow_redirects=False).headers["location"]
        state = parse_qs(urlparse(state).query)["state"][0]
        res = c.get(
            "/api/meli/callback",
            params={"state": state},
            follow_redirects=False,
        )
        assert "código" in parse_qs(urlparse(res.headers["location"]).query)["msg"][0]


def test_callback_in_another_browser_without_cookie(worker_env):
    """Reproduce Android: se inicia en el navegador y vuelve en el de la app de ML."""
    env, _ = worker_env
    with client_for(env) as browser:
        location = browser.get("/api/meli/connect", follow_redirects=False).headers["location"]
    state = parse_qs(urlparse(location).query)["state"][0]
    with client_for(env) as ml_app_webview:  # sin la cookie del primer navegador
        res = ml_app_webview.get(
            "/api/meli/callback", params={"code": "TG-code", "state": state}, follow_redirects=False
        )
        assert res.headers["location"] == "/?meli=connected"
        # El state es de un solo uso: repetir el callback falla.
        again = ml_app_webview.get(
            "/api/meli/callback", params={"code": "TG-code", "state": state}, follow_redirects=False
        )
        assert "ya se usó" in parse_qs(urlparse(again.headers["location"]).query)["msg"][0]


async def test_signed_but_never_issued_state_is_rejected(storage):
    auth, _ = make_auth(storage)
    with pytest.raises(MeliAuthError, match="ya se usó o no es válido"):
        await auth.verify_state(auth.new_state())  # firmado, pero nunca guardado en el servidor
    issued = await auth.issue_state()
    await auth.verify_state(issued)
    with pytest.raises(MeliAuthError, match="ya se usó"):
        await auth.verify_state(issued)


def test_connect_requires_credentials():
    with client_for(SimpleNamespace(DB=FakeD1())) as c:
        res = c.get("/api/meli/connect", follow_redirects=False)
    assert res.status_code == 400
    assert "MELI_CLIENT_ID" in res.json()["detail"]


def test_redirect_uri_override():
    env = SimpleNamespace(DB=FakeD1(), MELI_REDIRECT_URI="https://mi.dominio/api/meli/callback")
    with client_for(env) as c:
        assert (
            c.get("/api/meli/status").json()["redirect_uri"]
            == "https://mi.dominio/api/meli/callback"
        )


async def test_cron_job_uses_oauth_token(tmp_path, monkeypatch, product_html):
    monkeypatch.setenv("ML_TRACKER_DB", str(tmp_path / "cron.db"))
    monkeypatch.setenv("MELI_CLIENT_ID", "cid")
    monkeypatch.setenv("MELI_CLIENT_SECRET", "csecret")
    svc = server.build_services()
    await svc.storage.init()
    svc.http = FakeHttp({TOKEN_URL: [(200, token_body(1))], "*": (200, product_html)})
    svc.refresh_delay = 0
    await svc.meli.exchange_code("code", REDIRECT)
    monkeypatch.setattr(server.app.state, "services", svc, raising=False)
    await server.refresh_job()  # sin productos: no falla y no gasta el refresh token
    assert (await svc.storage.get_oauth_token(PROVIDER))["access_token"] == "APP_USR-access-1"
