"""Conexión OAuth 2.0 con Mercado Libre y renovación automática del access token.

- El access token dura 6 h; el refresh token, 6 meses y es de **un solo uso** (cada
  renovación devuelve uno nuevo, que se guarda de inmediato).
- Los tokens viven en la tabla ``oauth_tokens`` (D1 en Cloudflare, SQLite en local).
- Si no hay conexión OAuth, se usa ``MELI_ACCESS_TOKEN`` estático como respaldo.

Docs: https://developers.mercadolibre.com.mx/es_ar/autenticacion-y-autorizacion
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import secrets
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

if TYPE_CHECKING:
    from http_client import HttpClient
    from storage import Storage

logger = logging.getLogger("ml_tracker.meli_auth")

PROVIDER = "mercadolibre"
DEFAULT_AUTH_URL = "https://auth.mercadolibre.com.mx/authorization"
DEFAULT_API_BASE = "https://api.mercadolibre.com"
REFRESH_MARGIN = timedelta(minutes=10)  # se renueva un poco antes de que caduque
STATE_TTL_SECONDS = 600


class MeliAuthError(RuntimeError):
    pass


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat()


def _parse_iso(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


class MeliAuth:
    def __init__(
        self,
        storage: Storage,
        http: HttpClient,
        client_id: str | None = None,
        client_secret: str | None = None,
        static_token: str | None = None,
        auth_url: str = DEFAULT_AUTH_URL,
        api_base: str = DEFAULT_API_BASE,
    ) -> None:
        self.storage = storage
        self.http = http
        self.client_id = (client_id or "").strip() or None
        self.client_secret = (client_secret or "").strip() or None
        self.static_token = (static_token or "").strip() or None
        self.auth_url = auth_url
        self.api_base = api_base.rstrip("/")

    @property
    def configured(self) -> bool:
        return bool(self.client_id and self.client_secret)

    # -- state anti-CSRF (firmado con el client_secret) -------------------------

    def _sign(self, payload: str) -> str:
        key = (self.client_secret or "").encode()
        digest = hmac.new(key, payload.encode(), hashlib.sha256).digest()
        return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()

    def new_state(self, now: float | None = None) -> str:
        payload = f"{int(now or time.time())}.{secrets.token_urlsafe(16)}"
        return f"{payload}.{self._sign(payload)}"

    def check_state(
        self, state: str, cookie_state: str | None = None, now: float | None = None
    ) -> None:
        """Valida firma y vigencia del state.

        La cookie es opcional: en Android el callback puede abrirse en el navegador interno
        de la app de Mercado Libre, donde no existe. Si viene y no coincide, se rechaza.
        """
        if cookie_state and not hmac.compare_digest(state or "", cookie_state):
            raise MeliAuthError("El parámetro state no coincide (posible CSRF o sesión vencida).")
        try:
            ts, nonce, sig = (state or "").split(".")
            issued = int(ts)
        except ValueError as exc:
            raise MeliAuthError("state mal formado") from exc
        if not hmac.compare_digest(sig, self._sign(f"{ts}.{nonce}")):
            raise MeliAuthError("Firma de state inválida")
        if (now or time.time()) - issued > STATE_TTL_SECONDS:
            raise MeliAuthError("La autorización tardó demasiado; vuelve a intentarlo.")

    async def issue_state(self) -> str:
        state = self.new_state()
        await self.storage.save_oauth_state(state)
        return state

    async def verify_state(self, state: str, cookie_state: str | None = None) -> None:
        self.check_state(state, cookie_state)
        if not await self.storage.consume_oauth_state(state):
            raise MeliAuthError(
                "Este enlace de autorización ya se usó o no es válido; vuelve a conectar."
            )

    # -- flujo OAuth --------------------------------------------------------------

    def authorization_url(self, redirect_uri: str, state: str) -> str:
        if not self.configured:
            raise MeliAuthError("Faltan MELI_CLIENT_ID / MELI_CLIENT_SECRET.")
        query = urlencode(
            {
                "response_type": "code",
                "client_id": self.client_id,
                "redirect_uri": redirect_uri,
                "state": state,
            }
        )
        return f"{self.auth_url}?{query}"

    async def _token_request(self, data: dict[str, str]) -> dict[str, Any]:
        payload = {
            "client_id": self.client_id or "",
            "client_secret": self.client_secret or "",
            **data,
        }
        resp = await self.http.post_form(f"{self.api_base}/oauth/token", payload)
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if resp.status != 200 or "access_token" not in body:
            detail = body.get("message") or body.get("error") or f"HTTP {resp.status}"
            raise MeliAuthError(f"Mercado Libre rechazó la solicitud de token: {detail}")
        return body

    def _to_record(
        self, body: dict[str, Any], previous_refresh: str | None = None
    ) -> dict[str, Any]:
        expires_in = int(body.get("expires_in") or 21600)
        return {
            "access_token": body["access_token"],
            # Si ML no devuelve refresh_token (app sin scope offline_access) se conserva el anterior.
            "refresh_token": body.get("refresh_token") or previous_refresh,
            "expires_at": _iso(datetime.now(UTC) + timedelta(seconds=expires_in)),
            "user_id": str(body["user_id"]) if body.get("user_id") is not None else None,
        }

    async def exchange_code(self, code: str, redirect_uri: str) -> dict[str, Any]:
        body = await self._token_request(
            {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri}
        )
        record = self._to_record(body)
        record["nickname"] = await self._fetch_nickname(record["access_token"])
        await self.storage.save_oauth_token(PROVIDER, record)
        return record

    async def _fetch_nickname(self, access_token: str) -> str | None:
        try:
            resp = await self.http.get(
                f"{self.api_base}/users/me",
                headers={"Authorization": f"Bearer {access_token}"},
                timeout=10.0,
            )
            return resp.json().get("nickname") if resp.status == 200 else None
        except Exception:  # noqa: BLE001 - el nickname es solo informativo
            return None

    async def refresh(self, record: dict[str, Any]) -> dict[str, Any]:
        if not record.get("refresh_token"):
            raise MeliAuthError(
                "No hay refresh token: activa el scope offline_access en tu app y reconecta."
            )
        body = await self._token_request(
            {"grant_type": "refresh_token", "refresh_token": record["refresh_token"]}
        )
        new_record = self._to_record(body, previous_refresh=record["refresh_token"])
        await self.storage.save_oauth_token(PROVIDER, new_record)
        logger.info("Token de Mercado Libre renovado; vence %s", new_record["expires_at"])
        return new_record

    async def get_access_token(self) -> str | None:
        """Token vigente (renovándolo si hace falta) o el estático de respaldo."""
        record = await self.storage.get_oauth_token(PROVIDER)
        if not record:
            return self.static_token
        if _parse_iso(record["expires_at"]) - datetime.now(UTC) > REFRESH_MARGIN:
            return record["access_token"]
        if not self.configured:
            logger.warning("Token de ML vencido y sin MELI_CLIENT_ID/SECRET para renovarlo.")
            return self.static_token
        try:
            return (await self.refresh(record))["access_token"]
        except MeliAuthError as exc:
            # Otra petición concurrente pudo haber renovado (el refresh token es de un solo uso).
            latest = await self.storage.get_oauth_token(PROVIDER)
            if latest and _parse_iso(latest["expires_at"]) > datetime.now(UTC):
                return latest["access_token"]
            logger.error("No se pudo renovar el token de Mercado Libre: %s", exc)
            return self.static_token

    async def status(self) -> dict[str, Any]:
        record = await self.storage.get_oauth_token(PROVIDER)
        if record:
            source = "oauth"
        elif self.static_token:
            source = "static"
        else:
            source = None
        return {
            "configured": self.configured,
            "connected": record is not None,
            "source": source,
            "user_id": record.get("user_id") if record else None,
            "nickname": record.get("nickname") if record else None,
            "expires_at": record.get("expires_at") if record else None,
            "updated_at": record.get("updated_at") if record else None,
            "can_refresh": bool(record and record.get("refresh_token")),
        }

    async def disconnect(self) -> bool:
        return await self.storage.delete_oauth_token(PROVIDER)
