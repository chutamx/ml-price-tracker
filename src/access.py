"""Validación del JWT de Cloudflare Access (cabecera ``Cf-Access-Jwt-Assertion``).

Cloudflare Access pide el login en el edge, antes de que la petición llegue al Worker.
Validar además el JWT dentro del Worker es la práctica recomendada por Cloudflare: garantiza
que ninguna ruta (otro hostname, una preview, una mala configuración) quede abierta.

``ctx.access`` no está disponible cuando el Worker usa Static Assets (nuestro caso), así que
la firma RS256 se verifica aquí en Python puro (sin dependencias nativas, funciona en Pyodide).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from http_client import HttpClient

# Prefijo DER de DigestInfo para SHA-256 (RFC 8017, sección 9.2).
_SHA256_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")


class AccessError(Exception):
    """El token no es válido (firma, audiencia, emisor o vigencia)."""


def _b64url_decode(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def _b64url_int(data: str) -> int:
    return int.from_bytes(_b64url_decode(data), "big")


def rs256_verify(n: int, e: int, message: bytes, signature: bytes) -> bool:
    """Verifica una firma RSASSA-PKCS1-v1_5 con SHA-256."""
    k = (n.bit_length() + 7) // 8
    if len(signature) != k:
        return False
    s = int.from_bytes(signature, "big")
    if s >= n:
        return False
    encoded = pow(s, e, n).to_bytes(k, "big")
    digest_info = _SHA256_DIGEST_INFO + hashlib.sha256(message).digest()
    padding_len = k - len(digest_info) - 3
    if padding_len < 8:
        return False
    expected = b"\x00\x01" + b"\xff" * padding_len + b"\x00" + digest_info
    return hmac.compare_digest(encoded, expected)


def normalize_team_domain(team_domain: str) -> str:
    """'miequipo' | 'miequipo.cloudflareaccess.com' | 'https://…/' → 'https://miequipo.cloudflareaccess.com'."""
    value = team_domain.strip().rstrip("/")
    if "://" not in value:
        if "." not in value:
            value = f"{value}.cloudflareaccess.com"
        value = f"https://{value}"
    return value


class AccessVerifier:
    def __init__(
        self,
        team_domain: str,
        audience: str,
        http: HttpClient,
        cache_ttl: float = 3600.0,
        leeway: float = 60.0,
    ) -> None:
        self.issuer = normalize_team_domain(team_domain)
        self.audience = audience.strip()
        self.http = http
        self.cache_ttl = cache_ttl
        self.leeway = leeway
        self._keys: dict[str, tuple[int, int]] = {}
        self._fetched_at = 0.0

    async def _get_keys(self, force: bool = False) -> dict[str, tuple[int, int]]:
        fresh = time.time() - self._fetched_at < self.cache_ttl
        if self._keys and fresh and not force:
            return self._keys
        resp = await self.http.get(f"{self.issuer}/cdn-cgi/access/certs", timeout=10.0)
        if resp.status != 200:
            raise AccessError(f"No se pudieron obtener las llaves de Access (HTTP {resp.status})")
        keys = {
            jwk["kid"]: (_b64url_int(jwk["n"]), _b64url_int(jwk["e"]))
            for jwk in resp.json().get("keys", [])
            if jwk.get("kty") == "RSA" and "kid" in jwk
        }
        if not keys:
            raise AccessError("Access no devolvió llaves RSA")
        self._keys, self._fetched_at = keys, time.time()
        return keys

    async def verify(self, token: str, now: float | None = None) -> dict[str, Any]:
        parts = (token or "").split(".")
        if len(parts) != 3:
            raise AccessError("Token mal formado")
        try:
            header = json.loads(_b64url_decode(parts[0]))
            claims = json.loads(_b64url_decode(parts[1]))
            signature = _b64url_decode(parts[2])
        except (ValueError, json.JSONDecodeError) as exc:
            raise AccessError("Token mal formado") from exc

        if header.get("alg") != "RS256":
            raise AccessError("Algoritmo no permitido")
        kid = header.get("kid")
        keys = await self._get_keys()
        if kid not in keys:  # rotación de llaves: se refresca el JWKS una vez
            keys = await self._get_keys(force=True)
        if kid not in keys:
            raise AccessError("Llave de firma desconocida")
        n, e = keys[kid]
        if not rs256_verify(n, e, f"{parts[0]}.{parts[1]}".encode(), signature):
            raise AccessError("Firma inválida")

        audiences = claims.get("aud")
        audiences = [audiences] if isinstance(audiences, str) else (audiences or [])
        if self.audience not in audiences:
            raise AccessError("Audiencia (AUD) incorrecta")
        if claims.get("iss") != self.issuer:
            raise AccessError("Emisor incorrecto")
        now = time.time() if now is None else now
        if float(claims.get("exp", 0)) < now - self.leeway:
            raise AccessError("Sesión expirada")
        if float(claims.get("nbf", 0)) > now + self.leeway:
            raise AccessError("Token aún no válido")
        return claims


# Caché a nivel de isolate: el JWKS se reutiliza entre peticiones del mismo Worker.
_VERIFIERS: dict[tuple[str, str], AccessVerifier] = {}


def get_verifier(team_domain: str, audience: str, http: HttpClient) -> AccessVerifier:
    key = (normalize_team_domain(team_domain), audience.strip())
    if key not in _VERIFIERS:
        _VERIFIERS[key] = AccessVerifier(team_domain, audience, http)
    return _VERIFIERS[key]
