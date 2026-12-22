"""Declarative claim mapping for the generic OIDC provider.

A ``ClaimMapping`` says where a verified token (or an RFC 7662 introspection
response) keeps the username, email, roles, groups and tenant. It is data, so
supporting another IdP's claim names is configuration, not code.

Presets (``M8FLOW_OIDC_CLAIM_PRESET``) cover the common IdPs; any field can
be overridden with an ``M8FLOW_OIDC_*_CLAIM(S)`` variable. Paths are dotted
(``realm_access.roles``); a key that itself contains dots (Auth0 namespaced
claims such as ``https://example.com/roles``) is matched whole first.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from m8flow_backend.integrations.auth.base.models import Membership, TenantRef, TrustDomain, VerifiedClaims
from m8flow_backend.integrations.auth.base.roles import SUPER_ADMIN_ROLE


@dataclass(frozen=True)
class ClaimMapping:
    username_claims: tuple[str, ...] = ("preferred_username", "email", "sub")
    email_claim: str = "email"
    role_claims: tuple[str, ...] = ("roles",)
    group_claims: tuple[str, ...] = ("groups",)
    #: Where the tenant(s) live: a string (``org_id``), a list of strings or
    #: objects, or an object keyed by alias (Keycloak ``organization``).
    tenant_claim: str | None = None
    tenant_name_claim: str | None = None
    #: IdP role/group name -> m8flow neutral role name (``tenant-admin``, ...).
    role_map: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def preset(cls, name: str) -> ClaimMapping:
        try:
            return PRESETS[name.strip().lower()]
        except KeyError as exc:
            raise ValueError(f"Unknown oidc claim preset {name!r}; use one of {sorted(PRESETS)}") from exc

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> ClaimMapping:
        def get(name: str) -> str:
            return (env.get(name) or "").strip()

        mapping = cls.preset(get("M8FLOW_OIDC_CLAIM_PRESET") or "generic")
        overrides: dict[str, Any] = {}
        for env_name, attr in (
            ("M8FLOW_OIDC_USERNAME_CLAIMS", "username_claims"),
            ("M8FLOW_OIDC_ROLE_CLAIMS", "role_claims"),
            ("M8FLOW_OIDC_GROUP_CLAIMS", "group_claims"),
        ):
            if get(env_name):
                overrides[attr] = tuple(p.strip() for p in get(env_name).split(",") if p.strip())
        for env_name, attr in (
            ("M8FLOW_OIDC_EMAIL_CLAIM", "email_claim"),
            ("M8FLOW_OIDC_TENANT_CLAIM", "tenant_claim"),
            ("M8FLOW_OIDC_TENANT_NAME_CLAIM", "tenant_name_claim"),
        ):
            if get(env_name):
                overrides[attr] = get(env_name)
        if get("M8FLOW_OIDC_ROLE_MAP"):
            pairs = [p.split("=", 1) for p in get("M8FLOW_OIDC_ROLE_MAP").replace(";", ",").split(",") if "=" in p]
            overrides["role_map"] = {k.strip(): v.strip() for k, v in pairs if k.strip() and v.strip()}
        return replace(mapping, **overrides) if overrides else mapping

    # --- mapping ---------------------------------------------------------

    def to_verified_claims(
        self,
        payload: Mapping[str, Any],
        *,
        issuer_key: str,
        trust_domain: TrustDomain,
        default_tenant: TenantRef | None = None,
    ) -> VerifiedClaims:
        """Map a verified payload. Raises ``ValueError`` (the provider turns
        it into ``TokenInvalid``) when ``sub`` or ``iss`` is missing.

        A token that names no tenant (no ``tenant_claim`` configured, or the
        claim absent) belongs to ``default_tenant``, with the token's roles,
        unless it comes from the platform issuer."""
        subject = _string(payload.get("sub"))
        issuer = _string(payload.get("iss"))
        if not subject or not issuer:
            raise ValueError("Verified payload is missing sub or iss")

        roles = self._roles(payload)
        groups = _dedupe(_leaf(v) for path in self.group_claims for v in _strings(_lookup(payload, path)))
        memberships = self._memberships(payload)
        if not memberships and default_tenant is not None and trust_domain is not TrustDomain.PLATFORM:
            memberships = [Membership(tenant_ref=default_tenant)]
        active = memberships[0].tenant_ref if len(memberships) == 1 else None
        tenant_roles = [role for role in roles if role != SUPER_ADMIN_ROLE]
        if active is not None:
            # Unscoped roles/groups in a token belong to its single tenant. The
            # token is the only membership source (no directory), so it is
            # complete for that tenant.
            memberships = [
                replace(
                    memberships[0],
                    roles=_dedupe([*memberships[0].roles, *tenant_roles]),
                    groups=_dedupe([*memberships[0].groups, *groups]),
                    roles_complete=True,
                )
            ]
        # An email the IdP says is unverified (self-service sign-up) is never
        # used, neither as the email nor as the username.
        unverified_email = payload.get("email_verified") is False
        username_claims = tuple(p for p in self.username_claims if not (unverified_email and p == self.email_claim))
        return VerifiedClaims(
            subject=subject,
            issuer=issuer,
            username=self._first_string(payload, username_claims),
            email=None if unverified_email else _string(_lookup(payload, self.email_claim)),
            roles=roles,
            memberships=memberships,
            active_tenant_ref=active,
            jwt_claims=dict(payload),
            issuer_key=issuer_key,
            trust_domain=trust_domain,
            memberships_complete=True,
        )

    def _roles(self, payload: Mapping[str, Any]) -> list[str]:
        raw = [_leaf(v) for path in (*self.role_claims, *self.group_claims) for v in _strings(_lookup(payload, path))]
        return _dedupe(self.role_map.get(name, name) for name in raw if name)

    def _memberships(self, payload: Mapping[str, Any]) -> list[Membership]:
        if not self.tenant_claim:
            return []
        claim = _lookup(payload, self.tenant_claim)
        name = _string(_lookup(payload, self.tenant_name_claim)) if self.tenant_name_claim else None
        refs: list[TenantRef] = []
        if isinstance(claim, str) and claim.strip():
            refs.append(TenantRef(id=claim.strip(), alias=claim.strip(), name=name))
        elif isinstance(claim, list):
            for item in claim:
                if isinstance(item, str) and item.strip():
                    refs.append(TenantRef(id=item.strip(), alias=item.strip()))
                elif isinstance(item, Mapping):
                    ref = _ref_from_object(item, alias=None)
                    if ref is not None:
                        refs.append(ref)
        elif isinstance(claim, Mapping):
            for alias, details in claim.items():
                if isinstance(alias, str) and alias.strip():
                    ref = _ref_from_object(details if isinstance(details, Mapping) else {}, alias=alias.strip())
                    if ref is not None:
                        refs.append(ref)
        return [Membership(tenant_ref=ref) for ref in refs]

    @staticmethod
    def _first_string(payload: Mapping[str, Any], paths: tuple[str, ...]) -> str | None:
        for path in paths:
            value = _string(_lookup(payload, path))
            if value:
                return value
        return None


def _lookup(payload: Mapping[str, Any], path: str | None) -> Any:
    if not path:
        return None
    if path in payload:
        return payload[path]
    current: Any = payload
    for part in path.split("."):
        if not isinstance(current, Mapping) or part not in current:
            return None
        current = current[part]
    return current


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, str)]
    return []


def _string(value: Any) -> str | None:
    return (value.strip() or None) if isinstance(value, str) else None


def _leaf(value: str) -> str:
    return value.strip().strip("/").split("/")[-1].strip()


def _dedupe(values) -> list[str]:
    return list(dict.fromkeys(v for v in values if v))


def _ref_from_object(item: Mapping[str, Any], *, alias: str | None) -> TenantRef | None:
    tenant_id = _string(item.get("id"))
    alias = alias or _string(item.get("alias")) or tenant_id
    if not alias and not tenant_id:
        return None
    return TenantRef(id=tenant_id or alias, alias=alias, name=_string(item.get("name")))


#: Built-in presets. Provider-specific notes (from each IdP's public docs):
#: - auth0: organization tokens carry ``org_id``/``org_name``; roles need an
#:   Action that adds a (namespaced) claim -- set M8FLOW_OIDC_ROLE_CLAIMS to it.
#: - entra: ``roles`` holds app roles, ``tid`` the directory (tenant) id;
#:   ``preferred_username`` is mutable, so the user row is keyed on ``sub``.
#: - okta: custom authorization servers emit ``groups`` when configured.
#: - google: ``hd`` is the Workspace domain; Google access tokens are opaque,
#:   so pair this preset with token_validation=introspection or a JWT API.
PRESETS: dict[str, ClaimMapping] = {
    "generic": ClaimMapping(),
    "keycloak": ClaimMapping(
        username_claims=("preferred_username", "username"),
        role_claims=("roles", "realm_access.roles"),
        group_claims=("groups",),
        tenant_claim="organization",
    ),
    "auth0": ClaimMapping(
        username_claims=("preferred_username", "nickname", "email", "sub"),
        role_claims=("roles", "permissions"),
        group_claims=(),
        tenant_claim="org_id",
        tenant_name_claim="org_name",
    ),
    "entra": ClaimMapping(
        username_claims=("preferred_username", "upn", "email", "sub"),
        role_claims=("roles",),
        group_claims=("groups",),
        tenant_claim="tid",
    ),
    "okta": ClaimMapping(
        username_claims=("preferred_username", "sub"),
        role_claims=("roles",),
        group_claims=("groups",),
    ),
    "google": ClaimMapping(
        username_claims=("email", "sub"),
        role_claims=(),
        group_claims=(),
        tenant_claim="hd",
    ),
}
