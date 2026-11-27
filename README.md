# ML Price Tracker — ¿Oferta Real o Marketing?

[![CI](https://github.com/chutamx/ml-price-tracker/actions/workflows/ci.yml/badge.svg)](https://github.com/chutamx/ml-price-tracker/actions/workflows/ci.yml)

Rastreador de precios de Mercado Libre que construye su propio historial y emite un veredicto
estadístico sobre cada "oferta" para no caer en las trampas de Black Friday, Buen Fin o Hot Sale.

El sistema tiene cuatro módulos:

1. **Extractor híbrido**: API oficial con OAuth (`MELI_ACCESS_TOKEN`) o scraping del HTML (JSON-LD + selectores Andes UI).
2. **Base de datos SQLite**: guarda una serie de tiempo de precios por producto.
3. **Motor de veredictos**: compara el precio actual contra la mediana histórica y los últimos 14 días.
4. **Dashboard web** (FastAPI + Chart.js): un scheduler toma snapshots periódicos y la página se sincroniza sola.

> **Limitación técnica:** Mercado Libre no expone un historial público de precios y desde 2025
> restringe con OAuth 2.0 la mayoría de sus endpoints públicos (responde 403 sin token). Por eso el
> sistema registra cada producto periódicamente y acepta tanto el token oficial como la extracción
> directa del HTML.

## Lógica del veredicto

| Veredicto | Condición estadística | Qué significa |
|---|---|---|
| **OFERTA REAL (MÍNIMO HISTÓRICO)** | Precio actual ≤ 1.02 × mínimo y descuento real ≥ 10 % bajo la mediana base. | El precio cayó genuinamente a su punto más bajo registrado. |
| **OFERTA REAL** | Descuento real ≥ 8 % respecto a la mediana, sin señal de inflación artificial. | Rebaja legítima frente al comportamiento habitual. |
| **MARKETING / OFERTA INFLADA** | El vendedor anuncia ≥ 15 % OFF tachado pero el descuento real es < 5 %, **o** el precio subió > 12 % sobre la mediana en los 14 días previos y luego "bajó". | Descuento maquillado típico de campañas. |
| **PRECIO NORMAL** | Variación dentro de ± 8 % respecto a la mediana. | Precio estándar; no hay urgencia. |
| **SOBREPRECIO** | Precio actual > 8 % por encima de la mediana. | Conviene esperar. |
| **EN OBSERVACIÓN** | Menos de 5 registros o menos de 7 días de historial. | Aún no hay base suficiente. |

La **mediana base** usa los últimos 90 días excluyendo la última semana (si hay ≥ 5 registros en esa
ventana), para que una inflación previa al evento no contamine la referencia. Se usa la mediana y no el
promedio porque es robusta ante picos artificiales.

## Estructura

```
ml-price-tracker/
├── app.py                  # FastAPI, scheduler (APScheduler) y endpoints
├── tracker.py              # SQLite, extractor API/HTML y motor de veredicto
├── static/dashboard.html   # Frontend con Chart.js
├── tests/                  # Pytest (sin red: todo el HTTP está simulado)
├── requirements.txt
├── requirements-dev.txt
└── .github/workflows/ci.yml
```

## Puesta en marcha

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn app:app --reload
```

Abre <http://127.0.0.1:8000> y usa los botones **Demo** para ver al instante cómo el motor distingue
una inflación previa de Black Friday de un mínimo histórico real, o pega una URL de Mercado Libre para
empezar a monitorearla.

### Variables de entorno

| Variable | Default | Descripción |
|---|---|---|
| `MELI_ACCESS_TOKEN` | — | Token OAuth de [Mercado Libre Developers](https://developers.mercadolibre.com.mx/). Si falla (p. ej. 403), se recurre al scraping. |
| `ML_TRACKER_DB` | `ml_prices.db` | Ruta del archivo SQLite. |
| `REFRESH_HOURS` | `6` | Intervalo del refresco automático. |
| `REFRESH_DELAY_SECONDS` | `2` | Pausa entre productos durante el refresco (reduce bloqueos anti-bot). |
| `ENABLE_SCHEDULER` | `1` | Pon `0` para desactivar el refresco automático. |

> Si corres uvicorn con varios workers, cada uno levantará su propio scheduler; usa un solo worker o
> `ENABLE_SCHEDULER=0` en los demás.

## API

| Método | Ruta | Descripción |
|---|---|---|
| `POST` | `/api/track` | `{"url": "..."}` toma un snapshot y devuelve el reporte. |
| `GET` | `/api/products` | Lista de productos monitoreados. |
| `GET` | `/api/products/{id}` | Historial + análisis. |
| `POST` | `/api/products/{id}/refresh` | Toma un snapshot inmediato. |
| `DELETE` | `/api/products/{id}` | Deja de monitorear y borra el historial. |
| `POST` | `/api/refresh-all` | Refresca todos los productos (lo mismo que hace el scheduler). |
| `POST` | `/api/demo/{fake_bf\|real_deal}` | Genera 60 días de datos sintéticos. |
| `GET` | `/healthz` | Health check. |

## Desarrollo y CI

```bash
pip install -r requirements-dev.txt
ruff check . && ruff format --check .
pytest --cov=tracker --cov=app
```

El workflow `.github/workflows/ci.yml` corre en cada push y pull request:

- **Lint**: `ruff check` y `ruff format --check`.
- **Tests**: pytest en Python 3.11, 3.12 y 3.13 con cobertura mínima del 85 %.
- **Smoke**: levanta uvicorn de verdad, verifica `/healthz`, el dashboard, los veredictos de ambas demos y que el scheduler arranque.

## Recomendaciones para producción

- Para decenas de productos sin bloqueos, registra una app en Mercado Libre Developers y define
  `MELI_ACCESS_TOKEN` (los tokens expiran a las 6 h; renuévalos con el refresh token).
- Las páginas de catálogo (`/p/...`) suelen requerir JavaScript: con token se consultan vía
  `/products/{id}`; sin token puedes sustituir `httpx.get()` por Playwright en modo headless.
