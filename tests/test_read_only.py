"""Modo demostración (READ_ONLY): la instancia pública solo permite leer y ver demos."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from conftest import FakeD1
from fastapi.testclient import TestClient

import app as app_module
import server
import tracker

URL = "https://articulo.mercadolibre.com.mx/MLM-1234567890-x"


def worker_client(env):
    async def asgi_with_env(scope, receive, send):
        scope["env"] = env
        await app_module.app(scope, receive, send)

    return TestClient(asgi_with_env, base_url="https://demo.example.com")


@pytest.fixture
def env():
    return SimpleNamespace(DB=FakeD1(), READ_ONLY="1", MELI_CLIENT_ID="cid", MELI_CLIENT_SECRET="s")


@pytest.mark.parametrize("value", ["1", "true", "TRUE", " yes ", "on"])
def test_truthy_values(value):
    assert app_module.is_truthy(value)


@pytest.mark.parametrize("value", [None, "", "0", "false", "no"])
def test_falsy_values(value):
    assert not app_module.is_truthy(value)


def test_reads_and_demos_work(env):
    with worker_client(env) as c:
        assert c.get("/api/me").json()["read_only"] is True
        assert (
            c.post("/api/demo/fake_bf").json()["analysis"]["verdict"]
            == "MARKETING / OFERTA INFLADA"
        )
        assert [p["id"] for p in c.get("/api/products").json()] == ["MLMDEMO01"]
        assert c.get("/api/products/MLMDEMO01").status_code == 200
        assert c.get("/api/meli/status").status_code == 200
        assert c.get("/healthz").status_code == 200


@pytest.mark.parametrize(
    ("method", "path", "kwargs"),
    [
        ("post", "/api/track", {"json": {"url": URL}}),
        ("post", "/api/products/MLMDEMO01/refresh", {}),
        ("delete", "/api/products/MLMDEMO01", {}),
        ("post", "/api/refresh-all", {}),
        ("get", "/api/meli/connect", {"follow_redirects": False}),
        ("get", "/api/meli/callback?code=x&state=a.b.c", {"follow_redirects": False}),
        ("post", "/api/meli/disconnect", {}),
    ],
)
def test_writes_are_blocked(env, method, path, kwargs):
    with worker_client(env) as c:
        c.post("/api/demo/fake_bf")
        res = getattr(c, method)(path, **kwargs)
        assert res.status_code == 403
        assert "solo lectura" in res.json()["detail"]
        assert len(c.get("/api/products").json()) == 1  # nada se borró


async def test_demo_is_not_reseeded_on_every_click(env):
    with worker_client(env) as c:
        c.post("/api/demo/real_deal")
    storage = app_module.services_from_worker_env(env).storage
    history_before = await storage.get_history("MLMDEMO02")
    with worker_client(env) as c:
        for _ in range(3):
            assert c.post("/api/demo/real_deal").status_code == 200
    assert await storage.get_history("MLMDEMO02") == history_before  # sin escrituras nuevas


async def test_stale_demo_is_reseeded(env):
    storage = app_module.services_from_worker_env(env).storage
    product, points = tracker.demo_points("real_deal", now=datetime.now(UTC) - timedelta(days=3))
    await storage.save_snapshots(product, points)
    with worker_client(env) as c:
        report = c.post("/api/demo/real_deal").json()
    last = datetime.fromisoformat(report["history"][-1]["recorded_at"])
    assert datetime.now(UTC) - last < timedelta(hours=1)
    assert len(report["history"]) == 61  # se regeneró, no se duplicó


def test_local_server_read_only(tmp_path, monkeypatch):
    monkeypatch.setenv("ML_TRACKER_DB", str(tmp_path / "ro.db"))
    monkeypatch.setenv("READ_ONLY", "true")
    with TestClient(server.app) as c:
        assert c.get("/api/me").json()["read_only"] is True
        assert c.post("/api/track", json={"url": URL}).status_code == 403
