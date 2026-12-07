"""Extracción (API oficial / scraping HTML), motor de veredicto y orquestación.

Mercado Libre no expone historial público de precios y desde 2025 restringe casi todos
sus endpoints con OAuth 2.0, así que el sistema construye su propia serie de tiempo
registrando cada producto periódicamente.

Este módulo no conoce la base de datos ni el cliente HTTP concretos: recibe un ``Storage``
(SQLite o D1) y un ``HttpClient`` (httpx o fetch de Workers), lo que permite ejecutar el
mismo código con uvicorn o dentro de un Cloudflare Worker.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import UTC, datetime, timedelta
from statistics import median
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urljoin, urlparse

from bs4 import BeautifulSoup

if TYPE_CHECKING:
    from http_client import HttpClient
    from storage import Storage

logger = logging.getLogger("ml_tracker")

MELI_API_BASE = "https://api.mercadolibre.com"
DEMO_PREFIX = "MLMDEMO"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/130.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "es-MX,es;q=0.9,en;q=0.8",
}

# Prefijos de sitio de Mercado Libre. Restringirlos evita falsos positivos como
# "pro-MAX-256-gb" en el slug de una URL de catálogo.
SITE_IDS = (
    "MLA", "MLB", "MLM", "MLC", "MCO", "MLU", "MPE", "MLV", "MEC", "MBO",
    "MPY", "MCR", "MPA", "MGT", "MHN", "MNI", "MSV", "MRD", "MCU",
)  # fmt: skip
_SITE_RE = "|".join(SITE_IDS)
_CATALOG_ID_RE = re.compile(rf"/P/({_SITE_RE})(\d{{5,}})")
_ITEM_ID_RE = re.compile(rf"(?<![A-Z0-9])({_SITE_RE})-?(\d{{6,}})")
# ID escrito directamente en el formulario: "MLM4262513208" o "MLM-4262513208".
_BARE_ID_RE = re.compile(rf"^\s*({_SITE_RE})-?(\d{{6,}})\s*$", re.IGNORECASE)
SITE_DOMAINS = {
    "MLM": "mercadolibre.com.mx", "MLA": "mercadolibre.com.ar", "MLB": "mercadolivre.com.br",
    "MLC": "mercadolibre.cl", "MCO": "mercadolibre.com.co", "MLU": "mercadolibre.com.uy",
    "MPE": "mercadolibre.com.pe", "MEC": "mercadolibre.com.ec", "MLV": "mercadolibre.com.ve",
}  # fmt: skip
# Publicación concreta dentro de un link de catálogo: "#...&wid=MLM123" o "pdp_filters=item_id:MLM123".
_LISTING_PARAM_RE = re.compile(rf"(?:\bWID=|ITEM_ID[:=])({_SITE_RE})-?(\d{{6,}})")
_JSON_LD_RE = re.compile(
    r"<script[^>]*type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>",
    re.IGNORECASE | re.DOTALL,
)
_PREVIOUS_PRICE_MARK = "andes-money-amount--previous"


# ---------------------------------------------------------------------------
# Utilidades de extracción
# ---------------------------------------------------------------------------


def _id_candidates(url: str) -> list[tuple[str, str]]:
    """IDs encontrados en la URL, en orden de preferencia, con su tipo ('item' o 'product').

    1. La publicación concreta (``wid=`` o ``item_id:``) que comparte la app de ML.
    2. El producto de catálogo (``/p/MLM123``).
    3. Cualquier otro ID de publicación (``MLM-123``).
    """
    upper = unquote(url or "").upper()
    found: list[tuple[str, str]] = []
    for regex, kind in (
        (_LISTING_PARAM_RE, "item"),
        (_CATALOG_ID_RE, "product"),
        (_ITEM_ID_RE, "item"),
    ):
        match = regex.search(upper)
        if match:
            ml_id = f"{match.group(1)}{match.group(2)}"
            if ml_id not in (i for i, _ in found):
                found.append((ml_id, kind))
    return found


def extract_ml_id(url: str) -> str:
    """ID principal de la URL: publicación concreta si la hay; si no, catálogo o publicación."""
    candidates = _id_candidates(url)
    if not candidates:
        raise ValueError("No se encontró un ID válido de Mercado Libre en la URL.")
    return candidates[0][0]


def is_short_link(url: str) -> bool:
    """Links cortos del botón "Compartir" (meli.la/xxxx, mercadolibre.com/sec/xxxx)."""
    parts = urlparse((url or "").strip())
    host = (parts.hostname or "").lower()
    return host == "meli.la" or (
        host.endswith("mercadolibre.com") and parts.path.lower().startswith("/sec/")
    )


async def resolve_short_link(url: str, http: HttpClient, max_hops: int = 3) -> str:
    """Sigue las redirecciones de un link corto hasta una URL con ID de producto.

    Se resuelve salto a salto (sin seguir la última redirección) porque Mercado Libre
    termina mandando las peticiones automáticas a una página de verificación anti-bot.
    """
    current = url.strip()
    for _ in range(max_hops):
        if _id_candidates(current):
            return current
        resp = await http.get(current, headers=HEADERS, timeout=15.0, follow_redirects=False)
        if not resp.location:
            break
        current = urljoin(current, resp.location)
    if not _id_candidates(current):
        raise ValueError("No se pudo resolver el link corto de Mercado Libre a un producto.")
    return current


def is_catalog_url(url: str) -> bool:
    return bool(_CATALOG_ID_RE.search((url or "").upper()))


def _parse_price_text(text: str) -> float | None:
    cleaned = re.sub(r"[^\d.,]", "", text or "")
    if not cleaned:
        return None
    # Maneja separadores locales: 12,499.50 (MX) o 12.499,50 (AR/CL)
    if "," in cleaned and "." in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif "," in cleaned:
        parts = cleaned.split(",")
        cleaned = cleaned.replace(",", ".") if len(parts[-1]) == 2 else cleaned.replace(",", "")
    elif "." in cleaned:
        parts = cleaned.split(".")
        if len(parts[-1]) == 3:
            cleaned = cleaned.replace(".", "")
    try:
        return float(cleaned)
    except ValueError:
        return None


def _to_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return _parse_price_text(str(value))


def _money_from_andes(el: Any) -> float | None:
    """Lee un componente `andes-money-amount` (fracción + centavos)."""
    if el is None:
        return None
    fraction = el.select_one(".andes-money-amount__fraction")
    cents = el.select_one(".andes-money-amount__cents")
    raw = fraction.get_text(strip=True) if fraction else el.get_text(strip=True)
    # La fracción usa separador de miles ("12,499" o "12.499"): se normaliza antes
    # de añadir los centavos para no confundirlo con un decimal.
    value = _parse_price_text(raw)
    if value is None:
        return None
    if cents and cents.get_text(strip=True).isdigit():
        value = float(int(value)) + int(cents.get_text(strip=True)) / 100
    return value


def _json_ld_product(blocks: list[str]) -> tuple[str | None, float | None, str | None]:
    """Devuelve (título, precio, moneda) del primer objeto schema.org/Product."""
    title: str | None = None
    price: float | None = None
    currency: str | None = None
    for raw in blocks:
        try:
            payload = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            continue
        items = payload if isinstance(payload, list) else [payload]
        if isinstance(payload, dict) and isinstance(payload.get("@graph"), list):
            items = payload["@graph"]
        for obj in items:
            if not isinstance(obj, dict) or obj.get("@type") != "Product":
                continue
            title = title or obj.get("name")
            offers = obj.get("offers")
            if isinstance(offers, list) and offers:
                offers = offers[0]
            if isinstance(offers, dict):
                offer_price = offers.get("price", offers.get("lowPrice"))
                if price is None and offer_price is not None:
                    price = _to_float(offer_price)
                currency = currency or offers.get("priceCurrency")
    return title, price, currency


def _previous_price_fast(html: str) -> float | None:
    """Localiza el precio tachado sin parsear toda la página (ahorra CPU en Workers)."""
    idx = html.find(_PREVIOUS_PRICE_MARK)
    if idx == -1:
        return None
    start = html.rfind("<s", 0, idx)
    end = html.find("</s>", idx)
    if start == -1 or end == -1 or end - start > 5000:
        return None
    snippet = BeautifulSoup(html[start : end + 4], "html.parser")
    return _money_from_andes(snippet.select_one(f"s.{_PREVIOUS_PRICE_MARK}"))


def _parse_product_html(html: str, ml_id: str) -> dict[str, Any]:
    # Ruta rápida: JSON-LD por regex + fragmento del precio tachado. Solo si falta algo
    # se construye el árbol DOM completo (costoso en CPU dentro de Pyodide).
    title, price, currency = _json_ld_product(_JSON_LD_RE.findall(html))
    original_price = _previous_price_fast(html)

    if title is None or price is None:
        soup = BeautifulSoup(html, "html.parser")
        if title is None:
            h1 = soup.select_one("h1.ui-pdp-title")
            title = h1.get_text(strip=True) if h1 else f"Producto {ml_id}"
        if price is None:
            price = _money_from_andes(
                soup.select_one(".ui-pdp-price__second-line .andes-money-amount")
            )
        if price is None:
            meta = soup.select_one('meta[itemprop="price"]')
            if meta and meta.get("content"):
                price = _to_float(meta["content"])
        if original_price is None:
            original_price = _money_from_andes(soup.select_one(f"s.{_PREVIOUS_PRICE_MARK}"))

    if price is None:
        raise RuntimeError(
            "No se pudo extraer el precio de la página (Mercado Libre bloquea la lectura "
            "automática o cambió el diseño). Conecta tu cuenta de Mercado Libre en el dashboard "
            "para usar la API oficial."
        )

    return {
        "title": title,
        "currency": currency or "MXN",
        "price": price,
        "original_price": original_price if (original_price and original_price > price) else None,
    }


async def _api_get(http: HttpClient, path: str, token: str) -> tuple[Any | None, str | None]:
    """GET a la API oficial. Devuelve (json, None) o (None, descripción del error)."""
    try:
        resp = await http.get(
            f"{MELI_API_BASE}/{path}", headers={"Authorization": f"Bearer {token}"}, timeout=15.0
        )
    except Exception as exc:  # noqa: BLE001 - cualquier fallo de red activa el fallback
        logger.warning("API de ML no disponible (%s): %s", path, exc)
        return None, f"{path}: {exc}"
    if resp.status != 200:
        try:
            detail = resp.json().get("message") or ""
        except (ValueError, AttributeError):
            detail = ""
        logger.warning("API de ML respondió %s para %s: %s", resp.status, path, detail)
        return None, f"{path} → HTTP {resp.status}" + (f" ({detail})" if detail else "")
    try:
        return resp.json(), None
    except ValueError:
        return None, f"{path}: respuesta no es JSON"


def _price_fields(obj: dict[str, Any]) -> tuple[float | None, float | None, str]:
    price = _to_float(obj.get("price"))
    original = _to_float(obj.get("original_price"))
    return price, original, obj.get("currency_id") or "MXN"


async def _catalog_offer(
    http: HttpClient, product_id: str, token: str, product: dict[str, Any], listing_id: str | None
) -> tuple[tuple[float, float | None, str] | None, str | None]:
    """Precio de un producto de catálogo.

    Orden: ganador de la buy box → publicaciones del catálogo (/products/{id}/items), la
    compartida si aparece o la más barata → rango de precios de la buy box (mínimo).
    """
    price, original, currency = _price_fields(product.get("buy_box_winner") or {})
    if price is not None:
        return (price, original, currency), None

    listing, error = await _api_get(http, f"products/{product_id}/items", token)
    offers = [
        o for o in (listing or {}).get("results") or [] if _to_float(o.get("price")) is not None
    ]
    if offers:
        chosen = next((o for o in offers if o.get("item_id") == listing_id), None)
        chosen = chosen or min(offers, key=lambda o: _to_float(o.get("price")) or 0.0)
        price, original, currency = _price_fields(chosen)
        return (price, original, currency), None  # type: ignore[return-value]

    price_range = (product.get("buy_box_winner_price_range") or {}).get("min") or {}
    price, _, currency = _price_fields(price_range)
    if price is not None:
        return (price, None, currency), None

    # Último recurso: búsqueda del sitio filtrada por producto de catálogo.
    search, search_error = await _api_get(
        http, f"sites/{product_id[:3]}/search?product_id={product_id}", token
    )
    results = [
        r for r in (search or {}).get("results") or [] if _to_float(r.get("price")) is not None
    ]
    if results:
        chosen = next((r for r in results if r.get("id") == listing_id), None)
        chosen = chosen or min(results, key=lambda r: _to_float(r.get("price")) or 0.0)
        price, original, currency = _price_fields(chosen)
        return (price, original, currency), None  # type: ignore[return-value]
    errors = [e for e in (error, search_error) if e]
    return None, "; ".join(errors) or f"products/{product_id}: sin publicaciones con precio"


async def _fetch_via_api(
    http: HttpClient,
    url: str,
    ml_id: str,
    kind: str,
    token: str,
    listing_id: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Consulta la API oficial. Devuelve (datos, None) o (None, descripción del error)."""
    path = f"{'products' if kind == 'product' else 'items'}/{ml_id}"
    data, error = await _api_get(http, path, token)
    if data is None:
        return None, error

    if kind == "product":
        offer, error = await _catalog_offer(http, ml_id, token, data, listing_id)
        if offer is None:
            return None, f"{path}: sin precio ({error})"
        price, original, currency = offer
        title = data.get("name", ml_id)
    else:
        price, original, currency = _price_fields(data)
        title = data.get("title", ml_id)
        if price is None:
            return None, f"{path}: la respuesta no trae precio"

    return {
        "id": ml_id,
        "url": data.get("permalink") or url,
        "title": title,
        "currency": currency,
        "price": price,
        "original_price": original if (original and original > price) else None,
    }, None


