"""Persistencia (SQLite), extracción (API oficial / scraping HTML) y motor de veredicto.

Mercado Libre no expone historial público de precios y desde 2025 restringe casi todos
sus endpoints con OAuth 2.0, así que este módulo construye su propia serie de tiempo
registrando cada producto periódicamente.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from statistics import median
from typing import Any

import httpx
from bs4 import BeautifulSoup

logger = logging.getLogger("ml_tracker")

DB_PATH = os.getenv("ML_TRACKER_DB", "ml_prices.db")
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
    "MLA",
    "MLB",
    "MLM",
    "MLC",
    "MCO",
    "MLU",
    "MPE",
    "MLV",
    "MEC",
    "MBO",
    "MPY",
    "MCR",
    "MPA",
    "MGT",
    "MHN",
    "MNI",
    "MSV",
    "MRD",
    "MCU",
)
_SITE_RE = "|".join(SITE_IDS)
_CATALOG_ID_RE = re.compile(rf"/P/({_SITE_RE})(\d{{5,}})")
_ITEM_ID_RE = re.compile(rf"(?<![A-Z0-9])({_SITE_RE})-?(\d{{6,}})")


# ---------------------------------------------------------------------------
# Base de datos
# ---------------------------------------------------------------------------


@contextmanager
def _connect() -> Iterator[sqlite3.Connection]:
    """Conexión con commit/rollback automático y cierre garantizado."""
    with closing(sqlite3.connect(DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        with conn:
            yield conn


def init_db() -> None:
    with _connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS products (
                id TEXT PRIMARY KEY,
                url TEXT NOT NULL,
                title TEXT NOT NULL,
                currency TEXT DEFAULT 'MXN',
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS price_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id TEXT NOT NULL,
                price REAL NOT NULL,
                original_price REAL,
                recorded_at TEXT NOT NULL,
                FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_history_prod_date "
            "ON price_history(product_id, recorded_at)"
        )


# ---------------------------------------------------------------------------
# Extracción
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


def _fetch_via_api(url: str, ml_id: str, token: str) -> dict[str, Any] | None:
    """Consulta la API oficial. Devuelve None si no responde 200 para usar el fallback."""
    headers = {"Authorization": f"Bearer {token}"}
    catalog = is_catalog_url(url)
    endpoint = f"{MELI_API_BASE}/{'products' if catalog else 'items'}/{ml_id}"
    try:
        resp = httpx.get(endpoint, headers=headers, timeout=15.0)
    except httpx.HTTPError as exc:
        logger.warning("API de ML no disponible para %s: %s", ml_id, exc)
        return None
    if resp.status_code != 200:
        logger.warning("API de ML respondió %s para %s; usando scraping.", resp.status_code, ml_id)
        return None

    data = resp.json()
    if catalog:
        buy_box = data.get("buy_box_winner") or {}
        price = _to_float(buy_box.get("price"))
        if price is None:
            return None
        original = _to_float(buy_box.get("original_price"))
        currency = buy_box.get("currency_id", "MXN")
        title = data.get("name", ml_id)
        permalink = data.get("permalink") or url
    else:
        price = _to_float(data.get("price"))
        if price is None:
            return None
        original = _to_float(data.get("original_price"))
        currency = data.get("currency_id", "MXN")
        title = data.get("title", ml_id)
        permalink = data.get("permalink") or url

    return {
        "id": ml_id,
        "url": permalink,
        "title": title,
        "currency": currency,
        "price": price,
        "original_price": original if (original and original > price) else None,
    }


def _parse_product_html(html: str, ml_id: str) -> dict[str, Any]:
    soup = BeautifulSoup(html, "html.parser")

    title: str | None = None
    price: float | None = None
    original_price: float | None = None
    currency = "MXN"

    # 1. JSON-LD estructurado (el más estable ante cambios de CSS)
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            payload = json.loads(script.string or "")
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
                currency = offers.get("priceCurrency", currency)

    # 2. Precio tachado (precio de lista anunciado por el vendedor)
    original_price = _money_from_andes(soup.select_one("s.andes-money-amount--previous"))

    # 3. Fallback de título y precio actual vía DOM
    if not title:
        h1 = soup.select_one("h1.ui-pdp-title")
        title = h1.get_text(strip=True) if h1 else f"Producto {ml_id}"

    if price is None:
        price = _money_from_andes(soup.select_one(".ui-pdp-price__second-line .andes-money-amount"))

    if price is None:
        meta = soup.select_one('meta[itemprop="price"]')
        if meta and meta.get("content"):
            price = _to_float(meta["content"])

    if price is None:
        raise RuntimeError(
            "No se pudo extraer el precio (posible bloqueo anti-bot o cambio de layout). "
            "Configura MELI_ACCESS_TOKEN o usa Playwright."
        )

    return {
        "title": title,
        "currency": currency,
        "price": price,
        "original_price": original_price if (original_price and original_price > price) else None,
    }


def fetch_ml_product(url: str) -> dict[str, Any]:
    """Obtiene datos del producto vía API oficial (si hay token) o scraping HTML."""
    url = (url or "").strip()
    ml_id = extract_ml_id(url)

    token = os.getenv("MELI_ACCESS_TOKEN", "").strip()
    if token:
        api_data = _fetch_via_api(url, ml_id, token)
        if api_data:
            return api_data

    resp = httpx.get(url, headers=HEADERS, follow_redirects=True, timeout=20.0)
    resp.raise_for_status()
    parsed = _parse_product_html(resp.text, ml_id)
    return {"id": ml_id, "url": str(resp.url), **parsed}


# ---------------------------------------------------------------------------
# Persistencia de snapshots y consultas
# ---------------------------------------------------------------------------


def save_snapshot(product: dict[str, Any], recorded_at: str | None = None) -> None:
    now_iso = recorded_at or datetime.now(UTC).isoformat()
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO products (id, url, title, currency, created_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                title = excluded.title,
                url = excluded.url,
                currency = excluded.currency
            """,
            (product["id"], product["url"], product["title"], product["currency"], now_iso),
        )
        conn.execute(
            """
            INSERT INTO price_history (product_id, price, original_price, recorded_at)
            VALUES (?, ?, ?, ?)
            """,
            (product["id"], product["price"], product.get("original_price"), now_iso),
        )


