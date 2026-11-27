"""Clientes HTTP async intercambiables.

httpx no puede abrir conexiones TLS dentro de Pyodide (Cloudflare Workers), así que en el
Worker se usa el ``fetch`` nativo del runtime. Ambos devuelven un ``HttpResult`` sencillo.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Protocol


class HttpError(RuntimeError):
    def __init__(self, status: int, url: str) -> None:
        super().__init__(f"Mercado Libre respondió HTTP {status} para {url}")
        self.status = status
        self.url = url


@dataclass
class HttpResult:
    status: int
    text: str
    url: str

    def json(self) -> Any:
        return json.loads(self.text)

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise HttpError(self.status, self.url)


class HttpClient(Protocol):
    async def get(
        self, url: str, headers: dict[str, str] | None = None, timeout: float = 20.0
    ) -> HttpResult: ...


class HttpxClient:
    """Cliente para ejecución local (uvicorn)."""

    async def get(
        self, url: str, headers: dict[str, str] | None = None, timeout: float = 20.0
    ) -> HttpResult:
        import httpx

        async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
            resp = await client.get(url, headers=headers or {})
            return HttpResult(resp.status_code, resp.text, str(resp.url))


class WorkersFetchClient:
    """Cliente para Cloudflare Workers (usa el fetch() del runtime)."""

    async def get(
        self, url: str, headers: dict[str, str] | None = None, timeout: float = 20.0
    ) -> HttpResult:
        from workers import fetch  # solo existe dentro del runtime de Workers

        resp = await fetch(url, headers=headers or {}, redirect="follow")
        text = await resp.text()
        return HttpResult(int(resp.status), str(text), str(resp.url or url))