async def fetch_ml_product(url: str, http: HttpClient, token: str | None = None) -> dict[str, Any]:
    """Obtiene datos del producto vía API oficial (si hay token) o scraping HTML."""
    url = (url or "").strip()
    bare = _BARE_ID_RE.match(url)
    if bare:
        # Un ID suelto puede ser de publicación o de catálogo: se prueban ambos endpoints.
        site, number = bare.group(1).upper(), bare.group(2)
        ml_id = f"{site}{number}"
        domain = SITE_DOMAINS.get(site, "mercadolibre.com")
        url = f"https://articulo.{domain}/{site}-{number}"
        candidates = [(ml_id, "item"), (ml_id, "product")]
    else:
        if is_short_link(url):
            url = await resolve_short_link(url, http)
        candidates = _id_candidates(url)
    if not candidates:
        raise ValueError("No se encontró un ID válido de Mercado Libre en la URL.")
    primary_id = candidates[0][0]  # ID estable con el que se guarda el historial

    api_errors: list[str] = []
    if token:
        listing_id = next((i for i, k in candidates if k == "item"), None)
        for ml_id, kind in candidates:
            data, error = await _fetch_via_api(http, url, ml_id, kind, token.strip(), listing_id)
            if data:
                return {**data, "id": primary_id}
            api_errors.append(error or ml_id)

    try:
        resp = await http.get(url, headers=HEADERS, timeout=20.0)
        resp.raise_for_status()
        parsed = _parse_product_html(resp.text, primary_id)
    except Exception as exc:
        if api_errors:
            raise RuntimeError(
                "La API de Mercado Libre no devolvió el precio ("
                + "; ".join(api_errors)
                + ") y la página bloquea la lectura automática."
            ) from exc
        raise
    return {"id": primary_id, "url": resp.url, **parsed}


