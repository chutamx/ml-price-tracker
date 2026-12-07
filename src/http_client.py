"""Clientes HTTP async intercambiables.

httpx no puede abrir conexiones TLS dentro de Pyodide (Cloudflare Workers), así que en el
Worker se usa el ``fetch`` nativo del runtime. Ambos devuelven un ``HttpResult`` sencillo.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlencode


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
    location: str | None = None  # cabecera Location (solo con follow_redirects=False)

    def json(self) -> Any:
        return json.loads(self.text)

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise HttpError(self.status, self.url)


class HttpClient(Protocol):
    async def get(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        timeout: float = 20.0,
        follow_redirects: bool = True,
    ) -> HttpResult: ...

    async def post_form(
        self, url: str, data: dict[str, str], headers: dict[str, str] | None = None
    ) -> HttpResult: ...


FORM_HEADERS = {
    "Content-Type": "application/x-www-form-urlencoded",
    "Accept": "application/json",
}


class HttpxClient:
    """Cliente para ejecución local (uvicorn)."""

    async def get(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        timeout: float = 20.0,
        follow_redirects: bool = True,
    ) -> HttpResult:
        import httpx

        async with httpx.AsyncClient(follow_redirects=follow_redirects, timeout=timeout) as client:
            resp = await client.get(url, headers=headers or {})
            return HttpResult(
                resp.status_code, resp.text, str(resp.url), resp.headers.get("location")
            )

    async def post_form(
        self, url: str, data: dict[str, str], headers: dict[str, str] | None = None
    ) -> HttpResult:
        import httpx

        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                url, content=urlencode(data), headers={**FORM_HEADERS, **(headers or {})}
            )
            return HttpResult(resp.status_code, resp.text, str(resp.url))


class WorkersFetchClient:
    """Cliente para Cloudflare Workers (usa el fetch() del runtime)."""

    async def get(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        timeout: float = 20.0,
        follow_redirects: bool = True,
    ) -> HttpResult:
        from workers import fetch  # solo existe dentro del runtime de Workers

        resp = await fetch(
            url, headers=headers or {}, redirect="follow" if follow_redirects else "manual"
        )
        text = await resp.text()
        location = resp.headers.get("location")
        return HttpResult(
            int(resp.status), str(text), str(resp.url or url), str(location) if location else None
        )

    async def post_form(
        self, url: str, data: dict[str, str], headers: dict[str, str] | None = None
    ) -> HttpResult:
        from workers import fetch

        resp = await fetch(
            url,
            method="POST",
            headers={**FORM_HEADERS, **(headers or {})},
            body=urlencode(data),
        )
        text = await resp.text()
        return HttpResult(int(resp.status), str(text), str(resp.url or url))
