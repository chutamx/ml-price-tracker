from pathlib import Path

import pytest
from conftest import FakeHttp

from http_client import HttpError
from tracker import _parse_price_text, extract_ml_id, fetch_ml_product, is_short_link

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
        # Con la publicación concreta (wid) se prefiere esa sobre el catálogo.
        (
            "https://www.mercadolibre.com.ar/samsung-galaxy/p/MLA23456789#wid=MLA111111111",
            "MLA111111111",
        ),
        (
            "https://www.mercadolibre.com.mx/p/MLM39394582?pdp_filters=item_id%3AMLM4262513208",
            "MLM4262513208",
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


# -- Links cortos (botón "Compartir") e IDs escritos directamente ---------------------

SHORT = "https://meli.la/23sy31Z"
# Redirección real observada para el link que reportó el usuario.
LONG = (
    "https://www.mercadolibre.com.mx/p/MLM39394582?matt_tool=17030900"
    "&pdp_filters=item_id%3AMLM4262513208&ua=x#origin=share&sid=share&wid=MLM4262513208"
)
ITEM_API = "https://api.mercadolibre.com/items/MLM4262513208"
PRODUCT_API = "https://api.mercadolibre.com/products/MLM39394582"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://meli.la/23sy31Z", True),
        ("https://mercadolibre.com/sec/1AbCdE", True),
        ("https://www.mercadolibre.com.mx/p/MLM39394582", False),
        ("MLM4262513208", False),
    ],
)
def test_is_short_link(url, expected):
    assert is_short_link(url) is expected


async def test_short_link_resolves_and_uses_listing_via_api():
    http = FakeHttp(
        {
            SHORT: (301, "", LONG),
            ITEM_API: (
                200,
                {"title": "Audífonos", "price": 1299, "original_price": 1999, "currency_id": "MXN"},
            ),
        }
    )
    product = await fetch_ml_product(SHORT, http, token="APP_USR-x")
    assert product["id"] == "MLM4262513208"
    assert product["price"] == 1299.0 and product["original_price"] == 1999.0
    assert [c[0] for c in http.calls] == [SHORT, ITEM_API]  # no se sigue a la página anti-bot


async def test_listing_api_error_falls_back_to_catalog_keeping_listing_id():
    http = FakeHttp(
        {
            SHORT: (301, "", LONG),
            ITEM_API: (403, {"message": "At least one policy returned UNAUTHORIZED."}),
            PRODUCT_API: (200, {"name": "Audífonos (catálogo)", "buy_box_winner": {"price": 1249}}),
        }
    )
    product = await fetch_ml_product(SHORT, http, token="APP_USR-x")
    assert product["id"] == "MLM4262513208"  # el historial se guarda siempre con el mismo ID
    assert product["title"] == "Audífonos (catálogo)"


async def test_api_errors_are_reported_when_scraping_is_blocked():
    http = FakeHttp(
        {
            SHORT: (301, "", LONG),
            ITEM_API: (403, {"message": "At least one policy returned UNAUTHORIZED."}),
            PRODUCT_API: (404, {"message": "Product not found"}),
            "*": (200, "<html>account verification</html>"),
        }
    )
    with pytest.raises(RuntimeError) as exc:
        await fetch_ml_product(SHORT, http, token="APP_USR-x")
    message = str(exc.value)
    assert "items/MLM4262513208 → HTTP 403 (At least one policy returned UNAUTHORIZED.)" in message
    assert "products/MLM39394582 → HTTP 404" in message


async def test_short_link_that_does_not_resolve():
    http = FakeHttp({SHORT: (200, "<html>sin redirección</html>")})
    with pytest.raises(ValueError, match="link corto"):
        await fetch_ml_product(SHORT, http, token="APP_USR-x")


async def test_short_link_with_relative_redirect_chain():
    http = FakeHttp(
        {
            SHORT: (302, "", "/r/abc"),
            "https://meli.la/r/abc": (301, "", LONG),
            ITEM_API: (200, {"title": "X", "price": 10}),
        }
    )
    assert (await fetch_ml_product(SHORT, http, token="t"))["id"] == "MLM4262513208"


@pytest.mark.parametrize("raw", ["MLM4262513208", " mlm-4262513208 ", "MLM4262513208\n"])
async def test_bare_listing_id(raw):
    http = FakeHttp(
        {
            ITEM_API: (
                200,
                {
                    "title": "Por ID",
                    "price": 500,
                    "permalink": "https://articulo.mercadolibre.com.mx/MLM-4262513208-x",
                },
            )
        }
    )
    product = await fetch_ml_product(raw, http, token="t")
    assert product["id"] == "MLM4262513208"
    assert product["url"].startswith("https://articulo.mercadolibre.com.mx/MLM-4262513208")


