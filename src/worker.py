"""Entrypoint de Cloudflare Workers (Python / Pyodide).

- ``fetch``: la API FastAPI (el dashboard lo sirve Workers Static Assets desde ./static).
- ``scheduled``: Cron Trigger que reemplaza a APScheduler y toma snapshots periódicos.
"""

from workers import WorkerEntrypoint, asgi

import tracker
from app import app, services_from_worker_env


class Default(WorkerEntrypoint):
    async def fetch(self, request):
        return await asgi.fetch(app, request, self.env)

    async def scheduled(self, controller, env, ctx):
        # Se usa self.env: según la versión del SDK, el parámetro `env` puede llegar vacío.
        svc = services_from_worker_env(self.env)
        # Se pide el token en cada corrida aunque no haya productos: así el refresh token
        # (de un solo uso y válido 6 meses) se renueva periódicamente y nunca caduca.
        token = await svc.meli.get_access_token()
        result = await tracker.refresh_all_products(
            svc.storage, svc.http, token, svc.refresh_delay, svc.max_refresh
        )
        print(f"[cron {controller.cron}] {result}")
