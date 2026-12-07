# Hallazgos: por qué el proyecto está en pausa

> **Resumen.** El sistema funciona de punta a punta (extractor, base de datos, motor de veredictos,
> dashboard, OAuth y despliegue en Cloudflare), pero **no puede obtener precios reales de Mercado
> Libre** desde un servidor en la nube:
>
> 1. La **API oficial** responde **403** a cualquier consulta de precio de publicaciones de otros
>    vendedores cuando la app no está certificada, aunque tenga un token OAuth válido y permisos de
>    lectura.
> 2. El **scraping de la página** desde Cloudflare termina en la página anti-bot
>    `account-verification`.
>
> Por eso el proyecto queda **en pausa** hasta que cambie alguna de estas dos condiciones.
> Pruebas realizadas entre el 27 de noviembre y el 7 de diciembre de 2026.

## 1. Objetivo original

Registrar el precio de productos de Mercado Libre cada 6 horas, construir un historial propio (ML no
publica uno) y detectar descuentos inflados ("sube el precio antes del Buen Fin y luego lo baja")
comparando contra la mediana histórica. El diseño completo está en el [README](../README.md).

## 2. Pruebas realizadas

### 2.1 Scraping desde Cloudflare Workers (27 nov 2026)

Con el Worker desplegado, se registraron dos productos de catálogo reales (`/p/MLM40935289` y
`/p/MLM23610616`):

- Mercado Libre respondió **HTTP 200**, pero el HTML **no contenía precio** (ni JSON-LD, ni los
  selectores `andes-money-amount`).
- Siguiendo las redirecciones desde un servidor, la página final es
  `https://www.mercadolibre.com.mx/gz/account-verification?go=…`: el control anti-bot de ML.

**Conclusión:** desde IPs de nube (Cloudflare y el entorno de pruebas) la lectura de páginas está
bloqueada.

### 2.2 API oficial sin token

```text
GET https://api.mercadolibre.com/items/MLM4262513208
→ 403 {"blocked_by":"PolicyAgent","code":"PA_UNAUTHORIZED_RESULT_FROM_POLICIES",
       "message":"At least one policy returned UNAUTHORIZED."}

GET https://api.mercadolibre.com/products/MLM39394582
→ 401 {"code":"unauthorized","message":"authorization value not present"}

GET https://api.mercadolibre.com/products/MLM39394582/items?limit=1
→ 403 {"blocked_by":"PolicyAgent", …}
```

### 2.3 API oficial con token OAuth de usuario (7 dic 2026)

Se creó una app en el DevCenter de Mercado Libre México y se conectó una cuenta real mediante el
flujo implementado en `src/meli_auth.py`:

| Configuración de la app | Valor |
|---|---|
| Propósito | Personal |
| Flujos OAuth | Authorization Code + Refresh Token (sin Client Credentials, sin PKCE) |
| Unidad de negocio | Mercado Libre |
| Permisos (1.er intento) | Usuarios → Lectura |
| Permisos (2.º intento) | + Publicación y sincronización → Lectura, + Métricas del negocio → Lectura (con reautorización) |

Resultado, idéntico en ambos intentos (producto compartido con el link corto `meli.la/23sy31Z`):

| Endpoint | Respuesta | Lectura |
|---|---|---|
| `GET /users/me` | **200** | El token es válido. |
| `GET /items/MLM4262513208` (publicación de otro vendedor) | **403** `Access to the requested resource is forbidden` | Solo se permiten publicaciones propias. |
| `GET /products/MLM39394582` (catálogo) | **200**, pero `buy_box_winner` vacío y sin precio | Datos descriptivos sí, precio no. |
| `GET /products/MLM39394582/items` (ofertas del catálogo) | **403** `At least one policy returned UNAUTHORIZED.` | Bloqueado. |
| `GET /sites/MLM/search?product_id=MLM39394582` | **403** `forbidden` | Búsqueda cerrada a terceros. |
| `GET /products/MLM4262513208` (ID de publicación como catálogo) | 404 `Product not found` | Esperado: no es un ID de catálogo. |

El código actual intenta todas estas rutas en cascada (ver `_fetch_via_api` y `_catalog_offer` en
`src/tracker.py`) y muestra en el dashboard el error exacto de cada una.

### 2.4 Otros hallazgos útiles

- **Links cortos** (`meli.la/…`, botón "Compartir" de la app): redirigen con **301** a
  `/p/{catálogo}?pdp_filters=item_id:{publicación}#…&wid={publicación}`. El sistema los resuelve salto
  a salto, sin seguir la última redirección (que termina en la página anti-bot).
- **OAuth en Android:** la URL de autorización se abre en la **app de Mercado Libre** y el callback
  llega a su navegador interno, sin las cookies del navegador original. Por eso el `state` anti-CSRF
  se guarda en el servidor (D1, un solo uso) y no solo en una cookie.
- **Tokens:** el access token dura 6 h; el refresh token, 6 meses y es de **un solo uso** (cada
  renovación devuelve uno nuevo). El cron lo renueva en cada corrida.
- **Creación de la app:** para la primera app de la cuenta, el DevCenter pidió primero un formulario
  de solicitud ("Application Creation Request", alojado en Google Forms de Mercadolibre SRL) con el
  usuario, el uso previsto, la descripción y la Redirect URI. Tras aprobarse, la creación se hizo
  directamente en el DevCenter.