def get_product_report(product_id: str) -> dict[str, Any] | None:
    with _connect() as conn:
        prod = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
        if not prod:
            return None
        rows = conn.execute(
            """
            SELECT price, original_price, recorded_at
            FROM price_history
            WHERE product_id = ?
            ORDER BY recorded_at ASC
            """,
            (product_id,),
        ).fetchall()

    history = [dict(r) for r in rows]
    return {
        "product": dict(prod),
        "history": history,
        "analysis": analyze_offer(history),
    }


def list_products() -> list[dict[str, Any]]:
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT p.id, p.title, p.url, p.currency, p.created_at,
                   (SELECT price FROM price_history h
                    WHERE h.product_id = p.id
                    ORDER BY h.recorded_at DESC LIMIT 1) AS latest_price,
                   (SELECT recorded_at FROM price_history h
                    WHERE h.product_id = p.id
                    ORDER BY h.recorded_at DESC LIMIT 1) AS last_checked,
                   (SELECT COUNT(*) FROM price_history h
                    WHERE h.product_id = p.id) AS points
            FROM products p
            ORDER BY p.created_at DESC
            """
        ).fetchall()
    return [dict(r) for r in rows]


def delete_product(product_id: str) -> bool:
    with _connect() as conn:
        conn.execute("DELETE FROM price_history WHERE product_id = ?", (product_id,))
        cur = conn.execute("DELETE FROM products WHERE id = ?", (product_id,))
        return cur.rowcount > 0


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


def seed_demo_data(scenario: str) -> str:
    """Genera 60 días de historial realista para probar el motor al instante."""
    if scenario not in DEMO_SCENARIOS:
        raise ValueError(f"Escenario inválido: {scenario}")

    now = datetime.now(UTC)
    points: list[tuple[str, float, float | None]] = []
    if scenario == "fake_bf":
        prod_id = f"{DEMO_PREFIX}01"
        title = "[DEMO] Audífonos inalámbricos premium (Trampa Black Friday)"
        base_url = "https://www.mercadolibre.com.mx/demo-black-friday"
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
        prod_id = f"{DEMO_PREFIX}02"
        title = '[DEMO] Monitor gamer 27" (Oferta Real)'
        base_url = "https://www.mercadolibre.com.mx/demo-oferta-real"
        for day in range(60, -1, -1):
            dt = (now - timedelta(days=day)).isoformat()
            if day > 2:
                price, orig = 6200.0 + (day % 4) * 60, None
            else:
                price, orig = 4699.0, 6299.0
            points.append((dt, price, orig))

    delete_product(prod_id)
    for dt, price, orig in points:
        save_snapshot(
            {
                "id": prod_id,
                "url": base_url,
                "title": title,
                "currency": "MXN",
                "price": price,
                "original_price": orig,
            },
            recorded_at=dt,
        )
    return prod_id
