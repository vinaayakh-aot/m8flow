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
- **Platform sign-in in the same tenant** (``M8FLOW_AUTH0_PLATFORM_ORGANIZATION``).
  The platform issuer key (``master``) is an alias of the default issuer for
  every request to Auth0; its sign-in adds ``organization=<platform org>``.
  A verified token issued for that organization is a platform session: trust
  domain ``PLATFORM``, its own issuer identity (so platform administrators get
  their own local users, as with Keycloak's ``master`` realm), and no tenant.
  A token for any other organization never is, whatever roles it carries.
  (Without the setting, a second Auth0 tenant can be the platform issuer
  through ``M8FLOW_OIDC_PLATFORM_ISSUER``.)
"""
from __future__ import annotations

from dataclasses import replace
from typing import Any

from m8flow_backend.integrations.auth.auth0.directory import Auth0Directory
from m8flow_backend.integrations.auth.auth0.settings import PERMISSION_PREFIX, Auth0Settings
from m8flow_backend.integrations.auth.base.capabilities import SupportsDirectoryAdmin
from m8flow_backend.integrations.auth.base.errors import CapabilityNotSupported, TenantNotFound
from m8flow_backend.integrations.auth.base.models import (
    IssuerRef,
    Membership,
    SwitchMode,
    TenantRef,
    TokenSet,
    TrustDomain,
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

    # --- platform sign-in through an organization of this tenant ------------

    @property
    def _platform_organization(self) -> str:
        return self._auth0.platform_organization

    def _is_platform_alias(self, issuer: IssuerRef) -> bool:
        return bool(self._platform_organization) and issuer.value == self._auth0.platform_key

    def _transport(self, issuer: IssuerRef) -> IssuerRef:
        """The issuer Auth0 requests go to: the platform alias is the
        default issuer (same tenant, same application)."""
        return self.default_issuer() if self._is_platform_alias(issuer) else issuer

    def _platform_issuer_identity(self) -> str:
        """The ``issuer`` of a platform session's claims. Distinct from the
        tenant sessions' issuer URL so local users are separate, as with
        Keycloak's ``master`` realm."""
        return f"{self.default_issuer_claim().rstrip('/')}/#{self._auth0.platform_key}"

    def known_issuers(self) -> tuple[IssuerRef, ...]:
        issuers = super().known_issuers()
        if self._platform_organization:
            issuers = (*issuers, IssuerRef(value=self._auth0.platform_key))
        return issuers

    def platform_issuer(self) -> IssuerRef | None:
        if self._platform_organization:
            return IssuerRef(value=self._auth0.platform_key)
        return super().platform_issuer()

    @property
    def platform_login_on_idp_page(self) -> bool:
        """Auth0's login page shows the platform-admin link (a page template
        the bootstrap script set; ``M8FLOW_AUTH0_LOGIN_PAGE_PLATFORM_LINK``)."""
        return self._auth0.login_page_platform_link

    def trust_domain(self, claims: VerifiedClaims) -> TrustDomain:
        if self._platform_organization and claims.issuer == self._platform_issuer_identity():
            return TrustDomain.PLATFORM
        return super().trust_domain(claims)

    def build_login_url(
        self,
        *,
        redirect_uri: str,
        state: str,
        issuer: IssuerRef,
        nonce: str | None = None,
        prompt: str | None = None,
        code_challenge: str | None = None,
    ) -> str:
        if not self._is_platform_alias(issuer):
            return super().build_login_url(
                redirect_uri=redirect_uri, state=state, issuer=issuer, nonce=nonce, prompt=prompt,
                code_challenge=code_challenge,
            )
        return self._oidc.build_authorization_url(
            realm=self.default_issuer().value,
            redirect_uri=redirect_uri,
            state=state,
            prompt=prompt,
            nonce=nonce,
            code_challenge=code_challenge,
            extra_params={"organization": self._platform_organization},
        )

    def build_tenant_login_url(
        self,
        *,
        redirect_uri: str,
        state: str,
        issuer: IssuerRef,
        tenant_ref: TenantRef,
        nonce: str | None = None,
        code_challenge: str | None = None,
    ) -> str:
        return super().build_tenant_login_url(
            redirect_uri=redirect_uri, state=state, issuer=self._transport(issuer), tenant_ref=tenant_ref,
            nonce=nonce, code_challenge=code_challenge,
        )

    def exchange_code(
        self,
        *,
        code: str,
        redirect_uri: str,
        issuer: IssuerRef,
        code_verifier: str | None = None,
        nonce: str | None = None,
        callback_issuer: str | None = None,
    ) -> TokenSet:
        return super().exchange_code(
            code=code, redirect_uri=redirect_uri, issuer=self._transport(issuer), code_verifier=code_verifier,
            nonce=nonce, callback_issuer=callback_issuer,
        )

    def refresh(self, *, refresh_token: str, issuer: IssuerRef) -> TokenSet:
        return super().refresh(refresh_token=refresh_token, issuer=self._transport(issuer))

    def revoke_refresh_token(self, *, refresh_token: str, issuer: IssuerRef) -> bool:
        return super().revoke_refresh_token(refresh_token=refresh_token, issuer=self._transport(issuer))

    def build_logout_url(
        self,
        *,
        issuer: IssuerRef,
        redirect_uri: str | None = None,
        id_token_hint: str | None = None,
    ) -> str:
        return super().build_logout_url(
            issuer=self._transport(issuer), redirect_uri=redirect_uri, id_token_hint=id_token_hint
        )

    def authorization_endpoint_url(self, issuer: IssuerRef) -> str:
        return super().authorization_endpoint_url(self._transport(issuer))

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

        if (
            self._platform_organization
            and config.trust_domain is not TrustDomain.PLATFORM
            and _text(payload.get("org_id")) == self._platform_organization
        ):
            # A verified token Auth0 issued for the platform organization:
            # Auth0 only issues one to a member of it, with the permissions
            # of their roles there.
            return replace(
                base,
                issuer=self._platform_issuer_identity(),
                issuer_key=self._auth0.platform_key,
                trust_domain=TrustDomain.PLATFORM,
                username=username,
                email=email,
                roles=platform_roles,
                memberships=[],
                active_tenant_ref=None,
                memberships_complete=True,
            )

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
        if self._platform_organization and self._platform_organization in {tenant_ref.id, tenant_ref.alias}:
            raise TenantNotFound("The platform organization is not an m8flow tenant")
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

