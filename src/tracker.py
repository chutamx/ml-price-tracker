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
_JSON_LD_RE = re.compile(
    r"<script[^>]*type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>",
    re.IGNORECASE | re.DOTALL,
)
_PREVIOUS_PRICE_MARK = "andes-money-amount--previous"


# ---------------------------------------------------------------------------
# Utilidades de extracción
# ---------------------------------------------------------------------------


def extract_ml_id(url: str) -> str:
    """Extrae el ID de catálogo (/p/MLM12345) o de publicación (MLM-12345)."""
    upper = (url or "").upper()
    match = _CATALOG_ID_RE.search(upper) or _ITEM_ID_RE.search(upper)
    if not match:
        raise ValueError("No se encontró un ID válido de Mercado Libre en la URL.")
    return f"{match.group(1)}{match.group(2)}"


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
            "No se pudo extraer el precio (posible bloqueo anti-bot o cambio de layout). "
            "Configura MELI_ACCESS_TOKEN o usa Playwright."
        )

    return {
        "title": title,
        "currency": currency or "MXN",
        "price": price,
        "original_price": original_price if (original_price and original_price > price) else None,
    }


async def _fetch_via_api(
    http: HttpClient, url: str, ml_id: str, token: str
) -> dict[str, Any] | None:
    """Consulta la API oficial. Devuelve None si no responde 200 para usar el fallback."""
    catalog = is_catalog_url(url)
    endpoint = f"{MELI_API_BASE}/{'products' if catalog else 'items'}/{ml_id}"
    try:
        resp = await http.get(endpoint, headers={"Authorization": f"Bearer {token}"}, timeout=15.0)
    except Exception as exc:  # noqa: BLE001 - cualquier fallo de red activa el fallback
        logger.warning("API de ML no disponible para %s: %s", ml_id, exc)
        return None
    if resp.status != 200:
        logger.warning("API de ML respondió %s para %s; usando scraping.", resp.status, ml_id)
        return None

    data = resp.json()
    if catalog:
        buy_box = data.get("buy_box_winner") or {}
        price = _to_float(buy_box.get("price"))
        original = _to_float(buy_box.get("original_price"))
        currency = buy_box.get("currency_id", "MXN")
        title = data.get("name", ml_id)
    else:
        price = _to_float(data.get("price"))
        original = _to_float(data.get("original_price"))
        currency = data.get("currency_id", "MXN")
        title = data.get("title", ml_id)
    if price is None:
        return None

    return {
        "id": ml_id,
        "url": data.get("permalink") or url,
        "title": title,
        "currency": currency,
        "price": price,
        "original_price": original if (original and original > price) else None,
    }


async def fetch_ml_product(url: str, http: HttpClient, token: str | None = None) -> dict[str, Any]:
    """Obtiene datos del producto vía API oficial (si hay token) o scraping HTML."""
    url = (url or "").strip()
    ml_id = extract_ml_id(url)

    if token:
        api_data = await _fetch_via_api(http, url, ml_id, token.strip())
        if api_data:
            return api_data

    resp = await http.get(url, headers=HEADERS, timeout=20.0)
    resp.raise_for_status()
    parsed = _parse_product_html(resp.text, ml_id)
    return {"id": ml_id, "url": resp.url, **parsed}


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
