"""Se ejecuta dos veces: contra SQLite y contra el D1 simulado (fixture `storage`)."""

from conftest import FakeHttp

import tracker

PRODUCT = {
    "id": "MLM1234567890",
    "url": "https://articulo.mercadolibre.com.mx/MLM-1234567890-x",
    "title": "Audífonos X",
    "currency": "MXN",
    "price": 5399.0,
    "original_price": None,
}


async def test_save_and_report(storage):
    await storage.save_snapshot(PRODUCT, recorded_at="2026-11-01T00:00:00+00:00")
    await storage.save_snapshot(
        {
            **PRODUCT,
            "title": "Audífonos X (nuevo título)",
            "price": 4999.0,
            "original_price": 6999.0,
        },
        recorded_at="2026-11-02T00:00:00+00:00",
    )
    product = await storage.get_product(PRODUCT["id"])
    assert product["title"] == "Audífonos X (nuevo título)"
    assert product["created_at"] == "2026-11-01T00:00:00+00:00"  # el upsert no lo pisa

    history = await storage.get_history(PRODUCT["id"])
    assert [h["price"] for h in history] == [5399.0, 4999.0]
    assert history[0]["original_price"] is None
    assert history[1]["original_price"] == 6999.0

    [row] = await storage.list_products()
    assert row["latest_price"] == 4999.0
    assert row["points"] == 2
    assert row["last_checked"] == "2026-11-02T00:00:00+00:00"


async def test_missing_product(storage):
    assert await storage.get_product("NOPE") is None
    assert await tracker.get_product_report(storage, "NOPE") is None
    assert await storage.delete_product("NOPE") is False


async def test_delete_product(storage):
    await storage.save_snapshot(PRODUCT)
    assert await storage.delete_product(PRODUCT["id"]) is True
    assert await storage.list_products() == []
    assert await storage.get_history(PRODUCT["id"]) == []


async def test_save_snapshots_empty_is_noop(storage):
    await storage.save_snapshots(PRODUCT, [])
    assert await storage.list_products() == []


async def test_refresh_all_skips_demos_orders_by_staleness_and_limits(storage, product_html):
    await tracker.seed_demo_data(storage, "fake_bf")
    stale = {**PRODUCT, "id": "MLM111111111", "url": "https://x.com/MLM-111111111-a"}
    fresh = {**PRODUCT, "id": "MLM222222222", "url": "https://x.com/MLM-222222222-b"}
    await storage.save_snapshot(stale, recorded_at="2026-01-01T00:00:00+00:00")
    await storage.save_snapshot(fresh, recorded_at="2026-06-01T00:00:00+00:00")

    http = FakeHttp({"*": (200, product_html)})
    result = await tracker.refresh_all_products(storage, http, delay_seconds=0, max_products=1)
    assert result == {"updated": 1, "failed": 0}
    assert [c[0] for c in http.calls] == [stale["url"]]  # el más antiguo primero, sin demos


async def test_refresh_all_survives_errors(storage, product_html):
    ok = {**PRODUCT, "id": "MLM111111111", "url": "https://x.com/MLM-111111111-a"}
    bad = {**PRODUCT, "id": "MLM222222222", "url": "https://x.com/MLM-222222222-b"}
    await storage.save_snapshot(ok)
    await storage.save_snapshot(bad)
    http = FakeHttp({ok["url"]: (200, product_html), bad["url"]: (503, "down")})
    result = await tracker.refresh_all_products(storage, http, delay_seconds=0.01)
    assert result == {"updated": 1, "failed": 1}
    assert len(await storage.get_history(ok["id"])) == 2
    assert len(await storage.get_history(bad["id"])) == 1
