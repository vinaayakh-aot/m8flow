"""Abstract ``AuthProvider``: session/verify + directory read, plus typed capability accessors.

``ABC`` with ``@abstractmethod`` on every method every provider needs, so a
half-built provider fails at construction, not at first call. Members that
only some providers need (one switch mode's hooks, platform-issuer facts,
admin capabilities) are concrete with a safe default instead.
"""
from __future__ import annotations

from abc import ABC, abstractmethod

from m8flow_backend.integrations.auth.base.capabilities import (
    SupportsDirectoryAdmin,
    SupportsGroupAdmin,
    SupportsProvisioning,
    SupportsRoleAdmin,
    SupportsTenantAdmin,
    SupportsUserAdmin,
)
from m8flow_backend.integrations.auth.base.errors import CapabilityNotSupported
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


class AuthProvider(ABC):
    """Provider-agnostic auth seam. The backend never sees a vendor vocabulary here."""

    @abstractmethod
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
        """The authorize URL for a sign-in. ``nonce`` and ``code_challenge``
        (PKCE S256) are sent only when the host passes them; see
        ``login_hardening``."""
        raise NotImplementedError

    @abstractmethod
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
        """Exchange an authorization code. With ``nonce``, the ID token must
        be present and valid for it; with ``callback_issuer`` (RFC 9207
        ``iss``), it must name ``issuer``. The host passes these only when
        ``login_hardening`` is on."""
        raise NotImplementedError

    @property
    def login_hardening(self) -> bool:
        """Whether the host signs users in with PKCE, a nonce, ID-token
        validation, a signed login transaction and the RFC 9207 ``iss``
        check. Concrete default: ``False`` (the original flow)."""
        return False

    def revoke_refresh_token(self, *, refresh_token: str, issuer: IssuerRef) -> bool:
        """RFC 7009 revocation at logout. ``False`` when unsupported or
        failed; never raises. Concrete default: unsupported."""
        del refresh_token, issuer
        return False

    def may_provision_tenant(self, claims: VerifiedClaims, tenant_ref: TenantRef) -> bool:
        """Whether m8flow may create the local tenant row for ``tenant_ref``,
        named by the verified ``claims``, on first use. Concrete default:
        ``False`` (tenants are created through administration only)."""
        del claims, tenant_ref
        return False

    @abstractmethod
    def refresh(self, *, refresh_token: str, issuer: IssuerRef) -> TokenSet:
        raise NotImplementedError

    @abstractmethod
    def build_logout_url(
        self,
        *,
        issuer: IssuerRef,
        redirect_uri: str | None = None,
        id_token_hint: str | None = None,
    ) -> str:
        raise NotImplementedError

    @abstractmethod
    def verify_token(self, token: str) -> VerifiedClaims:
        raise NotImplementedError

    @abstractmethod
    def get_user(self, *, username: str, issuer: IssuerRef) -> User:
        raise NotImplementedError

    @abstractmethod
    def search_users(
        self,
        *,
        query: str,
        issuer: IssuerRef,
        limit: int = 50,
        offset: int = 0,
    ) -> list[User]:
        raise NotImplementedError

    @abstractmethod
    def list_memberships(self, *, username: str) -> list[Membership]:
        """Every tenant membership the directory knows for ``username``:
        ``[]`` for an unknown user or a provider without a directory. Raise
        ``ProviderUnavailable`` when the directory can't be reached."""
        raise NotImplementedError

    def membership_cache_scope(self, issuer: str | None) -> str | None:
        """The directory a username belongs to, used to isolate the opt-in
        membership cache: one directory's answer is never served for another
        directory's user of the same name. ``None`` disables caching for the
        lookup. Concrete default: the verified token's issuer."""
        return issuer

    # --- REMINT switch mode only --------------------------------------------
    # ``AuthService`` calls these only when ``switch_mode`` is ``REMINT``.
    # Providers with another switch mode leave the defaults alone.

    def set_active_tenant(self, *, username: str, tenant_id: str) -> None:
        """Record the user's single active tenant/org so the next minted token
        carries its claims. Paired with ``refresh`` to re-mint seamlessly on a
        tenant switch. Required for ``REMINT`` providers; concrete default: not
        supported (the switch then degrades to cookie-only)."""
        raise CapabilityNotSupported("set_active_tenant")

    def clear_active_tenant(self, *, username: str) -> None:
        """Clear the active-tenant attribute ``set_active_tenant`` writes, so a
        full logout does not let the next sign-in silently resume the previous
        session's tenant. Required for ``REMINT`` providers; concrete default:
        not supported."""
        raise CapabilityNotSupported("clear_active_tenant")

    # --- Added by the auth-provider-seam map's ticket 06 --------------------
    # (drain the nine thin config readers). Host code needs a default
    # identifier before any tenant is known — ticket 01 deferred that design
    # to this ticket; see assets/01-port-surface.md's addendum.

    @abstractmethod
    def default_issuer(self) -> IssuerRef:
        """The identifier session calls use before any tenant is known — the
        shared-realm login entry point is the default case, not an edge
        case (see IssuerRef's docstring)."""
        raise NotImplementedError

    @abstractmethod
    def default_tenant_ref(self) -> TenantRef:
        """The tenant this provider treats as the default/shared-realm
        tenant, for bootstrap reconciliation and as a last-resort tenant_id
        fallback when nothing else has resolved one."""
        raise NotImplementedError

    @abstractmethod
    def authorization_endpoint_url(self, issuer: IssuerRef) -> str:
        """Bare browser-facing authorization endpoint URL for ``issuer``, no
        query parameters. Distinct from ``build_login_url``, which always
        builds a complete login-flow redirect (state/redirect_uri/nonce/
        prompt) — some callers only want to know which URL a login for this
        issuer would start at, without building the redirect themselves."""
        raise NotImplementedError

    @abstractmethod
    def default_issuer_claim(self) -> str:
        """The ``iss`` claim value a verified token from the default/shared
        realm carries — the full issuer string, not the routing-only
        IssuerRef. For local bookkeeping that must match a real verified
        token's issuer (e.g. tracking a locally-synced user's identity
        provider origin) without a token in hand."""
        raise NotImplementedError

    def platform_issuer(self) -> IssuerRef | None:
        """The issuer platform administrators sign in through, when the
        designer must offer that sign-in itself (the IdP's login page has no
        link to it). Concrete default: ``None``."""
        return None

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
        """An authorize URL whose token is issued for ``tenant_ref``; used by
        ``SwitchMode.REAUTHORIZE`` providers (Auth0 Organizations). Concrete
        default: not supported, so the host keeps a cookie-only switch."""
        raise CapabilityNotSupported("build_tenant_login_url")

    def known_issuers(self) -> tuple[IssuerRef, ...]:
        """Issuers a client-held identifier (e.g. the ``authentication_identifier``
        cookie) may name; anything else is refused instead of echoed back.
        Concrete default: only ``default_issuer``."""
        return (self.default_issuer(),)

    def is_master_issuer(self, claims: VerifiedClaims) -> bool:
        """Whether ``claims`` came from this provider's platform issuer.
        Derived from ``trust_domain``; override ``trust_domain``, not this."""
        return self.trust_domain(claims) is TrustDomain.PLATFORM

    # --- authProvider-analysis redesign: topology facts ---------------------
    # Concrete defaults (never abstract), so every existing provider keeps
    # working unchanged. ``core.AuthService`` owns the flows that consume
    # these; a provider only states facts about its identity-provider setup.

    @property
    def switch_mode(self) -> SwitchMode:
        """How a session's token comes to carry a different tenant. Default
        ``REMINT`` (``set_active_tenant`` then ``refresh``) -- the contract
        every provider already implements via the abstract methods above."""
        return SwitchMode.REMINT

    def trust_domain(self, claims: VerifiedClaims) -> TrustDomain:
        """Classify the issuer of ``claims``: ``PLATFORM`` (platform
        administrators), ``SHARED`` (many tenants) or ``TENANT`` (one tenant).
        The one trust fact a provider declares; ``is_master_issuer`` derives
        from it. Default: the value stamped at verification, else ``SHARED``.
        A provider with a platform issuer overrides this."""
        return TrustDomain(claims.trust_domain) if claims.trust_domain is not None else TrustDomain.SHARED

    # --- admin capabilities -------------------------------------------------
    # A provider with a full directory overrides ``directory_admin`` only: the
    # four narrow accessors default to it. A provider that supports only some
    # of them overrides those instead.

    @property
    def user_admin(self) -> SupportsUserAdmin:
        return self.directory_admin

    @property
    def tenant_admin(self) -> SupportsTenantAdmin:
        return self.directory_admin

    @property
    def group_admin(self) -> SupportsGroupAdmin:
        return self.directory_admin

    @property
    def role_admin(self) -> SupportsRoleAdmin:
        return self.directory_admin

    @property
    def directory_admin(self) -> SupportsDirectoryAdmin:
        raise CapabilityNotSupported("directory_admin")

    @property
    def provisioning(self) -> SupportsProvisioning:
        raise CapabilityNotSupported("provisioning")
