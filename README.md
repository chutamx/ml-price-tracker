# ML Price Tracker — ¿Oferta Real o Marketing?

<img src="static/logo.png" alt="Logo" width="96" align="right" />

[![CI / Deploy](https://github.com/chutamx/ml-price-tracker/actions/workflows/ci.yml/badge.svg)](https://github.com/chutamx/ml-price-tracker/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-blue)
![Cloudflare Workers](https://img.shields.io/badge/Cloudflare-Workers%20%2B%20D1-orange)
![Estado](https://img.shields.io/badge/estado-en%20pausa-lightgrey)
[![Licencia: MIT](https://img.shields.io/badge/licencia-MIT-green)](LICENSE)

Rastreador de precios de Mercado Libre que construye su propio historial y emite un veredicto
estadístico sobre cada "oferta" para no caer en las trampas de Black Friday, Buen Fin o Hot Sale.

> [!IMPORTANT]
> **Proyecto en pausa (diciembre 2026).** Todo el sistema funciona (motor de veredictos, base de datos,
> dashboard, OAuth con Mercado Libre, login y despliegue en Cloudflare), pero **Mercado Libre no
> entrega precios de publicaciones de terceros a apps no certificadas**: su API responde 403 aunque
> haya un token OAuth válido con permisos de lectura, y la página web bloquea la lectura automática
> desde servidores en la nube. Pruebas, respuestas exactas de la API, investigación y opciones para
> retomarlo: **[docs/FINDINGS.md](docs/FINDINGS.md)**.

<details>
<summary><strong>English summary</strong></summary>

A Mercado Libre (Latin America's largest marketplace) price tracker that builds its own price
history and flags fake "% OFF" discounts using a median-based verdict engine. Python/FastAPI app that
runs both locally (SQLite + APScheduler) and on **Cloudflare Workers** (Pyodide + D1 + Cron
Triggers), with OAuth 2.0 against the Mercado Libre API (single-use server-side `state`, rotating
refresh tokens), Cloudflare Access login with pure-Python RS256 JWT validation, and a CI pipeline
that smoke-tests the real Worker runtime before deploying to a custom domain.

**Status: paused.** Mercado Libre's API returns 403 for other sellers' listings to non-certified
apps (even with a valid user token), and its website blocks automated reads from cloud IPs. See
[docs/FINDINGS.md](docs/FINDINGS.md) for the evidence and the options to resume.
</details>

## Funcionalidades

- **Motor de veredictos** que compara el precio actual contra la **mediana** histórica (robusta ante
  picos) y detecta inflaciones artificiales en los 14 días previos a una campaña.
- **Dashboard** con gráfica (Chart.js), métricas, motivos del veredicto y lista de productos; se
  sincroniza solo cada minuto. Incluye dos **demos** con 60 días de datos sintéticos.
- **Extractor híbrido:** API oficial (cascada `/items` → `/products` → `/products/{id}/items` →
  búsqueda) con scraping del HTML como respaldo. Acepta URLs, **links cortos `meli.la`** e **IDs**
  (`MLM4262513208`).
- **Conexión OAuth con Mercado Libre** desde el dashboard, con renovación automática del token.
- **Login con Cloudflare Access** y verificación del JWT dentro del Worker.
- **Doble runtime:** el mismo código corre con `uvicorn` + SQLite o en Cloudflare Workers + D1.
- **Modo demostración** (`READ_ONLY`): la instancia pública solo permite ver y generar demos; todas
  las operaciones de escritura responden 403 ([detalles](docs/DEPLOY.md#9-modo-demostración-solo-lectura)).

## Lógica del veredicto

| Veredicto | Condición estadística | Qué significa |
|---|---|---|
| **OFERTA REAL (MÍNIMO HISTÓRICO)** | Precio ≤ 1.02 × mínimo y descuento real ≥ 10 % bajo la mediana base. | El precio cayó genuinamente a su punto más bajo registrado. |
| **OFERTA REAL** | Descuento real ≥ 8 % respecto a la mediana, sin señal de inflación artificial. | Rebaja legítima. |
| **MARKETING / OFERTA INFLADA** | Anuncia ≥ 15 % OFF pero el descuento real es < 5 %, **o** el precio subió > 12 % sobre la mediana en los 14 días previos y luego "bajó". | Descuento maquillado. |
| **PRECIO NORMAL** | Variación dentro de ± 8 % respecto a la mediana. | Sin urgencia. |
| **SOBREPRECIO** | Precio > 8 % por encima de la mediana. | Conviene esperar. |
| **EN OBSERVACIÓN** | Menos de 5 registros o menos de 7 días de historial. | Aún no hay base suficiente. |

La **mediana base** usa los últimos 90 días excluyendo la última semana (si hay ≥ 5 registros en esa
ventana), para que una inflación previa al evento no contamine la referencia.

## Arquitectura

| | Local (`uvicorn`) | Cloudflare Workers (Python / Pyodide) |
|---|---|---|
| Entrypoint | `src/server.py` | `src/worker.py` |
| Base de datos | `SQLiteBackend` (archivo) | `D1Backend` (binding `DB`) |
| HTTP | `httpx` | `fetch()` nativo (httpx no soporta TLS en Pyodide) |
| Refresco periódico | APScheduler | Cron Trigger `17 */6 * * *` |
| Dashboard | Ruta `/` de FastAPI | Workers Static Assets (`./static`) |

```
ml-price-tracker/
├── src/
│   ├── app.py            # API FastAPI compartida (resuelve D1 o SQLite por request)
│   ├── tracker.py        # Extractor, motor de veredictos, refresco y demos
│   ├── storage.py        # SQLiteBackend / D1Backend + operaciones de negocio
│   ├── http_client.py    # HttpxClient / WorkersFetchClient
│   ├── meli_auth.py      # OAuth de Mercado Libre (state de un solo uso, refresh rotativo)
│   ├── access.py         # Validación del JWT de Cloudflare Access (RS256 en Python puro)
│   ├── server.py         # Servidor local (lifespan, APScheduler, dashboard)
│   └── worker.py         # Entrypoint del Worker (fetch + scheduled)
├── static/               # Dashboard (index.html) y logo
├── migrations/           # Esquema SQL (D1 y SQLite local)
├── scripts/smoke_test.sh # Smoke test que el CI corre contra ambos runtimes
├── tests/                # 140 tests; almacenamiento contra SQLite y un D1 simulado
├── docs/                 # FINDINGS.md (hallazgos) y DEPLOY.md (despliegue)
├── wrangler.jsonc        # Worker: D1, cron, assets, dominio
└── .github/workflows/ci.yml
```

## Probarlo en local

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-local.txt
uvicorn server:app --app-dir src --reload
```

Abre <http://127.0.0.1:8000> y pulsa **Demo: Trampa Black Friday** o **Demo: Oferta Real**.

Para ejecutar el Worker real en local (Pyodide + D1), con Node 22 y [uv](https://docs.astral.sh/uv/) ≥ 0.13.4:

```bash
npm ci
uv run pywrangler d1 migrations apply ml-price-tracker --local
uv run pywrangler dev    # http://localhost:8787
```

Despliegue propio en Cloudflare (token, dominio, OAuth de Mercado Libre y Access):
**[docs/DEPLOY.md](docs/DEPLOY.md)**.

## API

| Método | Ruta | Descripción |
|---|---|---|
| `POST` | `/api/track` | `{"url": "…"}` (URL, link `meli.la` o ID): toma un snapshot y devuelve el reporte. |
| `GET` | `/api/products` | Productos monitoreados. |
| `GET` | `/api/products/{id}` | Historial y análisis. |
| `POST` | `/api/products/{id}/refresh` | Snapshot inmediato. |
| `DELETE` | `/api/products/{id}` | Deja de monitorear y borra el historial. |
| `POST` | `/api/refresh-all` | Refresca todos (lo que hace el cron). |
| `POST` | `/api/demo/{fake_bf\|real_deal}` | Genera 60 días de datos sintéticos. |
| `GET` | `/api/meli/status` · `/api/meli/connect` · `/api/meli/callback` | Conexión OAuth con Mercado Libre. |
| `POST` | `/api/meli/disconnect` | Borra los tokens guardados. |
| `GET` | `/api/me` | Usuario de la sesión de Cloudflare Access. |
| `GET` | `/healthz` | Health check. |

## Desarrollo y CI

```bash
pip install -r requirements-dev.txt
ruff check . && ruff format --check .
pytest --cov=src
```

| Job | Qué valida |
|---|---|
| **Lint** | `ruff check` y `ruff format --check`. |
| **Tests** | pytest en Python 3.11, 3.12 y 3.13 (cobertura ≥ 85 %). |
| **Smoke (uvicorn)** | Servidor local + `scripts/smoke_test.sh`. |
| **Smoke (Worker)** | Worker real con `pywrangler dev` (Pyodide + D1 local), mismo smoke test y cron. |
| **Deploy** | Solo en la rama por defecto: D1, migraciones, `pywrangler deploy` y health check. |

## Licencia

[MIT](LICENSE). Mercado Libre es una marca de su respectivo titular; este proyecto no está afiliado
ni respaldado por Mercado Libre.
