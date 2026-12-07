# Despliegue en Cloudflare Workers

Guía para desplegar tu propia instancia. La del autor vive en `ml-price-tracker.chuta.mx`; para la
tuya, cambia el dominio en `wrangler.jsonc` (ver *Dominio propio*).

> Antes de invertir tiempo, lee [FINDINGS.md](FINDINGS.md): desde Cloudflare, Mercado Libre no
> entrega precios de terceros (API 403 y página anti-bot). El despliegue funciona y las demos
> también, pero el rastreo de productos reales no.

## 1. Cómo funciona el pipeline

El job **Deploy** de `.github/workflows/ci.yml` corre en cada push a la rama por defecto (o con
*Run workflow*) después de que pasen lint, tests y ambos smoke tests:

1. Verifica que el token puede leer la zona del dominio (falla con un mensaje claro si no).
2. Crea la base D1 `ml-price-tracker` si no existe e inyecta su ID en `wrangler.jsonc`.
3. Aplica las migraciones de `migrations/` (`wrangler d1 migrations apply --remote`).
4. Despliega con `pywrangler deploy` (código, dependencias, assets, Cron Trigger y Custom Domain).
5. Copia al Worker, como secrets, los `MELI_*` que existan en GitHub.
6. Health check: acepta HTTP 200, o la redirección al login si Cloudflare Access está activo.

Si faltan las credenciales de Cloudflare, el job se omite con un aviso y el CI sigue en verde.
En pull requests (incluidos los de forks) nunca se despliega ni se exponen secrets.

## 2. Secrets y variables de GitHub

*Settings → Secrets and variables → Actions.*

| Secret | Obligatorio | Valor |
|---|---|---|
| `CLOUDFLARE_API_TOKEN` | Sí | API token con los permisos de la sección 3. |
| `CLOUDFLARE_ACCOUNT_ID` | Sí | *Workers & Pages* → panel derecho → *Account ID*. |
| `MELI_CLIENT_ID` / `MELI_CLIENT_SECRET` | No | App de Mercado Libre (sección 5). |
| `MELI_ACCESS_TOKEN` | No | Token fijo de respaldo (caduca a las 6 h). |
| `CF_ACCESS_CLIENT_ID` / `CF_ACCESS_CLIENT_SECRET` | No | Service token para que el health check atraviese Access. |

| Variable (pestaña *Variables*) | Uso |
|---|---|
| `ACCESS_TEAM_DOMAIN` / `ACCESS_AUD` | Activan la validación del JWT de Cloudflare Access en el Worker (sección 6). |

## 3. Permisos del API token de Cloudflare

*My Profile → API Tokens → Create Token → Create Custom Token.*

| Tipo | Recurso | Permiso | Para qué |
|---|---|---|---|
| Account | **Workers Scripts** | **Edit** | Subir el Worker, sus secrets y el Cron Trigger. |
| Account | **D1** | **Edit** | Crear la base y aplicar migraciones. |
| Account | Account Settings | Read | Que wrangler lea la cuenta. |
| User | User Details | Read | `wrangler whoami`. |
| Zone | Zone | Read | Encontrar la zona del dominio. |
| Zone | **Workers Routes** | **Edit** | Crear el Custom Domain. |

*Account Resources:* tu cuenta. *Zone Resources:* solo la zona de tu dominio.

## 4. Dominio propio

