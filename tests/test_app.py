from types import SimpleNamespace

import pytest
from conftest import FakeD1, FakeHttp
from fastapi.testclient import TestClient

import app as app_module
import server
from http_client import WorkersFetchClient

URL = "https://articulo.mercadolibre.com.mx/MLM-1234567890-audifonos-_JM"


@pytest.fixture
def client(tmp_path, monkeypatch, product_html):
    monkeypatch.setenv("ML_TRACKER_DB", str(tmp_path / "app.db"))
    with TestClient(server.app) as c:
        c.http = FakeHttp({"*": (200, product_html)})
        server.app.state.services.http = c.http
        yield c


def test_healthz_and_dashboard(client):
    assert client.get("/healthz").json() == {"status": "ok"}
    res = client.get("/")
    assert res.status_code == 200
    assert "chart.js@4" in res.text
    assert "ML Price Tracker" in res.text


def test_demo_endpoints(client):
    res = client.post("/api/demo/fake_bf")
    assert res.status_code == 200
    assert res.json()["analysis"]["verdict"] == "MARKETING / OFERTA INFLADA"
    res = client.post("/api/demo/real_deal")
    assert res.json()["analysis"]["verdict"] == "OFERTA REAL (MÍNIMO HISTÓRICO)"
    assert client.post("/api/demo/otro").status_code == 400
    ids = {p["id"] for p in client.get("/api/products").json()}
    assert ids == {"MLMDEMO01", "MLMDEMO02"}


def test_track_refresh_delete_flow(client):
    res = client.post("/api/track", json={"url": URL})
    assert res.status_code == 200
    body = res.json()
    assert body["product"]["id"] == "MLM1234567890"
    assert body["analysis"]["verdict"] == "EN OBSERVACIÓN"

    products = client.get("/api/products").json()
    assert products[0]["latest_price"] == 5399.0
    assert products[0]["points"] == 1

    res = client.post("/api/products/MLM1234567890/refresh")
    assert res.status_code == 200
    assert len(res.json()["history"]) == 2

    assert client.post("/api/refresh-all").json() == {"updated": 1, "failed": 0}

    assert client.delete("/api/products/MLM1234567890").status_code == 200
    assert client.get("/api/products/MLM1234567890").status_code == 404
    assert client.delete("/api/products/MLM1234567890").status_code == 404


def test_track_invalid_url(client):
    res = client.post("/api/track", json={"url": "https://www.google.com/search"})
    assert res.status_code == 400
    assert "ID válido" in res.json()["detail"]


def test_track_upstream_error(client):
    client.http.responses = {"*": (200, "<html>captcha</html>")}
    res = client.post("/api/track", json={"url": URL})
    assert res.status_code == 502
    assert "bloquea la lectura" in res.json()["detail"]


def test_refresh_errors(client):
    client.post("/api/demo/fake_bf")
    assert client.post("/api/products/MLMDEMO01/refresh").status_code == 400
    assert client.post("/api/products/NOEXISTE/refresh").status_code == 404
    client.post("/api/track", json={"url": URL})
    client.http.responses = {"*": (500, "boom")}
    assert client.post("/api/products/MLM1234567890/refresh").status_code == 502


def test_services_not_initialized():
    # Sin lifespan ni env de Workers, la API responde 503 en vez de fallar con 500.
    with TestClient(app_module.app) as c:
        app_module.app.state.services = None
        assert c.get("/api/products").status_code == 503


def test_services_from_worker_env():
    env = SimpleNamespace(DB=FakeD1(), MELI_ACCESS_TOKEN="tok", MAX_REFRESH_PER_RUN="10")
    svc = app_module.services_from_worker_env(env)
    assert isinstance(svc.http, WorkersFetchClient)
    assert svc.token == "tok"
    assert svc.max_refresh == 10
    assert svc.refresh_delay == 2.0

    bare = app_module.services_from_worker_env(SimpleNamespace(DB=FakeD1()))
    assert bare.token is None
    assert bare.max_refresh == 40


def test_worker_env_in_scope_uses_d1():
    """Simula el ASGI de Workers: los bindings llegan en scope['env']."""
    env = SimpleNamespace(DB=FakeD1())

    async def asgi_with_env(scope, receive, send):
        scope["env"] = env
        await app_module.app(scope, receive, send)

    with TestClient(asgi_with_env) as c:
        assert c.post("/api/demo/real_deal").status_code == 200
        assert [p["id"] for p in c.get("/api/products").json()] == ["MLMDEMO02"]


def test_scheduler_starts_when_enabled(tmp_path, monkeypatch):
    monkeypatch.setenv("ML_TRACKER_DB", str(tmp_path / "s.db"))
    monkeypatch.setenv("ENABLE_SCHEDULER", "1")
    monkeypatch.setenv("REFRESH_HOURS", "12")
    started = {}

    class FakeScheduler:
        def add_job(self, func, trigger, **kwargs):
            started["job"] = (func, trigger, kwargs)

        def start(self):
            started["running"] = True

        def shutdown(self, wait=True):
            started["stopped"] = True

    monkeypatch.setattr(server, "AsyncIOScheduler", FakeScheduler)
    with TestClient(server.app):
        pass
    func, trigger, kwargs = started["job"]
    assert func is server.refresh_job
    assert trigger == "interval"
    assert kwargs["hours"] == 12.0
    assert started["running"] and started["stopped"]


async def test_refresh_job_uses_app_services(tmp_path, monkeypatch, product_html):
    monkeypatch.setenv("ML_TRACKER_DB", str(tmp_path / "j.db"))
    svc = server.build_services()
    await svc.storage.init()
    svc.http = FakeHttp({"*": (200, product_html)})
    svc.refresh_delay = 0
    await svc.storage.save_snapshot(
        {"id": "MLM1234567890", "url": URL, "title": "x", "currency": "MXN", "price": 1.0}
    )
    monkeypatch.setattr(server.app.state, "services", svc, raising=False)
    await server.refresh_job()
    assert len(await svc.storage.get_history("MLM1234567890")) == 2
