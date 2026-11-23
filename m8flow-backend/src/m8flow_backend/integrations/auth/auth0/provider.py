"""``Auth0Provider``: Auth0 with Organizations as m8flow tenants
(``M8FLOW_AUTH_PROVIDER=auth0``).

Sign-in, token checks, refresh and logout are the generic ``oidc`` provider's.
On top of that:

- **Claims.** The m8flow post-login Action (``auth0/action/post-login.js``)
  adds the m8flow contract claim (``https://m8flow.io/claims``: the active
  organization as the tenant, with its lane groups) and a user claim
  (``https://m8flow.io/user``: username, email, email_verified). Roles come
  from the access token's ``permissions`` (``m8flow:<role>``), which Auth0
  fills from the user's roles in the organization they signed in to.
- **Directory.** With Management API credentials, the provider lists
  memberships and supports user, tenant, group and role administration
  (``auth0/directory.py``). Without them it degrades to the ``oidc``
  provider's token-only behaviour.
- **Tenant switch.** An Auth0 token is bound to one organization, so a switch
  is a new authorize request with ``organization=<org_id>``
  (``SwitchMode.REAUTHORIZE``), silent while the Auth0 session is alive.
"""
from __future__ import annotations

from dataclasses import replace
from typing import Any
from urllib.parse import urlencode

from m8flow_backend.integrations.auth.auth0.directory import Auth0Directory
from m8flow_backend.integrations.auth.auth0.settings import PERMISSION_PREFIX, Auth0Settings
from m8flow_backend.integrations.auth.base.capabilities import SupportsDirectoryAdmin
from m8flow_backend.integrations.auth.base.errors import CapabilityNotSupported
from m8flow_backend.integrations.auth.base.models import (
    IssuerRef,
    Membership,
    SwitchMode,
    TenantRef,
    User,
    VerifiedClaims,
)
from m8flow_backend.integrations.auth.base.roles import SUPER_ADMIN_ROLE, VALID_TENANT_ROLE_NAMES
from m8flow_backend.integrations.auth.core.contract import parse_contract_claim
from m8flow_backend.integrations.auth.oidc.provider import OidcProvider


class Auth0Provider(OidcProvider):
    def __init__(self, settings: Auth0Settings, directory: Auth0Directory | None = None) -> None:
        super().__init__(settings.oidc)
        self._auth0 = settings
        self._directory = directory or (Auth0Directory(settings) if settings.has_management_api else None)

    @property
    def auth0_settings(self) -> Auth0Settings:
        return self._auth0

    # --- claims ------------------------------------------------------------

    def map_claims(self, payload: dict[str, Any]) -> VerifiedClaims:
        config = self.settings.resolve(payload.get("iss"))
        if config is None:
            raise ValueError("Token issuer is not a configured OIDC issuer")
        base = self.settings.claims.to_verified_claims(payload, issuer_key=config.key, trust_domain=config.trust_domain)

        user = payload.get(self._auth0.user_claim_key)
        user = user if isinstance(user, dict) else {}
        username = _text(user.get("username")) or base.username
        email = _text(user.get("email")) or base.email

        granted = _permission_roles(payload.get("permissions"))
        tenant_roles = [role for role in granted if role in VALID_TENANT_ROLE_NAMES]
        platform_roles = [role for role in granted if role == SUPER_ADMIN_ROLE]

        contract = parse_contract_claim(
            payload,
            trust_domain=config.trust_domain,
            issuer_key=config.key,
            claim_key=self._auth0.contract_claim_key,
        )
        if contract is not None:
            active = contract.active_tenant_ref
            memberships = list(contract.memberships)
        else:
            org_id = _text(payload.get("org_id"))
            active = TenantRef(id=org_id, alias=_text(payload.get("org_name")) or org_id) if org_id else None
            memberships = [Membership(tenant_ref=active)] if active else []
        if active is not None:
            # Auth0 fills ``permissions`` from the roles the user holds in the
            # organization the token was issued for, so they are that
            # tenant's complete roles.
            memberships = [
                replace(m, roles=list(dict.fromkeys([*m.roles, *tenant_roles])), roles_complete=True)
                if _same_tenant(m.tenant_ref, active)
                else m
                for m in memberships
            ] or [Membership(tenant_ref=active, roles=tenant_roles, roles_complete=True)]
        return replace(
            base,
            username=username,
            email=email,
            roles=list(dict.fromkeys([*tenant_roles, *platform_roles])) if active is not None else platform_roles,
            memberships=memberships,
            active_tenant_ref=active,
            memberships_complete=False,
        )

    # --- topology ----------------------------------------------------------

    @property
    def switch_mode(self) -> SwitchMode:
        return SwitchMode.REAUTHORIZE

    def build_tenant_login_url(self, *, redirect_uri: str, state: str, issuer: IssuerRef, tenant_ref: TenantRef) -> str:
        """An authorize URL that issues a token for ``tenant_ref``'s organization."""
        organization = self._require_directory().organization_id(tenant_ref)
        url = self.build_login_url(redirect_uri=redirect_uri, state=state, issuer=issuer)
        return f"{url}&{urlencode({'organization': organization})}"

    # --- directory -----------------------------------------------------------

    def _require_directory(self) -> Auth0Directory:
        if self._directory is None:
            raise CapabilityNotSupported(
                "Auth0 Management API is not configured (set M8FLOW_AUTH0_MGMT_CLIENT_ID and _SECRET)"
            )
        return self._directory

    def get_user(self, *, username: str, issuer: IssuerRef) -> User:
        if self._directory is None:
            return super().get_user(username=username, issuer=issuer)
        return self._directory.get_user(username=username)

    def search_users(self, *, query: str, issuer: IssuerRef, limit: int = 50, offset: int = 0) -> list[User]:
        if self._directory is None:
            return []
        return self._directory.search_users(query=query, limit=limit, offset=offset)

    def list_memberships(self, *, username: str) -> list[Membership]:
        if self._directory is None:
            return []
        return self._directory.list_memberships(username=username)

    @property
    def user_admin(self) -> SupportsDirectoryAdmin:
        return self._require_directory()

    @property
    def tenant_admin(self) -> SupportsDirectoryAdmin:
        return self._require_directory()

    @property
    def group_admin(self) -> SupportsDirectoryAdmin:
        return self._require_directory()

    @property
    def role_admin(self) -> SupportsDirectoryAdmin:
        return self._require_directory()

    @property
    def directory_admin(self) -> SupportsDirectoryAdmin:
        return self._require_directory()


def _text(value: Any) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def _permission_roles(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return list(
        dict.fromkeys(
            item[len(PERMISSION_PREFIX):]
            for item in value
            if isinstance(item, str) and item.startswith(PERMISSION_PREFIX)
        )
    )


def _same_tenant(a: TenantRef, b: TenantRef) -> bool:
    return bool({v for v in (a.id, a.alias) if v} & {v for v in (b.id, b.alias) if v})
