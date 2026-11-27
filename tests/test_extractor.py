from pathlib import Path

import pytest
from conftest import FakeHttp

from http_client import HttpError
from tracker import _parse_price_text, extract_ml_id, fetch_ml_product

FIXTURES = Path(__file__).parent / "fixtures"
URL = "https://articulo.mercadolibre.com.mx/MLM-1234567890-audifonos-_JM"
API_ITEM = "https://api.mercadolibre.com/items/MLM1234567890"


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


async def test_scraping_json_ld_fast_path(product_html):
    http = FakeHttp({"*": (200, product_html)})
    product = await fetch_ml_product(URL, http)
    assert product == {
        "id": "MLM1234567890",
        "url": URL,
        "title": "Audífonos Bluetooth X Cancelación De Ruido",
        "currency": "MXN",
        "price": 5399.0,
        "original_price": 7499.0,
    }
    assert len(http.calls) == 1  # sin token no se toca la API
    assert "Mozilla" in http.calls[0][1]["User-Agent"]


async def test_scraping_dom_fallback_with_cents():
    html = (FIXTURES / "product_page_dom_only.html").read_text(encoding="utf-8")
    product = await fetch_ml_product(URL, FakeHttp({"*": (200, html)}))
    assert product["title"] == "Monitor 27 Pulgadas"
    assert product["price"] == 10499.5
    assert product["original_price"] == 12999.0


async def test_scraping_meta_itemprop_fallback():
    html = '<html><head><meta itemprop="price" content="1499.00"></head><body></body></html>'
    product = await fetch_ml_product(URL, FakeHttp({"*": (200, html)}))
    assert product["price"] == 1499.0
    assert product["title"] == "Producto MLM1234567890"


async def test_scraping_without_price_raises():
    http = FakeHttp({"*": (200, "<html><body>captcha</body></html>")})
    with pytest.raises(RuntimeError, match="No se pudo extraer el precio"):
        await fetch_ml_product(URL, http)


async def test_scraping_http_error():
    with pytest.raises(HttpError, match="HTTP 403"):
        await fetch_ml_product(URL, FakeHttp({"*": (403, "forbidden")}))


async def test_api_item_with_token():
    api_body = {
        "title": "Audífonos API",
        "price": 4999,
        "original_price": 6999,
        "currency_id": "MXN",
        "permalink": URL,
    }
    http = FakeHttp({API_ITEM: (200, api_body)})
    product = await fetch_ml_product(URL, http, token=" APP_USR-test ")
    assert product["title"] == "Audífonos API"
    assert product["price"] == 4999.0
    assert product["original_price"] == 6999.0
    assert http.calls[0][1]["Authorization"] == "Bearer APP_USR-test"


async def test_api_catalog_with_token():
    url = "https://www.mercadolibre.com.mx/iphone-15-pro-max/p/MLM27172670"
    body = {"name": "iPhone 15", "buy_box_winner": {"price": 20999, "currency_id": "MXN"}}
    http = FakeHttp({"https://api.mercadolibre.com/products/MLM27172670": (200, body)})
    product = await fetch_ml_product(url, http, token="APP_USR-test")
    assert product["id"] == "MLM27172670"
    assert product["price"] == 20999.0
    assert product["original_price"] is None


@pytest.mark.parametrize(
    "api_response",
    [(403, {"message": "forbidden"}), (200, {"title": "sin precio"}), (0, OSError("timeout"))],
)
async def test_api_failure_falls_back_to_scraping(product_html, api_response):
    http = FakeHttp({API_ITEM: api_response, "*": (200, product_html)})
    product = await fetch_ml_product(URL, http, token="expired")
    assert product["price"] == 5399.0
    assert [c[0] for c in http.calls] == [API_ITEM, URL]