`wrangler.jsonc` publica el Worker como
[Custom Domain](https://developers.cloudflare.com/workers/configuration/routing/custom-domains/):

```jsonc
"routes": [{ "pattern": "ml-price-tracker.tu-dominio.com", "custom_domain": true }],
"workers_dev": false,
"preview_urls": false,
```

Cloudflare crea el registro DNS y el certificado en el primer deploy (la zona debe estar en la misma
cuenta y no debe existir antes un registro para ese hostname). El CI lee el dominio de este archivo,
así que no hay que cambiarlo en ningún otro lugar. Para usar `*.workers.dev`, elimina `routes` y pon
`"workers_dev": true` (y ajusta el paso *Check custom domain zone access* del workflow).

## 5. Conectar Mercado Libre (OAuth)

1. Crea una app en [developers.mercadolibre.com.mx](https://developers.mercadolibre.com.mx/) →
   *Mis aplicaciones*. La primera app de una cuenta puede requerir un formulario de solicitud previo.

   | Campo | Valor |
   |---|---|
   | Redirect URI | `https://<tu-dominio>/api/meli/callback` (el dashboard muestra la exacta) |
   | Flujos OAuth | **Authorization Code** + **Refresh Token** |
   | PKCE | Desactivado (se usa la Secret Key) |
   | Negocio | Mercado Libre |
   | Permisos | Solo **lectura** |
   | Tópicos / notificaciones | Ninguno |

2. Guarda `MELI_CLIENT_ID` (App ID) y `MELI_CLIENT_SECRET` (Secret Key) como secrets de GitHub y
   relanza el workflow.
3. En el dashboard: **Conectar Mercado Libre** → autoriza → vuelves con el estado *CONECTADO*.

Los tokens viven en la tabla `oauth_tokens` de D1 y se renuevan solos (al usarlos y en cada corrida
del cron). **Desconectar** los borra.

## 6. Login con Cloudflare Access (recomendado)

La API no tiene usuarios propios: cualquiera que conozca la URL puede agregar o borrar productos.
[Cloudflare Access](https://developers.cloudflare.com/workers/configuration/cloudflare-access/)
pone un login delante (gratis hasta 50 usuarios). El cron no se ve afectado.

1. *Workers & Pages → ml-price-tracker → Access → Protect this Worker behind Access* → **All traffic**.
2. Política **Cloudflare account** (solo miembros de tu cuenta) o una regla *Emails* con tu correo.
   No uses *Email domain* con un proveedor público (`gmail.com`): dejaría entrar a cualquiera.
3. Opcional, recomendado: define las variables `ACCESS_TEAM_DOMAIN` (*Zero Trust → Settings → Team
   domain*) y `ACCESS_AUD` (*Access → Applications → AUD Tag*). Con ellas el Worker verifica la firma
   del JWT en cada petición (401 sin token, 403 si es inválido; 503 si solo defines una).

## 7. Límites de Cloudflare a tener en cuenta

- **CPU:** el plan Free permite 10 ms por invocación. Python (Pyodide) es más pesado que JS; el
  extractor evita parsear la página completa cuando puede.
- **Subrequests:** 50 por invocación en Free; por eso el cron procesa como máximo
  `MAX_REFRESH_PER_RUN` (40) productos por corrida.

## 8. Variables de entorno

| Variable | Dónde | Default | Descripción |
|---|---|---|---|
| `ML_TRACKER_DB` | local | `ml_prices.db` | Archivo SQLite. |
| `REFRESH_HOURS` | local | `6` | Intervalo de APScheduler. |
| `ENABLE_SCHEDULER` | local | `1` | `0` desactiva el refresco automático. |
| `REFRESH_DELAY_SECONDS` | ambos | `2` | Pausa entre productos durante el refresco. |
| `MAX_REFRESH_PER_RUN` | Worker | `40` | Tope de productos por corrida del cron. |
| `MELI_CLIENT_ID` / `MELI_CLIENT_SECRET` | ambos | — | OAuth de Mercado Libre. |
| `MELI_REDIRECT_URI` | ambos | se calcula | Fuerza la Redirect URI del OAuth. |
| `MELI_ACCESS_TOKEN` | ambos | — | Token fijo de respaldo. |
| `ACCESS_TEAM_DOMAIN` / `ACCESS_AUD` | Worker | — | Validación del JWT de Access. |
| `READ_ONLY` | ambos | `1` en `wrangler.jsonc` | Modo demostración (ver sección 9). |

En el Worker, las variables no secretas van en `vars` de `wrangler.jsonc`. Para probar el Worker en
local, copia `.dev.vars.example` a `.dev.vars`.

## 9. Modo demostración (solo lectura)

La instancia pública de portafolio corre con `"READ_ONLY": "1"` en los `vars` de `wrangler.jsonc`:

- **Permitido:** ver el dashboard, los productos y su análisis, y generar las **demos**. Una demo
  solo se regenera si no existe o si su último dato tiene más de un día, así que pulsarla muchas
  veces no escribe en D1.
- **Bloqueado (HTTP 403):** `POST /api/track`, `POST /api/products/{id}/refresh`,
  `DELETE /api/products/{id}`, `POST /api/refresh-all` y todo el flujo `/api/meli/*` de conexión y
  desconexión. Así nadie puede borrar datos ni conectar su cuenta de Mercado Libre a tu instancia.
- El dashboard detecta el modo con `GET /api/me` (`"read_only": true`): deshabilita el campo de URL
  y oculta la conexión con Mercado Libre y los botones de actualizar y borrar.

Para tu propia instancia privada, pon `"READ_ONLY": "0"` (idealmente junto con Cloudflare Access).
En local el modo está apagado salvo que definas `READ_ONLY=1`.
