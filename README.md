# ML Price Tracker — ¿Oferta Real o Marketing?

[![CI / Deploy](https://github.com/chutamx/ml-price-tracker/actions/workflows/ci.yml/badge.svg)](https://github.com/chutamx/ml-price-tracker/actions/workflows/ci.yml)

Rastreador de precios de Mercado Libre que construye su propio historial y emite un veredicto
estadístico sobre cada "oferta" para no caer en las trampas de Black Friday, Buen Fin o Hot Sale.

El sistema tiene cuatro módulos:

1. **Extractor híbrido**: API oficial con OAuth (`MELI_ACCESS_TOKEN`) o scraping del HTML (JSON-LD + selectores Andes UI).
2. **Base de datos SQLite**: serie de tiempo de precios. En local es un archivo SQLite; en Cloudflare es **D1** (SQLite administrado).
3. **Motor de veredictos**: compara el precio actual contra la mediana histórica y los últimos 14 días.
4. **Dashboard web** (FastAPI + Chart.js) con actualización periódica: APScheduler en local, **Cron Trigger** en Cloudflare.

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
ventana), para que una inflación previa al evento no contamine la referencia.

## Arquitectura

El mismo código corre en dos runtimes; solo cambian el almacenamiento, el cliente HTTP y el scheduler:

| | Local (`uvicorn`) | Cloudflare Workers (Python/Pyodide) |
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
│   ├── tracker.py        # Extractor, motor de veredicto, refresco y demos
│   ├── storage.py        # SQLiteBackend / D1Backend + operaciones de negocio
│   ├── http_client.py    # HttpxClient / WorkersFetchClient
│   ├── access.py         # Validación del JWT de Cloudflare Access (RS256 en Python puro)
│   ├── meli_auth.py      # OAuth de Mercado Libre: conexión y renovación automática del token
│   ├── server.py         # Servidor local (lifespan, APScheduler, dashboard)
│   └── worker.py         # Entrypoint del Worker (fetch + scheduled)
├── static/index.html     # Dashboard (Chart.js)
├── migrations/           # Esquema SQL (D1 y SQLite local)
├── scripts/smoke_test.sh # Smoke test usado por el CI contra ambos runtimes
├── tests/                # Pytest; los tests de almacenamiento corren contra SQLite y un D1 simulado
├── wrangler.jsonc        # Configuración del Worker (D1, cron, assets, vars)
├── pyproject.toml        # Dependencias que pywrangler empaqueta en el Worker
├── requirements-local.txt / requirements-dev.txt
└── .github/workflows/ci.yml
```

## Ejecución local

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-local.txt
uvicorn server:app --app-dir src --reload
```

Abre <http://127.0.0.1:8000> y usa los botones **Demo**, o pega una URL de Mercado Libre.

### Probar el Worker en local (Pyodide + D1 local)

Requiere Node 22 y [uv](https://docs.astral.sh/uv/) ≥ 0.13.4.

```bash
npm ci
uv run pywrangler d1 migrations apply ml-price-tracker --local
uv run pywrangler dev            # http://localhost:8787
curl "http://localhost:8787/cdn-cgi/local/scheduled?cron=17+*/6+*+*+*"   # dispara el cron
```

### Variables de entorno (local)

| Variable | Default | Descripción |
|---|---|---|
| `MELI_CLIENT_ID` / `MELI_CLIENT_SECRET` | — | Credenciales de tu app de Mercado Libre para conectar por OAuth (ver abajo). |
| `MELI_REDIRECT_URI` | (se calcula) | Fuerza la Redirect URI del OAuth si la calculada no coincide con la registrada. |
| `MELI_ACCESS_TOKEN` | — | Token fijo de respaldo. Caduca a las 6 h; preferible la conexión OAuth. |
| `ML_TRACKER_DB` | `ml_prices.db` | Ruta del archivo SQLite. |
| `REFRESH_HOURS` | `6` | Intervalo del refresco automático. |
| `REFRESH_DELAY_SECONDS` | `2` | Pausa entre productos durante el refresco (reduce bloqueos anti-bot). |
| `ENABLE_SCHEDULER` | `1` | Pon `0` para desactivar el refresco automático. |

En el Worker, `REFRESH_DELAY_SECONDS` y `MAX_REFRESH_PER_RUN` se definen en `vars` de
`wrangler.jsonc`, y `MELI_ACCESS_TOKEN` es un *secret* (ver abajo).

## Despliegue en Cloudflare Workers (automático desde GitHub Actions)

El job **Deploy** del workflow corre en cada push a la rama por defecto (o manualmente con
*Run workflow*) después de que pasen lint, tests y ambos smoke tests. Hace lo siguiente:

1. Crea la base D1 `ml-price-tracker` si no existe e inyecta su ID en `wrangler.jsonc`.
2. Aplica las migraciones de `migrations/` en D1 (`wrangler d1 migrations apply --remote`).
3. Despliega el Worker con `pywrangler deploy` (código, dependencias, assets y Cron Trigger).
4. Copia como secrets del Worker los `MELI_*` que existan en GitHub.
5. Verifica `/healthz` y el dashboard en **https://ml-price-tracker.chuta.mx**.

Si faltan las credenciales, el job se omite con un aviso y el CI sigue en verde.

### Secrets de GitHub (Settings → Secrets and variables → Actions)

| Secret | Obligatorio | Valor |
|---|---|---|
| `CLOUDFLARE_API_TOKEN` | Sí | API token con los permisos de abajo. |
| `CLOUDFLARE_ACCOUNT_ID` | Sí | ID de tu cuenta (Dashboard → Workers & Pages → panel derecho, *Account ID*). |
| `MELI_CLIENT_ID` / `MELI_CLIENT_SECRET` | Para productos reales | Credenciales de tu app de Mercado Libre (ver *Conectar Mercado Libre*). |
| `MELI_ACCESS_TOKEN` | No | Token fijo de respaldo (caduca a las 6 h). |

### Permisos del API token

Créalo en **My Profile → API Tokens → Create Token → Create Custom Token**:

| Tipo | Recurso | Permiso | Para qué |
|---|---|---|---|
| Account | **Workers Scripts** | **Edit** | Subir el Worker, sus secrets y el Cron Trigger. |
| Account | **D1** | **Edit** | Crear la base, listar y aplicar migraciones. |
| Account | Account Settings | Read | Que wrangler lea la cuenta. |
| User | User Details | Read | `wrangler whoami` (evita avisos de autenticación). |

| Zone | Zone | Read | Encontrar la zona `chuta.mx`. |
| Zone | **Workers Routes** | **Edit** | Crear el Custom Domain `ml-price-tracker.chuta.mx`. |

En **Account Resources** elige *Include → tu cuenta* y en **Zone Resources**
*Include → Specific zone → chuta.mx*.

### Dominio propio

La app se publica en **https://ml-price-tracker.chuta.mx** como
[Custom Domain](https://developers.cloudflare.com/workers/configuration/routing/custom-domains/)
(`routes` en `wrangler.jsonc`): Cloudflare crea el registro DNS y el certificado TLS en el primer
deploy. No debe existir antes un registro DNS para ese hostname. La URL `*.workers.dev` y las
preview URLs están desactivadas (`workers_dev: false`, `preview_urls: false`).

### Límites a tener en cuenta en Cloudflare

- **CPU**: el plan Free permite 10 ms de CPU por invocación. Python en Workers (Pyodide) es más
  pesado que JS; el extractor usa una ruta rápida (JSON-LD por regex) para evitar parsear toda la
  página, pero páginas grandes pueden exceder el límite (error 1102). El plan Workers Paid
  (5 USD/mes) sube el límite a 30 s.
- **Subrequests**: 50 por invocación en Free. Por eso el cron procesa como máximo
  `MAX_REFRESH_PER_RUN` (40) productos por corrida, empezando por los menos recientes.
- **Anti-bot**: verificado en producción (nov 2026): desde las IPs de Cloudflare, Mercado Libre
  devuelve páginas sin precio, así que **el scraping no funciona en el Worker**. Para rastrear
  productos reales desde Cloudflare hace falta la API oficial (`MELI_ACCESS_TOKEN`). Ojo: ese token
  caduca a las 6 horas; para uso continuo se necesita renovarlo con el *refresh token*.

## Conectar Mercado Libre (OAuth con renovación automática)

Desde Cloudflare, Mercado Libre bloquea la lectura de páginas, así que el Worker necesita la API
oficial. El access token dura 6 h y el refresh token 6 meses (de un solo uso), por eso la app guarda
ambos en D1 y los renueva sola: al usarlos y en cada ejecución del cron.

**1. Crear la app (gratis)** en [developers.mercadolibre.com.mx](https://developers.mercadolibre.com.mx/)
→ *Mis aplicaciones* → *Crear aplicación*, con tu cuenta normal de Mercado Libre:

| Campo | Valor |
|---|---|
| Redirect URI | `https://ml-price-tracker.chuta.mx/api/meli/callback` |
| Scopes / permisos | **Lectura** y **offline_access** (sin este no hay refresh token) |
| PKCE | Desactivado |
| Tópicos / notificaciones | Ninguno |

**2. Guardar las credenciales** como secrets de GitHub: `MELI_CLIENT_ID` (*App ID*) y
`MELI_CLIENT_SECRET` (*Secret Key*). Relanza el workflow: el deploy los copia al Worker.

**3. Conectar**: en el dashboard, tarjeta *Conexión con Mercado Libre* → **Conectar Mercado Libre** →
autoriza en Mercado Libre → vuelves al dashboard con el estado *CONECTADO*.

Los tokens se guardan en la tabla `oauth_tokens` de D1 (cifrada en reposo por Cloudflare). Con
**Desconectar** se borran. Si el refresh token se invalida (cambio de contraseña, revocación),
basta con volver a conectar.

## Login con Cloudflare Access

La app no tiene usuarios propios: el login lo hace [Cloudflare Access](https://developers.cloudflare.com/workers/configuration/cloudflare-access/)
en el edge, antes de llegar al Worker (gratis hasta 50 usuarios). El cron no se ve afectado.

**1. Activar Access (dashboard, una sola vez)**

1. **Workers & Pages → ml-price-tracker → Access → Protect this Worker behind Access**.
2. Elige **All traffic** (producción y previews).
3. Política: **Cloudflare account** (solo miembros de tu cuenta) o, en Zero Trust, una regla
   *Emails* con tu correo (login con código de un solo uso enviado por email).
   No uses *Email domain* con `gmail.com`: dejaría entrar a cualquier cuenta de Gmail.
4. **Apply Access**.

**2. Validación del JWT en el Worker (recomendado)**

Además del login en el edge, el Worker verifica la firma del JWT de Access (`Cf-Access-Jwt-Assertion`)
en cada petición a la API. Se activa al definir dos **Variables** de GitHub
(Settings → Secrets and variables → Actions → *Variables*):

| Variable | Dónde se obtiene |
|---|---|
| `ACCESS_TEAM_DOMAIN` | Zero Trust → Settings → *Team domain* (p. ej. `miequipo.cloudflareaccess.com`). |
| `ACCESS_AUD` | Zero Trust → Access → Applications → la app del Worker → *Application Audience (AUD) Tag*. |

Sin ellas, la protección es solo la del edge. Si defines una sin la otra, la API responde 503
(falla cerrada).

**3. Health check del CI (opcional)**

Con Access activo, el CI detecta la redirección al login y marca el deploy como
"protegido por Cloudflare Access". Para que además pruebe la API, crea un *service token*
(Zero Trust → Access → Service Auth), agrégalo a la app con una política **Service Auth** y guarda
`CF_ACCESS_CLIENT_ID` y `CF_ACCESS_CLIENT_SECRET` como secrets de GitHub.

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
| `GET` | `/api/me` | Usuario de la sesión de Access (`null` si Access no está activo). |
| `GET` | `/api/meli/status` | Estado de la conexión con Mercado Libre y Redirect URI a registrar. |
| `GET` | `/api/meli/connect` | Inicia el OAuth (redirige a Mercado Libre). |
| `GET` | `/api/meli/callback` | Recibe el código de Mercado Libre y guarda los tokens. |
| `POST` | `/api/meli/disconnect` | Borra los tokens guardados. |

> Con `ACCESS_TEAM_DOMAIN` y `ACCESS_AUD` configurados, todas las rutas exigen un JWT válido de
> Cloudflare Access (401 sin token, 403 si es inválido).

## Desarrollo y CI

```bash
pip install -r requirements-dev.txt
ruff check . && ruff format --check .
pytest --cov=src
```

| Job | Qué valida |
|---|---|
| **Lint** | `ruff check` y `ruff format --check`. |
| **Tests** | pytest en Python 3.11, 3.12 y 3.13 (cobertura ≥ 85 %). Los tests de almacenamiento corren contra SQLite y un D1 simulado. |
| **Smoke (uvicorn)** | Levanta el servidor local y corre `scripts/smoke_test.sh`. |
| **Smoke (Worker)** | Levanta el Worker real con `pywrangler dev` (Pyodide + D1 local), corre el mismo smoke test y dispara el cron. |
| **Deploy** | Solo en la rama por defecto: D1 + migraciones + `pywrangler deploy` + health check. |
