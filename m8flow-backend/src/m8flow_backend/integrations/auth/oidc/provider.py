"""``OidcProvider``: any OpenID Connect / OAuth 2.0 identity provider,
configured by environment variables only (``M8FLOW_AUTH_PROVIDER=oidc``).

It implements authentication only:
- login, code exchange, refresh and logout through the shared engine;
- access-token validation by JWT rules or RFC 7662 introspection;
- claims through a declarative ``ClaimMapping``.

It has no directory or admin API, so every admin capability is declined
(``CapabilityNotSupported``). Memberships come from the token, and a tenant
switch is cookie-only (``SwitchMode.COOKIE_ONLY``).

This module must not import anything from ``integrations.auth.keycloak``
(enforced by an architecture test).
"""
from __future__ import annotations

from typing import Any

import jwt

from m8flow_backend.integrations.auth.base.errors import TokenInvalid, UserNotFound
from m8flow_backend.integrations.auth.base.models import (
    IssuerRef,
    Membership,
    SwitchMode,
    TenantRef,
    TrustDomain,
    User,
    VerifiedClaims,
)
from m8flow_backend.integrations.auth.base.oidc import OidcAuthProvider
from m8flow_backend.integrations.auth.core.contract import apply_contract_claim, contract_claims_enabled
from m8flow_backend.integrations.auth.oidc.client import GenericOidcClient
from m8flow_backend.integrations.auth.oidc.settings import IssuerConfig, OidcSettings


class OidcProvider(OidcAuthProvider):
    def __init__(self, settings: OidcSettings) -> None:
        self._settings = settings
        self._client = GenericOidcClient(settings)
        super().__init__(self._client)

    @property
    def settings(self) -> OidcSettings:
        return self._settings

    # --- verification --------------------------------------------------------

    def verify_token(self, token: str) -> VerifiedClaims:
        config = self._introspection_issuer_for(token)
        if config is None:
            return super().verify_token(token)
        return self.claims_from_payload(self._client.introspect(token, config))

    def _introspection_issuer_for(self, token: str) -> IssuerConfig | None:
        """The issuer to introspect ``token`` with, or ``None`` to validate it
        locally as a JWT. A JWS is routed by its (unverified) ``iss``; an
        opaque token goes to the first issuer configured for introspection."""
        if not isinstance(token, str) or not token:
            raise TokenInvalid("Token is malformed")
        if token.count(".") == 2:
            try:
                # Routing only, as in the engine: nothing is trusted from this peek.
                # nosemgrep: python.jwt.security.unverified-jwt-decode.unverified-jwt-decode
                unverified = jwt.decode(token, options={"verify_signature": False, "verify_exp": False})
            except jwt.PyJWTError:
                unverified = None
            if isinstance(unverified, dict):
                config = self._settings.resolve(unverified.get("iss"))
                return config if config is not None and config.token_validation == "introspection" else None
        config = next((c for c in self._settings.issuers if c.token_validation == "introspection"), None)
        if config is None:
            raise TokenInvalid("Token is malformed")
        return config

    def map_claims(self, payload: dict[str, Any]) -> VerifiedClaims:
        """Resolve the issuer, apply the ``ClaimMapping``, then the adapter's
        own step (``extend_claims``). A provider built on this one overrides
        ``extend_claims`` only."""
        config = self._settings.resolve(payload.get("iss"))
        if config is None:
            raise ValueError("Token issuer is not a configured OIDC issuer")
        claims = self._settings.claims.to_verified_claims(
            payload, issuer_key=config.key, trust_domain=config.trust_domain
        )
        return self.extend_claims(claims, payload, config)

    def extend_claims(self, claims: VerifiedClaims, payload: dict[str, Any], config: IssuerConfig) -> VerifiedClaims:
        """The adapter's step on top of the ``ClaimMapping`` result. Default:
        the m8flow contract claim, when ``M8FLOW_AUTH_CONTRACT_CLAIMS`` is on."""
        if contract_claims_enabled():
            tenant_roles = {role for m in claims.memberships for role in m.roles}
            claims = apply_contract_claim(
                claims,
                payload,
                trust_domain=config.trust_domain,
                issuer_key=config.key,
                top_level_roles=[role for role in claims.roles if role not in tenant_roles],
            )
        return claims

    # --- topology facts ------------------------------------------------------

    @property
    def switch_mode(self) -> SwitchMode:
        return SwitchMode.COOKIE_ONLY

    def trust_domain(self, claims: VerifiedClaims) -> TrustDomain:
        if claims.trust_domain is not None:
            return TrustDomain(claims.trust_domain)
        config = self._settings.resolve(claims.issuer)
        return config.trust_domain if config is not None else TrustDomain.SHARED

    def default_issuer(self) -> IssuerRef:
        return IssuerRef(value=self._settings.default_issuer.key)

    def known_issuers(self) -> tuple[IssuerRef, ...]:
        return tuple(IssuerRef(value=config.key) for config in self._settings.issuers)

    def platform_issuer(self) -> IssuerRef | None:
        config = next((c for c in self._settings.issuers if c.trust_domain is TrustDomain.PLATFORM), None)
        return None if config is None else IssuerRef(value=config.key)

    def default_tenant_ref(self) -> TenantRef:
        return self._settings.default_tenant

    def default_issuer_claim(self) -> str:
        return self._settings.default_issuer.issuer

    # --- no directory: the token is the only source -----------------------------

    def get_user(self, *, username: str, issuer: IssuerRef) -> User:
        raise UserNotFound(f"User {username!r} cannot be looked up: the oidc provider has no directory")

    def search_users(self, *, query: str, issuer: IssuerRef, limit: int = 50, offset: int = 0) -> list[User]:
        return []

    def list_memberships(self, *, username: str) -> list[Membership]:
        return []