# ---------------------------------------------------------------------------
# Reportes y refresco periódico
# ---------------------------------------------------------------------------


async def get_product_report(storage: Storage, product_id: str) -> dict[str, Any] | None:
    product = await storage.get_product(product_id)
    if not product:
        return None
    history = await storage.get_history(product_id)
    return {"product": product, "history": history, "analysis": analyze_offer(history)}


async def refresh_all_products(
    storage: Storage,
    http: HttpClient,
    token: str | None = None,
    delay_seconds: float = 2.0,
    max_products: int | None = None,
) -> dict[str, int]:
    """Toma un snapshot de cada producto real (no demos), empezando por el menos reciente.

    ``max_products`` limita cuántos se procesan por ejecución (los Workers tienen un tope
    de subrequests por invocación); el resto se toma en la siguiente corrida.
    """
    items = [p for p in await storage.list_products() if not p["id"].startswith(DEMO_PREFIX)]
    items.sort(key=lambda p: p.get("last_checked") or "")
    if max_products is not None and max_products > 0:
        items = items[:max_products]

    ok = failed = 0
    for i, item in enumerate(items):
        if i and delay_seconds > 0:
            await asyncio.sleep(delay_seconds)  # pausa cortés para reducir bloqueos anti-bot
        try:
            await storage.save_snapshot(await fetch_ml_product(item["url"], http, token))
            ok += 1
        except Exception as exc:  # noqa: BLE001 - un producto fallido no debe frenar al resto
            failed += 1
            logger.warning("Fallo actualizando %s: %s", item["id"], exc)
    logger.info("Refresco completado: %s ok, %s con error.", ok, failed)
    return {"updated": ok, "failed": failed}


