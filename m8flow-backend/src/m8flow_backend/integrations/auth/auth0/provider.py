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
from m8flow_backend.integrations.auth.oidc.settings import IssuerConfig


class Auth0Provider(OidcProvider):
    def __init__(self, settings: Auth0Settings, directory: Auth0Directory | None = None) -> None:
        super().__init__(settings.oidc)
        self._auth0 = settings
        self._directory = directory or (Auth0Directory(settings) if settings.has_management_api else None)

    @property
    def auth0_settings(self) -> Auth0Settings:
        return self._auth0

    # --- claims ------------------------------------------------------------

    def extend_claims(self, base: VerifiedClaims, payload: dict[str, Any], config: IssuerConfig) -> VerifiedClaims:
        """The m8flow Action always adds the contract claim, so it is read
        under Auth0's namespace whatever ``M8FLOW_AUTH_CONTRACT_CLAIMS`` says."""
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
                if m.tenant_ref.shares_identifier_with(active)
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

    def tenant_authorize_params(self, tenant_ref: TenantRef | None) -> dict[str, str] | None:
        """``organization=<org_id>``: a token issued for ``tenant_ref``'s organization."""
        if tenant_ref is None:
            return None
        if self._directory is None and (tenant_ref.id or "").startswith("org_"):
            # Without the Management API, a tenant whose token named no m8flow
            # tenant id is known by its Auth0 organization id already.
            return {"organization": tenant_ref.id}
        return {"organization": self._require_directory().organization_id(tenant_ref)}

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