## 3. Investigación externa

Otros proyectos documentan exactamente las mismas respuestas:

- [`Santosl2/mercado-livre-cli`](https://github.com/Santosl2/mercado-livre-cli): *"Desde 2025, o
  Mercado Livre restringe algumas rotas para apps que não são certificados."* Marca como 403
  `/items/{id}` ("liberado só para anúncios próprios"), `/items?ids=`, `/products/{id}/items` y
  `/sites/{site}/search`; como 200, `/products/{id}`, `/users/me` y categorías. Coincide con nuestra
  matriz.
- [`mtfrat/baratoya#3`](https://github.com/mtfrat/baratoya/pull/3) (oct 2026): *"Mercado Libre shut
  down public catalog search."* La búsqueda devuelve 403 desde IPs residenciales y de nube, con o sin
  token; la documentación solo permite búsquedas acotadas al propio vendedor.
- [Permisos funcionales](https://developers.mercadolibre.com.ar/es_ar/permisos-funcionales)
  (documentación oficial): *Publicación y sincronización* se describe como el permiso para crear,
  actualizar, pausar y eliminar las publicaciones **de la tienda propia**.
- [Developer Partner Program](https://developers.mercadolibre.com.ar/es_ar/developer-partner-program):
  la certificación exige una evaluación de seguridad (≥ 65 %) y compromisos de desarrollo; en
  [Global Selling](https://global-selling.mercadolibre.com/devsite/en_us/specific-regulations/developer-partner-program-global-selling)
  además pide un GMV mínimo y usuarios activos. **No es viable para una herramienta personal**, y
  ninguna fuente confirma que la certificación habilite precios de terceros.
- El scraping comercial invierte en infraestructura anti-bloqueo
  ([ejemplo](https://dev.to/devil_scrapes/we-doubled-mercado-libres-scraper-memory-and-clearance-went-from-50-to-90-with-zero-code-33p0)).

## 4. Cómo lo resuelven las herramientas existentes

| Enfoque | Ejemplos | Cómo obtienen el precio |
|---|---|---|
| **Extensión del navegador (colaborativa)** | [Neto](https://github.com/neto-precios/neto) (código abierto), [Lupa Precios](https://lupaprecios.com/), Melibel, MLSellerTools, PrecioRadar | La extensión lee el precio en la página que el usuario **ya está viendo** y lo envía al servidor. El historial *"se construye con las visitas de quienes usan la extensión"* (Neto). Evitan la API y el anti-bot. |
| **Scraping a gran escala** | [Knasta](https://knasta.pe/), Zoom y Buscapé (Brasil), Priceva | Rastreo desde servidores con infraestructura anti-bloqueo. La metodología no es pública. |
| **Partner certificado** | [Nubimetrics](https://centrodepartners.mercadolibre.com.ar/apps/nubimetrics) (Platinum) | Acceso oficial a la API. Orientado a vendedores. |
| **Comunidad** | Promodescuentos, Pelando | Los usuarios comparten precios y ofertas. |

Neto usa la **misma arquitectura** que este proyecto (Cloudflare Workers + D1 + recálculo
programado); la diferencia es quién captura el precio.

## 5. Qué haría falta para retomarlo

| Opción | Esfuerzo | Notas |
|---|---|---|
| ML vuelve a abrir `/items` o `/products/{id}/items` a apps no certificadas | Ninguno | El código ya consulta esas rutas en cascada: funcionaría sin cambios. |
| Certificación en el Developer Partner Program | Alto | Requisitos pensados para integradores comerciales. |
| **Extensión de navegador** que capture el precio al visitar el producto | Medio | Reutiliza backend, D1, motor de veredictos y dashboard. El historial solo crece con las visitas; Chrome en Android no admite extensiones (Firefox y Edge para Android sí). |
| Recolector en una red residencial que envíe precios al Worker | Medio | Requiere un equipo encendido; sin garantía de que el anti-bot no lo bloquee también. |
| Proveedor de scraping con proxies residenciales | Medio / costo mensual | Revisar los términos de uso de Mercado Libre antes de considerarlo. |

## 6. Qué sí funciona hoy

- Motor de veredictos (mediana robusta, detección de inflación previa) con demos sintéticas.
- Persistencia dual SQLite / D1 con migraciones compartidas.
- OAuth 2.0 completo con Mercado Libre: `state` firmado de un solo uso, refresh token rotativo y
  tolerancia a renovaciones concurrentes.
- Login con Cloudflare Access y validación RS256 del JWT en Python puro (Pyodide).
- Resolución de links cortos `meli.la` e IDs escritos a mano.
- CI con tests en 3 versiones de Python, smoke tests contra uvicorn y contra el Worker real
  (`pywrangler dev`), y deploy automático con dominio propio.

## 7. Reproducir las pruebas

Sin token (cualquiera puede ejecutarlas):

```bash
curl -s https://api.mercadolibre.com/items/MLM4262513208                 # 403 PolicyAgent
curl -s https://api.mercadolibre.com/products/MLM39394582                # 401
curl -s -o /dev/null -D - https://meli.la/23sy31Z | grep -i location     # 301 → /p/…&wid=…
```

Con token: despliega el proyecto ([docs/DEPLOY.md](DEPLOY.md)), conecta una cuenta desde el
dashboard y pega `https://meli.la/23sy31Z`. El mensaje de error enumera la respuesta de cada endpoint.