async def test_bare_catalog_id_tries_items_then_products():
    http = FakeHttp(
        {
            "https://api.mercadolibre.com/items/MLM39394582": (404, {"message": "not found"}),
            PRODUCT_API: (200, {"name": "Catálogo", "buy_box_winner": {"price": 1249}}),
        }
    )
    product = await fetch_ml_product("MLM39394582", http, token="t")
    assert product["id"] == "MLM39394582" and product["title"] == "Catálogo"


async def test_bare_id_without_token_scrapes_built_url(product_html):
    http = FakeHttp({"*": (200, product_html)})
    product = await fetch_ml_product("MLA123456789", http)
    assert http.calls[0][0] == "https://articulo.mercadolibre.com.ar/MLA-123456789"
    assert product["id"] == "MLA123456789"


# -- Catálogo sin buy box: /products/{id}/items y rango de precios --------------------

PRODUCT_ITEMS_API = "https://api.mercadolibre.com/products/MLM39394582/items"
ITEM_FORBIDDEN = (403, {"message": "Access to the requested resource is forbidden"})
NO_BUY_BOX = (200, {"name": "Audífonos (catálogo)", "buy_box_winner": None})


async def test_catalog_items_prefers_shared_listing():
    http = FakeHttp(
        {
            SHORT: (301, "", LONG),
            ITEM_API: ITEM_FORBIDDEN,  # ML ya no deja leer publicaciones de terceros
            PRODUCT_API: NO_BUY_BOX,
            PRODUCT_ITEMS_API: (
                200,
                {
                    "results": [
                        {"item_id": "MLM1", "price": 999, "currency_id": "MXN"},
                        {
                            "item_id": "MLM4262513208",
                            "price": 1299,
                            "original_price": 1999,
                            "currency_id": "MXN",
                        },
                    ]
                },
            ),
        }
    )
    product = await fetch_ml_product(SHORT, http, token="t")
    assert product["id"] == "MLM4262513208"
    assert (product["price"], product["original_price"]) == (1299.0, 1999.0)
    assert product["title"] == "Audífonos (catálogo)"


async def test_catalog_items_cheapest_when_listing_absent():
    http = FakeHttp(
        {
            "https://api.mercadolibre.com/items/MLM39394582": (404, {"message": "not found"}),
            PRODUCT_API: NO_BUY_BOX,
            PRODUCT_ITEMS_API: (
                200,
                {
                    "results": [
                        {"item_id": "A", "price": 1500},
                        {"item_id": "B", "price": 1100},
                        {"item_id": "C"},
                    ]
                },
            ),
        }
    )
    assert (await fetch_ml_product("MLM39394582", http, token="t"))["price"] == 1100.0


async def test_catalog_price_range_fallback():
    product_body = {
        "name": "Catálogo",
        "buy_box_winner": None,
        "buy_box_winner_price_range": {
            "min": {"price": 1049, "currency_id": "MXN"},
            "max": {"price": 1399},
        },
    }
    http = FakeHttp(
        {
            "https://api.mercadolibre.com/items/MLM39394582": (404, {}),
            PRODUCT_API: (200, product_body),
            PRODUCT_ITEMS_API: (403, {"message": "forbidden"}),
        }
    )
    product = await fetch_ml_product("MLM39394582", http, token="t")
    assert product["price"] == 1049.0 and product["original_price"] is None


async def test_catalog_without_any_price_reports_items_error():
    http = FakeHttp(
        {
            SHORT: (301, "", LONG),
            ITEM_API: ITEM_FORBIDDEN,
            PRODUCT_API: NO_BUY_BOX,
            PRODUCT_ITEMS_API: (403, {"message": "At least one policy returned UNAUTHORIZED."}),
            "*": (200, "<html>account verification</html>"),
        }
    )
    with pytest.raises(RuntimeError) as exc:
        await fetch_ml_product(SHORT, http, token="t")
    assert "products/MLM39394582/items → HTTP 403" in str(exc.value)


async def test_catalog_search_fallback():
    http = FakeHttp(
        {
            SHORT: (301, "", LONG),
            ITEM_API: ITEM_FORBIDDEN,
            PRODUCT_API: NO_BUY_BOX,
            PRODUCT_ITEMS_API: (403, {"message": "At least one policy returned UNAUTHORIZED."}),
            "https://api.mercadolibre.com/sites/MLM/search?product_id=MLM39394582": (
                200,
                {
                    "results": [
                        {"id": "MLM9", "price": 1100},
                        {"id": "MLM4262513208", "price": 1299, "original_price": 1999},
                    ]
                },
            ),
        }
    )
    product = await fetch_ml_product(SHORT, http, token="t")
    assert (product["price"], product["original_price"]) == (1299.0, 1999.0)
