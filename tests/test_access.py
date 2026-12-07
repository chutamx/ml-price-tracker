"""Validación de JWT de Cloudflare Access, firmados con llaves RSA reales (cryptography)."""

import base64
import json
import time
from types import SimpleNamespace

import pytest
from conftest import FakeD1, FakeHttp
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi.testclient import TestClient

import access
import app as app_module
from access import AccessError, AccessVerifier, normalize_team_domain, rs256_verify

TEAM = "https://miequipo.cloudflareaccess.com"
AUD = "aud-tag-123"
CERTS_URL = f"{TEAM}/cdn-cgi/access/certs"


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def int_b64url(value: int) -> str:
    return b64url(value.to_bytes((value.bit_length() + 7) // 8, "big"))


class KeyPair:
    def __init__(self, kid: str):
        self.kid = kid
        self.private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        nums = self.private.public_key().public_numbers()
        self.jwk = {
            "kid": kid,
            "kty": "RSA",
            "alg": "RS256",
            "n": int_b64url(nums.n),
            "e": int_b64url(nums.e),
        }

    def sign(self, claims: dict, header: dict | None = None) -> str:
        head = {"alg": "RS256", "kid": self.kid, "typ": "JWT", **(header or {})}
        signing_input = f"{b64url(json.dumps(head).encode())}.{b64url(json.dumps(claims).encode())}"
        sig = self.private.sign(signing_input.encode(), padding.PKCS1v15(), hashes.SHA256())
        return f"{signing_input}.{b64url(sig)}"


@pytest.fixture(scope="module")
def key():
    return KeyPair("k1")


@pytest.fixture(autouse=True)
def clear_verifier_cache():
    access._VERIFIERS.clear()
    yield
    access._VERIFIERS.clear()


def valid_claims(**overrides):
    now = int(time.time())
    claims = {
        "aud": [AUD],
        "iss": TEAM,
        "email": "yo@example.com",
        "iat": now,
        "nbf": now,
        "exp": now + 3600,
    }
    claims.update(overrides)
    return claims


def certs_http(*keys):
    return FakeHttp({CERTS_URL: (200, {"keys": [k.jwk for k in keys]})})


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("miequipo", TEAM),
        ("miequipo.cloudflareaccess.com", TEAM),
        ("https://miequipo.cloudflareaccess.com/", TEAM),
        ("http://127.0.0.1:8790", "http://127.0.0.1:8790"),
    ],
)
def test_normalize_team_domain(raw, expected):
    assert normalize_team_domain(raw) == expected


def test_rs256_matches_cryptography(key):
    msg = b"hola"
    sig = key.private.sign(msg, padding.PKCS1v15(), hashes.SHA256())
    nums = key.private.public_key().public_numbers()
    assert rs256_verify(nums.n, nums.e, msg, sig)
    assert not rs256_verify(nums.n, nums.e, b"hola!", sig)
    assert not rs256_verify(nums.n, nums.e, msg, sig[:-1] + bytes([sig[-1] ^ 1]))
    assert not rs256_verify(nums.n, nums.e, msg, sig[1:])


async def test_valid_token_and_jwks_cache(key):
    http = certs_http(key)
    verifier = AccessVerifier(TEAM, AUD, http)
    assert (await verifier.verify(key.sign(valid_claims())))["email"] == "yo@example.com"
    assert (await verifier.verify(key.sign(valid_claims(aud=AUD))))["email"] == "yo@example.com"
    assert len(http.calls) == 1  # el JWKS se cachea


async def test_key_rotation_refetches_jwks(key):
    new_key = KeyPair("k2")
    http = certs_http(key)
    verifier = AccessVerifier(TEAM, AUD, http)
    await verifier.verify(key.sign(valid_claims()))
    http.responses = {CERTS_URL: (200, {"keys": [key.jwk, new_key.jwk]})}
    assert (await verifier.verify(new_key.sign(valid_claims())))["email"] == "yo@example.com"
    assert len(http.calls) == 2


