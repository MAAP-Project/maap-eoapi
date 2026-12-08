"""Use stac-auth-proxy (OIDC / Keycloak) on the STAC API"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from stac_auth_proxy import configure_app
from starlette.middleware.cors import CORSMiddleware

from eoapi.stac.settings import OidcAuthSettings

if TYPE_CHECKING:
    from fastapi import FastAPI
    from stac_fastapi.pgstac.config import Settings

HEALTH_CHECK_PATH = r"^/_mgmt/ping$"
LANDING_PAGE_PATH = r"^/$"

# stac-auth-proxy requires an upstream URL, but it only forwards requests to it
# when run as a gateway. The proxy turns on its link-rewriting
# middleware (ProcessLinksMiddleware) when the upstream path is not "/" or when a
# root_path is passed to configure_app. If the API is ever served under a prefix,
# then we should pass root_path to configure_app below as well. See
# https://developmentseed.org/stac-auth-proxy/architecture/middleware-stack/
NON_PROXY_UPSTREAM_URL = "http://localhost"

WRITE_ENDPOINTS: dict[str, list[tuple[str, str]]] = {
    r"^/collections$": [("POST", "stac:collection:create")],
    r"^/collections/([^/]+)$": [
        ("PUT", "stac:collection:update"),
        ("PATCH", "stac:collection:update"),
        ("DELETE", "stac:collection:delete"),
    ],
    r"^/catalogs$": [("POST", "stac:catalog:create")],
    r"^/catalogs/([^/]+)$": [
        ("PUT", "stac:catalog:update"),
        ("DELETE", "stac:catalog:delete"),
    ],
    r"^/catalogs/([^/]+)/catalogs$": [("POST", "stac:catalog:create")],
    # DELETE here only unlinks the child from its parent (it rewrites the child's
    # parent_ids), so it needs the update scope, not the delete scope
    r"^/catalogs/([^/]+)/catalogs/([^/]+)$": [("DELETE", "stac:catalog:update")],
    r"^/catalogs/([^/]+)/collections$": [("POST", "stac:collection:create")],
    r"^/catalogs/([^/]+)/collections/([^/]+)$": [
        ("PUT", "stac:collection:update"),
        # Unlinks the collection from the catalog so the collection is not deleted.
        ("DELETE", "stac:catalog:update"),
    ],
}


WRITE_SCOPES: list[str] = sorted(
    {scope for rules in WRITE_ENDPOINTS.values() for _, scope in rules}
)


def oidc_auth_enabled() -> bool:
    """Checks whether OIDC auth (stac-auth-proxy) is configured"""
    return bool(OidcAuthSettings().oidc_discovery_url)


def configure_oidc_auth(app: FastAPI, api_settings: Settings) -> FastAPI:
    """Requires a valid OIDC bearer token on every route when auth is enabled.

    It uses ``default_public=False`` so reads are protected as well: conformance,
    collections and catalogs need a token. Only the landing page (``/``), the
    ``/_mgmt/ping`` health check and the OpenAPI spec and docs pages (``/api``,
    ``/api.html``) are public. Write routes additionally require the scopes in
    ``WRITE_ENDPOINTS``.
    """
    settings = OidcAuthSettings()
    if not settings.oidc_discovery_url:
        return app

    public_endpoints = {
        HEALTH_CHECK_PATH: ["GET"],
        LANDING_PAGE_PATH: ["GET"],
        rf"^{re.escape(api_settings.openapi_url)}$": ["GET"],
        rf"^{re.escape(api_settings.docs_url)}$": ["GET"],
    }
    if app.swagger_ui_oauth2_redirect_url:
        public_endpoints[rf"^{re.escape(app.swagger_ui_oauth2_redirect_url)}$"] = [
            "GET"
        ]

    configure_app(
        app,
        upstream_url=NON_PROXY_UPSTREAM_URL,
        oidc_discovery_url=settings.oidc_discovery_url,
        allowed_jwt_audiences=settings.allowed_jwt_audiences,
        default_public=False,
        public_endpoints=public_endpoints,
        private_endpoints=WRITE_ENDPOINTS,
        openapi_spec_endpoint=api_settings.openapi_url,
        swagger_ui_endpoint=api_settings.docs_url,
        enable_compression=True,
        proxy_options=True,
    )

    if settings.swagger_client_id:
        app.swagger_ui_init_oauth = {
            "clientId": settings.swagger_client_id,
            "usePkceWithAuthorizationCodeGrant": True,
            # this preselects the write scopes so you don't have to tick them one by
            # one, and Keycloak will only grant them to users who hold the writer role
            "scopes": " ".join(WRITE_SCOPES),
        }

    allow_headers = list(dict.fromkeys([*api_settings.cors_headers, "Authorization"]))
    app.add_middleware(
        CORSMiddleware,
        allow_origins=api_settings.cors_origins,
        allow_origin_regex=api_settings.cors_origin_regex,
        allow_methods=api_settings.cors_methods,
        allow_credentials=api_settings.cors_credentials,
        allow_headers=allow_headers,
    )
    return app
