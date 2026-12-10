"""Authentication tests / stac-auth-proxy (Keycloak/OIDC) tests."""

from __future__ import annotations

import sys
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from stac_auth_proxy import Settings as ProxySettings

from eoapi.stac.main import (
    CATALOG_TRANSACTION_EXTENSION,
    CATALOGS_EXTENSION,
    COLLECTION_TRANSACTION_EXTENSION,
    create_app,
)
from eoapi.stac.oidc import NON_PROXY_UPSTREAM_URL, WRITE_ENDPOINTS

if TYPE_CHECKING:
    from collections.abc import Iterator

    from fastapi import FastAPI

ISSUER = "https://keycloak.example/realms/maap"
DISCOVERY_URL = f"{ISSUER}/.well-known/openid-configuration"
ORIGIN = "https://browser.example"


@pytest.fixture(scope="module")
def private_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def oidc_env(monkeypatch: pytest.MonkeyPatch, private_key: rsa.RSAPrivateKey) -> None:
    """Enable auth and mock OIDC discovery + JWKS"""
    monkeypatch.setenv("MAAP_AUTH_OIDC_DISCOVERY_URL", DISCOVERY_URL)
    monkeypatch.setenv("MAAP_AUTH_ALLOWED_JWT_AUDIENCES", "account")

    enforce = sys.modules["stac_auth_proxy.middleware.EnforceAuthMiddleware"]
    response = SimpleNamespace(
        raise_for_status=lambda: None,
        json=lambda: {"jwks_uri": f"{ISSUER}/protocol/openid-connect/certs"},
    )
    monkeypatch.setattr(enforce.httpx, "get", lambda _url: response)
    fake_jwks = SimpleNamespace(
        get_signing_key_from_jwt=lambda _t: SimpleNamespace(
            key=private_key.public_key()
        )
    )
    monkeypatch.setattr(enforce.jwt, "PyJWKClient", lambda _url: fake_jwks)


@pytest.fixture
def app(oidc_env: None) -> FastAPI:
    return create_app(enabled_extensions=set(), connect_to_database=False)


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    yield TestClient(app, raise_server_exceptions=False)


def _token(key: rsa.RSAPrivateKey, **overrides: object) -> dict[str, str]:
    claims = {
        "iss": ISSUER,
        "aud": "account",
        "exp": int(time.time()) + 300,
        **overrides,
    }
    token = jwt.encode(claims, key, algorithm="RS256")
    return {"Authorization": f"Bearer {token}"}


def test_reads_require_a_token(client: TestClient) -> None:
    response = client.get("/collections")
    assert response.status_code == 401
    assert response.json() == {"detail": "Not authenticated"}


def test_landing_page_requires_a_token(client: TestClient) -> None:
    # The landing page lists per-user catalogs (usernames), so it stays private
    assert client.get("/").status_code == 401


def test_valid_token_is_accepted(client: TestClient, private_key) -> None:
    response = client.get("/collections", headers=_token(private_key))
    assert response.status_code not in (401, 403)


def test_swagger_login_redirect_is_public(client: TestClient) -> None:
    # Keycloak sends the browser here after login, before it has a token
    response = client.get("/docs/oauth2-redirect")
    assert response.status_code == 200


def test_compression_does_not_break_openapi_login_scheme(
    client: TestClient,
) -> None:
    response = client.get("/api", headers={"Accept-Encoding": "gzip"})
    assert response.status_code == 200
    assert "oidcAuth" in response.json()["components"]["securitySchemes"]


def test_cors_preflight_is_answered_without_a_token(client: TestClient) -> None:
    response = client.options(
        "/collections",
        headers={
            "Origin": ORIGIN,
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "authorization",
        },
    )
    assert response.status_code == 200
    assert "Authorization" in response.headers["access-control-allow-headers"]
    assert response.headers["access-control-allow-origin"] in ("*", ORIGIN)


def test_auth_rejections_carry_cors_headers(client: TestClient) -> None:
    # Without the outermost CORS layer the browser cannot read the 401 and
    # reports a generic CORS error instead
    response = client.get("/collections", headers={"Origin": ORIGIN})
    assert response.status_code == 401
    assert response.headers["access-control-allow-origin"] in ("*", ORIGIN)


def test_expired_token_is_rejected(client: TestClient, private_key) -> None:
    headers = _token(private_key, exp=int(time.time()) - 10)
    assert client.get("/collections", headers=headers).status_code == 401


def test_placeholder_upstream_url_does_not_enable_link_rewriting() -> None:
    # the proxy adds ProcessLinksMiddleware when the upstream path is not "/"
    # which would silently rewrite the links in our responses
    settings = ProxySettings(
        upstream_url=NON_PROXY_UPSTREAM_URL, oidc_discovery_url=DISCOVERY_URL
    )
    assert settings.upstream_url.path == "/"


def test_proxy_link_rewriting_is_not_in_the_middleware_stack(app: FastAPI) -> None:
    middleware_names = {middleware.cls.__name__ for middleware in app.user_middleware}
    assert "EnforceAuthMiddleware" in middleware_names
    assert "ProcessLinksMiddleware" not in middleware_names


def test_default_has_reads_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MAAP_AUTH_OIDC_DISCOVERY_URL", raising=False)
    app = create_app(enabled_extensions=set(), connect_to_database=False)
    client = TestClient(app, raise_server_exceptions=False)
    assert client.get("/collections").status_code not in (401, 403)


@pytest.fixture
def write_client(oidc_env: None, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """App configured with collection + catalog transactions and OIDC auth, not Basic"""
    monkeypatch.delenv("MAAP_TRANSACTION_AUTH_MODE", raising=False)
    app = create_app(
        enabled_extensions={
            COLLECTION_TRANSACTION_EXTENSION,
            CATALOGS_EXTENSION,
            CATALOG_TRANSACTION_EXTENSION,
        },
        connect_to_database=False,
    )
    return TestClient(app, raise_server_exceptions=False)


def test_write_without_the_scope_is_forbidden(
    write_client: TestClient, private_key
) -> None:
    response = write_client.post(
        "/collections", json={}, headers=_token(private_key, scope="openid email")
    )
    assert response.status_code == 403
    assert "stac:collection:create" in response.json()["detail"]


def test_write_with_the_scope_passes_auth(
    write_client: TestClient, private_key
) -> None:
    response = write_client.post(
        "/collections",
        json={},
        headers=_token(private_key, scope="openid stac:collection:create"),
    )
    assert response.status_code not in (401, 403)


@pytest.mark.usefixtures("oidc_env")
def test_swagger_preselects_the_write_scopes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAAP_AUTH_SWAGGER_CLIENT_ID", "maap-stac-browser")
    app = create_app(enabled_extensions=set(), connect_to_database=False)
    expected = {scope for rules in WRITE_ENDPOINTS.values() for _, scope in rules}
    assert set(app.swagger_ui_init_oauth["scopes"].split()) == expected


def test_basic_auth_is_not_accepted_for_writes(write_client: TestClient) -> None:
    response = write_client.post(
        "/collections", json={}, headers={"Authorization": "Basic fakebasicstring"}
    )
    assert response.status_code == 401