@pytest.mark.parametrize(
    ("make_token", "message"),
    [
        (lambda k: "no-es-un-jwt", "mal formado"),
        (lambda k: "a.b.c", "mal formado"),
        (lambda k: k.sign(valid_claims(), {"alg": "HS256"}), "Algoritmo"),
        (lambda k: k.sign(valid_claims(), {"kid": "otra"}), "desconocida"),
        (lambda k: k.sign(valid_claims(aud=["otra-app"])), "Audiencia"),
        (lambda k: k.sign(valid_claims(iss="https://malo.cloudflareaccess.com")), "Emisor"),
        (lambda k: k.sign(valid_claims(exp=int(time.time()) - 3600)), "expirada"),
        (lambda k: k.sign(valid_claims(nbf=int(time.time()) + 3600)), "aún no"),
        (lambda k: KeyPair("k1").sign(valid_claims()), "Firma"),  # mismo kid, otra llave
    ],
)
async def test_invalid_tokens(key, make_token, message):
    verifier = AccessVerifier(TEAM, AUD, certs_http(key))
    with pytest.raises(AccessError, match=message):
        await verifier.verify(make_token(key))


async def test_tampered_payload_rejected(key):
    head, _, sig = key.sign(valid_claims()).split(".")
    forged = b64url(json.dumps(valid_claims(email="intruso@example.com")).encode())
    with pytest.raises(AccessError, match="Firma"):
        await AccessVerifier(TEAM, AUD, certs_http(key)).verify(f"{head}.{forged}.{sig}")


async def test_jwks_errors():
    with pytest.raises(AccessError, match="HTTP 500"):
        await AccessVerifier(TEAM, AUD, FakeHttp({CERTS_URL: (500, "x")}))._get_keys()
    with pytest.raises(AccessError, match="llaves RSA"):
        await AccessVerifier(TEAM, AUD, FakeHttp({CERTS_URL: (200, {"keys": []})}))._get_keys()


# --- Integración con la API (simulando el Worker con env de Access) -------------------


def worker_client(env):
    async def asgi_with_env(scope, receive, send):
        scope["env"] = env
        await app_module.app(scope, receive, send)

    return TestClient(asgi_with_env)


@pytest.fixture
def protected_env(key, monkeypatch):
    http = certs_http(key)
    monkeypatch.setattr(app_module, "WorkersFetchClient", lambda: http)
    return SimpleNamespace(DB=FakeD1(), ACCESS_TEAM_DOMAIN="miequipo", ACCESS_AUD=AUD)


def test_api_requires_access_jwt(protected_env, key):
    with worker_client(protected_env) as c:
        res = c.get("/api/products")
        assert res.status_code == 401
        assert c.get("/healthz").status_code == 401
        bad = c.get("/api/products", headers={"Cf-Access-Jwt-Assertion": "x.y.z"})
        assert bad.status_code == 403

        headers = {"Cf-Access-Jwt-Assertion": key.sign(valid_claims())}
        assert c.get("/api/products", headers=headers).json() == []
        assert c.get("/api/me", headers=headers).json() == {
            "user": "yo@example.com",
            "access_enabled": True,
            "read_only": False,
        }


def test_service_token_identity(protected_env, key):
    token = key.sign(valid_claims(email=None, common_name="ci.access"))
    with worker_client(protected_env) as c:
        me = c.get("/api/me", headers={"Cf-Access-Jwt-Assertion": token}).json()
    assert me["user"] == "ci.access"


def test_incomplete_access_config_fails_closed():
    env = SimpleNamespace(DB=FakeD1(), ACCESS_AUD=AUD)
    with worker_client(env) as c:
        res = c.get("/api/products")
    assert res.status_code == 503
    assert "ACCESS_TEAM_DOMAIN" in res.json()["detail"]


def test_without_access_config_api_is_open():
    with worker_client(SimpleNamespace(DB=FakeD1())) as c:
        assert c.get("/api/me").json() == {
            "user": None,
            "access_enabled": False,
            "read_only": False,
        }
