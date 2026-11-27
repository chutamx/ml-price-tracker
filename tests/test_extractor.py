from pathlib import Path

import httpx
import pytest

import tracker
from tracker import _parse_price_text, extract_ml_id, fetch_ml_product

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("12,499.50", 12499.5),
        ("12.499,50", 12499.5),
        ("$ 12.499", 12499.0),
        ("1,299", 1299.0),
        ("99,90", 99.9),
        ("5399", 5399.0),
        ("", None),
        ("gratis", None),
    ],
)
def test_parse_price_text(text, expected):
    assert _parse_price_text(text) == expected


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://articulo.mercadolibre.com.mx/MLM-1234567890-audifonos-_JM", "MLM1234567890"),
        (
            "https://www.mercadolibre.com.mx/apple-iphone-15-pro-max-256-gb/p/MLM27172670",
            "MLM27172670",
        ),
        (
            "https://www.mercadolibre.com.ar/samsung-galaxy/p/MLA23456789#wid=MLA111111111",
            "MLA23456789",
        ),
        ("https://produto.mercadolivre.com.br/MLB-3456789012-tenis", "MLB3456789012"),
        ("mlm-9876543210", "MLM9876543210"),
    ],
)
def test_extract_ml_id(url, expected):
    assert extract_ml_id(url) == expected


@pytest.mark.parametrize(
    "url",
    ["https://www.google.com", "https://www.mercadolibre.com.mx/ofertas", "pro-max-256-gb", ""],
)
def test_extract_ml_id_invalid(url):
    with pytest.raises(ValueError):
        extract_ml_id(url)


def _fake_get(responses, calls):
    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        status, body = responses[url] if url in responses else responses["*"]
        if isinstance(body, dict):
            return httpx.Response(status, json=body, request=httpx.Request("GET", url))
        return httpx.Response(status, text=body, request=httpx.Request("GET", url))

    return fake_get


URL = "https://articulo.mercadolibre.com.mx/MLM-1234567890-audifonos-_JM"


def test_scraping_json_ld(monkeypatch, product_html):
    calls = []
    monkeypatch.setattr(tracker.httpx, "get", _fake_get({"*": (200, product_html)}, calls))
    product = fetch_ml_product(URL)
    assert product == {
        "id": "MLM1234567890",
        "url": URL,
        "title": "Audífonos Bluetooth X Cancelación De Ruido",
        "currency": "MXN",
        "price": 5399.0,
        "original_price": 7499.0,
    }
    assert len(calls) == 1  # sin token no se toca la API


def test_scraping_dom_fallback_with_cents(monkeypatch):
    html = (FIXTURES / "product_page_dom_only.html").read_text(encoding="utf-8")
    monkeypatch.setattr(tracker.httpx, "get", _fake_get({"*": (200, html)}, []))
    product = fetch_ml_product(URL)
    assert product["title"] == "Monitor 27 Pulgadas"
    assert product["price"] == 10499.5
    assert product["original_price"] == 12999.0


def test_scraping_without_price_raises(monkeypatch):
    monkeypatch.setattr(
        tracker.httpx, "get", _fake_get({"*": (200, "<html><body>captcha</body></html>")}, [])
    )
    with pytest.raises(RuntimeError, match="No se pudo extraer el precio"):
        fetch_ml_product(URL)


def test_scraping_http_error(monkeypatch):
    monkeypatch.setattr(tracker.httpx, "get", _fake_get({"*": (403, "forbidden")}, []))
    with pytest.raises(httpx.HTTPStatusError):
        fetch_ml_product(URL)


def test_api_item_with_token(monkeypatch):
    monkeypatch.setenv("MELI_ACCESS_TOKEN", "APP_USR-test")
    calls = []
    api_body = {
        "title": "Audífonos API",
        "price": 4999,
        "original_price": 6999,
        "currency_id": "MXN",
        "permalink": URL,
    }
    responses = {"https://api.mercadolibre.com/items/MLM1234567890": (200, api_body)}
    monkeypatch.setattr(tracker.httpx, "get", _fake_get(responses, calls))
    product = fetch_ml_product(URL)
    assert product["title"] == "Audífonos API"
    assert product["price"] == 4999.0
    assert product["original_price"] == 6999.0
    assert calls[0][1]["headers"]["Authorization"] == "Bearer APP_USR-test"


def test_api_catalog_with_token(monkeypatch):
    monkeypatch.setenv("MELI_ACCESS_TOKEN", "APP_USR-test")
    url = "https://www.mercadolibre.com.mx/iphone-15-pro-max/p/MLM27172670"
    body = {"name": "iPhone 15", "buy_box_winner": {"price": 20999, "currency_id": "MXN"}}
    responses = {"https://api.mercadolibre.com/products/MLM27172670": (200, body)}
    monkeypatch.setattr(tracker.httpx, "get", _fake_get(responses, []))
    product = fetch_ml_product(url)
    assert product["id"] == "MLM27172670"
    assert product["price"] == 20999.0
    assert product["original_price"] is None


def test_api_403_falls_back_to_scraping(monkeypatch, product_html):
    monkeypatch.setenv("MELI_ACCESS_TOKEN", "expired")
    calls = []
    responses = {
        "https://api.mercadolibre.com/items/MLM1234567890": (403, {"message": "forbidden"}),
        "*": (200, product_html),
    }
    monkeypatch.setattr(tracker.httpx, "get", _fake_get(responses, calls))
    product = fetch_ml_product(URL)
    assert product["price"] == 5399.0
    assert [c[0] for c in calls] == ["https://api.mercadolibre.com/items/MLM1234567890", URL]