# ---------------------------------------------------------------------------
# Motor de veredicto
# ---------------------------------------------------------------------------


def _parse_dt(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def analyze_offer(history: list[dict[str, Any]]) -> dict[str, Any]:
    """Evalúa si la oferta actual es genuina o marketing inflado.

    Usa la mediana (robusta ante picos artificiales) en lugar del promedio y vigila el
    comportamiento de los últimos 14 días para detectar inflaciones previas a un evento.
    """
    if not history:
        return {"verdict": "SIN DATOS", "severity": "neutral", "reasons": []}

    parsed = sorted(
        (
            (_parse_dt(h["recorded_at"]), float(h["price"]), _to_float(h.get("original_price")))
            for h in history
        ),
        key=lambda x: x[0],
    )
    current_dt, current_price, current_orig = parsed[-1]
    all_prices = [p for _, p, _ in parsed]

    min_price = min(all_prices)
    max_price = max(all_prices)
    span_days = (current_dt - parsed[0][0]).days

    claimed_discount = 0.0
    if current_orig and current_orig > current_price:
        claimed_discount = round((current_orig - current_price) / current_orig * 100, 1)

    # Ventana base: últimos 90 días excluyendo la última semana, para que una inflación
    # previa a Black Friday / Buen Fin / Hot Sale no contamine la mediana.
    cutoff_recent = current_dt - timedelta(days=7)
    cutoff_90d = current_dt - timedelta(days=90)
    cutoff_14d = current_dt - timedelta(days=14)

    base_prices = [p for dt, p, _ in parsed if cutoff_90d <= dt <= cutoff_recent]
    if len(base_prices) < 5:
        base_prices = all_prices

    median_base = round(median(base_prices), 2)
    real_discount = (
        round((median_base - current_price) / median_base * 100, 1) if median_base > 0 else 0.0
    )

    # Pico de los 14 días previos (sin contar el punto actual): la inflación solo es
    # "trampa" si el precio subió y luego "bajó" hacia su nivel normal.
    previous_14d = [p for dt, p, _ in parsed[:-1] if dt >= cutoff_14d]
    recent_peak = max(previous_14d) if previous_14d else current_price
    pre_event_inflation = (
        span_days >= 14
        and recent_peak > median_base * 1.12
        and current_price < recent_peak * 0.95
        and current_price >= median_base * 0.96
    )

    reasons: list[str] = []

    if len(parsed) < 5 or span_days < 7:
        verdict = "EN OBSERVACIÓN"
        severity = "info"
        reasons.append(
            f"Solo hay {len(parsed)} registro(s) en {span_days} día(s). "
            "Se necesitan al menos 5 registros y 7 días de monitoreo para detectar "
            "inflación previa."
        )
        if claimed_discount > 0:
            reasons.append(f"El vendedor anuncia un {claimed_discount}% OFF (aún sin validar).")
    elif pre_event_inflation or (claimed_discount >= 15 and real_discount < 5):
        verdict = "MARKETING / OFERTA INFLADA"
        severity = "danger"
        if pre_event_inflation:
            reasons.append(
                f"Se detectó un aumento previo de hasta ${recent_peak:,.2f} "
                f"(+{round((recent_peak / median_base - 1) * 100, 1)}% sobre la mediana) "
                "en los últimos 14 días antes de aplicar el supuesto descuento."
            )
        if claimed_discount >= 15:
            reasons.append(
                f"El anuncio promete {claimed_discount}% OFF, pero respecto a la mediana "
                f"histórica (${median_base:,.2f}) el ahorro real es de solo {real_discount}%."
            )
    elif current_price <= min_price * 1.02 and real_discount >= 10:
        verdict = "OFERTA REAL (MÍNIMO HISTÓRICO)"
        severity = "success"
        reasons.append(
            f"Ahorro real del {real_discount}% respecto a la mediana histórica (${median_base:,.2f})."
        )
        reasons.append(f"El precio está en su mínimo registrado (${min_price:,.2f}).")
    elif real_discount >= 8:
        verdict = "OFERTA REAL"
        severity = "success"
        reasons.append(
            f"Está {real_discount}% por debajo de su mediana habitual (${median_base:,.2f}) "
            "sin señales de precio inflado previo."
        )
    elif real_discount < -8:
        verdict = "SOBREPRECIO"
        severity = "warning"
        reasons.append(
            f"Está {abs(real_discount)}% más caro que su mediana habitual (${median_base:,.2f}). "
            "Conviene esperar."
        )
    else:
        verdict = "PRECIO NORMAL"
        severity = "neutral"
        reasons.append(
            f"El precio actual (${current_price:,.2f}) coincide con el rango normal "
            f"del producto (mediana: ${median_base:,.2f})."
        )

    return {
        "verdict": verdict,
        "severity": severity,
        "current_price": current_price,
        "original_price": current_orig,
        "median_price": median_base,
        "min_price": min_price,
        "max_price": max_price,
        "claimed_discount_pct": claimed_discount,
        "real_discount_pct": real_discount,
        "days_tracked": span_days,
        "data_points": len(parsed),
        "reasons": reasons,
    }


# ---------------------------------------------------------------------------
# Datos de demostración
# ---------------------------------------------------------------------------

DEMO_SCENARIOS = ("fake_bf", "real_deal")


def demo_points(
    scenario: str, now: datetime | None = None
) -> tuple[dict[str, Any], list[tuple[str, float, float | None]]]:
    """Genera 60 días de historial realista para probar el motor al instante."""
    if scenario not in DEMO_SCENARIOS:
        raise ValueError(f"Escenario inválido: {scenario}")

    now = now or datetime.now(UTC)
    points: list[tuple[str, float, float | None]] = []
    if scenario == "fake_bf":
        product = {
            "id": f"{DEMO_PREFIX}01",
            "title": "[DEMO] Audífonos inalámbricos premium (Trampa Black Friday)",
            "url": "https://www.mercadolibre.com.mx/demo-black-friday",
        }
        for day in range(60, -1, -1):
            dt = (now - timedelta(days=day)).isoformat()
            if day > 12:
                price, orig = 5499.0 + (day % 3) * 50, None
            elif day > 2:
                # Inflación artificial 10 días antes del evento
                price, orig = 7499.0, None
            else:
                # "Oferta" de Black Friday: baja al precio normal con 28% OFF falso
                price, orig = 5399.0, 7499.0
            points.append((dt, price, orig))
    else:
        product = {
            "id": f"{DEMO_PREFIX}02",
            "title": '[DEMO] Monitor gamer 27" (Oferta Real)',
            "url": "https://www.mercadolibre.com.mx/demo-oferta-real",
        }
        for day in range(60, -1, -1):
            dt = (now - timedelta(days=day)).isoformat()
            if day > 2:
                price, orig = 6200.0 + (day % 4) * 60, None
            else:
                price, orig = 4699.0, 6299.0
            points.append((dt, price, orig))

    product["currency"] = "MXN"
    return product, points


async def seed_demo_data(storage: Storage, scenario: str) -> str:
    product, points = demo_points(scenario)
    await storage.delete_product(product["id"])
    await storage.save_snapshots(product, points)
    return product["id"]
