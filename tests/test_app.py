import pytest
from fastapi.testclient import TestClient

import app as app_module
import tracker

URL = "https://articulo.mercadolibre.com.mx/MLM-1234567890-audifonos-_JM"


def fake_product(price=5399.0, original=None):
    return {
        "id": "MLM1234567890",
        "url": URL,
        "title": "Audífonos X",
        "currency": "MXN",
        "price": price,
        "original_price": original,
    }


@pytest.fixture
def client():
    with TestClient(app_module.app) as c:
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


def test_track_flow(client, monkeypatch):
    monkeypatch.setattr(app_module, "fetch_ml_product", lambda url: fake_product())
    res = client.post("/api/track", json={"url": URL})
    assert res.status_code == 200
    body = res.json()
    assert body["product"]["id"] == "MLM1234567890"
    assert body["analysis"]["verdict"] == "EN OBSERVACIÓN"

    products = client.get("/api/products").json()
    assert products[0]["latest_price"] == 5399.0
    assert products[0]["points"] == 1

    monkeypatch.setattr(app_module, "fetch_ml_product", lambda url: fake_product(price=5199.0))
    res = client.post("/api/products/MLM1234567890/refresh")
    assert res.status_code == 200
    assert len(res.json()["history"]) == 2

    assert client.delete("/api/products/MLM1234567890").status_code == 200
    assert client.get("/api/products/MLM1234567890").status_code == 404
    assert client.delete("/api/products/MLM1234567890").status_code == 404


def test_track_invalid_url(client):
    res = client.post("/api/track", json={"url": "https://www.google.com/search"})
    assert res.status_code == 400
    assert "ID válido" in res.json()["detail"]


def test_track_upstream_error(client, monkeypatch):
    def boom(url):
        raise RuntimeError("bloqueo anti-bot")

    monkeypatch.setattr(app_module, "fetch_ml_product", boom)
    res = client.post("/api/track", json={"url": URL})
    assert res.status_code == 502
    assert "anti-bot" in res.json()["detail"]


def test_refresh_demo_rejected(client):
    client.post("/api/demo/fake_bf")
    assert client.post("/api/products/MLMDEMO01/refresh").status_code == 400
    assert client.post("/api/products/NOEXISTE/refresh").status_code == 404


def test_refresh_all_skips_demos_and_survives_errors(client, monkeypatch):
    client.post("/api/demo/fake_bf")
    tracker.save_snapshot(fake_product())
    tracker.save_snapshot({**fake_product(), "id": "MLM999999999", "url": URL + "?b"})

    seen = []

    def fake_fetch(url):
        seen.append(url)
        if url.endswith("?b"):
            raise RuntimeError("timeout")
        return fake_product(price=5000.0)

    monkeypatch.setattr(app_module, "fetch_ml_product", fake_fetch)
    result = client.post("/api/refresh-all").json()
    assert result == {"updated": 1, "failed": 1}
    assert "https://www.mercadolibre.com.mx/demo-black-friday" not in seen
    assert len(tracker.get_product_report("MLM1234567890")["history"]) == 2


def test_scheduler_starts_when_enabled(monkeypatch):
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

    monkeypatch.setattr(app_module, "BackgroundScheduler", FakeScheduler)
    with TestClient(app_module.app):
        pass
    func, trigger, kwargs = started["job"]
    assert func is app_module.refresh_all_products
    assert trigger == "interval"
    assert kwargs["hours"] == 12.0
    assert started["running"] and started["stopped"]
