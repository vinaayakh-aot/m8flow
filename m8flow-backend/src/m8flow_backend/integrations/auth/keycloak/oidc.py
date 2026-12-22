"""Keycloak's ``IssuerPolicy`` factory on top of ``base/oidc.py``'s engine.

Discovery/JWKS loading, signature checks and the token-endpoint grants all
live in ``base.oidc.OidcClient``. What is Keycloak-specific is data here:
realm URL templating, the public/internal Docker base split, and Keycloak's
own issuer and audience rules. Every value is read live from
``keycloak/settings.py`` so ``configure()``/``reset_keycloak_settings()``
between tests are picked up.
"""
from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

# Kept importable (not used directly below) so existing tests that
# monkeypatch "keycloak.oidc.requests.post" keep resolving: `requests` is one
# process-wide module object, so patching .post here patches the engine's call.
import requests  # noqa: F401

from m8flow_backend.integrations.auth.base.oidc import IssuerPolicy, OidcClient
from m8flow_backend.integrations.auth.keycloak.settings import (
    keycloak_public_issuer_base,
    keycloak_url,
    login_hardening_enabled,
    master_client_secret,
    spoke_client_id,
    spoke_client_secret,
    strict_issuers,
    trusted_realm_names,
)


def _client_secret_post(endpoint: str) -> tuple[dict[str, str], dict[str, str]]:
    del endpoint
    # Prefer the spoke secret when set; otherwise the master secret resolved
    # by KeycloakSettings (required outside unit-testing; no committed fallback).
    from m8flow_backend.startup.env_var_mapper import is_unit_testing_environment

    secret = (spoke_client_secret() or master_client_secret()).strip()
    if not secret and not is_unit_testing_environment():
        raise RuntimeError(
            "OIDC client_secret is not configured. Set "
            "M8FLOW_KEYCLOAK_SPOKE_CLIENT_SECRET or M8FLOW_KEYCLOAK_MASTER_CLIENT_SECRET."
        )
    return {"client_id": spoke_client_id(), "client_secret": secret}, {}


def _internalize_url(url: str) -> str:
    public = keycloak_public_issuer_base().rstrip("/")
    internal = keycloak_url().rstrip("/")
    if public and url.startswith(public):
        return internal + url[len(public):]
    return url


class _KeycloakOidcClient(OidcClient):
    untrusted_issuer_message = "Token issuer is not a configured Keycloak realm"

    def policy(self, key: str) -> IssuerPolicy:
        realm = str(key).strip()
        public = keycloak_public_issuer_base()
        internal = keycloak_url()
        return IssuerPolicy(
            key=key,
            client_id=spoke_client_id(),
            authorization_endpoint=f"{public}/realms/{realm}/protocol/openid-connect/auth" if realm else "",
            token_endpoint=f"{internal}/realms/{realm}/protocol/openid-connect/token",
            end_session_endpoint=f"{public}/realms/{realm}/protocol/openid-connect/logout",
            discovery_url=f"{internal.rstrip('/')}/realms/{key}/.well-known/openid-configuration",
            revocation_endpoint=f"{internal}/realms/{realm}/protocol/openid-connect/revoke",
            userinfo_endpoint=f"{internal}/realms/{realm}/protocol/openid-connect/userinfo",
            # Hardened logout names the client, so the IdP can end the session
            # (and honour post_logout_redirect_uri) without an id_token_hint.
            logout_params={"client_id": spoke_client_id()} if login_hardening_enabled() else {},
            client_auth=_client_secret_post,
            internal_url=_internalize_url,
        )

    @staticmethod
    def realm_from_issuer(issuer: str) -> str | None:
        parsed = urlparse(issuer)
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) >= 2 and parts[0] == "realms":
            return parts[1]
        return None

    def issuer_key(self, issuer: str) -> str | None:
        realm = self.realm_from_issuer(issuer)
        if not realm:
            return None
        # Strict mode (opt-in) trusts only explicitly configured realms; the
        # legacy default trusts any realm on the configured Keycloak host.
        if strict_issuers() and realm not in trusted_realm_names():
            return None
        allowed = {
            f"{keycloak_public_issuer_base().rstrip('/')}/realms/{realm}",
            f"{keycloak_url().rstrip('/')}/realms/{realm}",
        }
        return realm if issuer.rstrip("/") in allowed else None

    def audience_is_allowed(self, payload: dict[str, Any]) -> bool:
        client_id = spoke_client_id()
        azp = payload.get("azp")
        aud = payload.get("aud")
        if azp == client_id:
            return True
        if isinstance(aud, str) and aud in {client_id, "account"}:
            return True
        if isinstance(aud, list) and (client_id in aud or "account" in aud):
            return True
        if aud is None and azp is None:
            return not strict_issuers()
        return False

    def build_authorization_url(self, *, realm: str, **kwargs: Any) -> str:
        if not realm or not str(realm).strip():
            raise ValueError("realm is required")
        return super().build_authorization_url(realm=realm, **kwargs)


#: Process-wide singleton: one JWKS cache shared by every call site.
oidc_client = _KeycloakOidcClient()

__all__ = ["oidc_client", "requests"]
