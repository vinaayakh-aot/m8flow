"""Configuration settings for m8flow MCP server."""

from __future__ import annotations

from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Server configuration
    server_type: Literal["stdio", "remote"] = "stdio"
    host: str = "0.0.0.0"
    port: int = 8000

    # m8flow Backend API
    m8flow_api_url: str = "http://localhost:6840"
    m8flow_api_timeout: int = 30

    # Keycloak Authentication
    keycloak_url: str = "http://localhost:8080"
    keycloak_realm: str = "m8flow"
    client_id: str = "m8flow-mcp"
    client_secret: str | None = None

    # Bearer token (alternative to ROPC)
    m8flow_bearer_token: str | None = None

    # ROPC credentials
    keycloak_username: str | None = None
    keycloak_password: str | None = None

    # Token lifecycle
    token_refresh_margin: int = 30  # refresh ROPC token this many seconds before expiry

    # JWT verification
    authz_server_public_key_path: str | None = None

    # OIDC configuration
    oidc_config_url: str | None = None
    required_scopes: str = "openid,profile,email"
    verify_id_token: bool = True

    # OIDCProxy (browser-based login for remote/HTTP mode)
    mcp_oidc_base_url: str | None = None  # public base URL of this MCP server
    mcp_oidc_issuer_url: str | None = None  # defaults to base URL when unset
    mcp_oidc_redirect_path: str = "/oauth/callback"
    mcp_oidc_require_consent: bool = False

    # Scopes a token must carry to be accepted at the transport. Empty (the default)
    # enforces none, deliberately: this server authenticates callers, it is not the
    # authorization boundary. Every token is forwarded to the m8flow backend, which
    # re-validates it and applies the real RBAC (read-mcp-tools-catalog /
    # execute-mcp-tools) plus tenant scoping. Enforcing the sign-in scope list here
    # would reject legitimate callers: OIDCProxy needs `organization:*` in its
    # required_scopes because it doubles as the scopes REQUESTED at sign-in (see
    # update_default_scopes), but a issued token carries the granted dynamic scope, not
    # that pattern -- so enforcing it 403s every real token, including the user tokens
    # the backend MCP bridge forwards.
    transport_required_scopes: str = ""

    # Realm access tokens accepted directly at the transport
    # Opt in to verifying inbound tokens against the Keycloak realm(s) below. Default off
    # so enabling it is a deliberate choice: switching it on makes this server reject any
    # request without a valid realm token, which a static-bearer / ROPC deployment does
    # not send. Turn it on when browser login is also enabled -- an OAuth proxy rejects
    # the caller's own realm token that the m8flow-backend MCP bridge forwards, so the
    # admin "MCP Tools" page needs this to coexist with browser login.
    accept_realm_tokens: bool = False
    # Comma/space separated realm names whose tokens are accepted. Empty = keycloak_realm
    # only. Add "master" when super-admins sign in through the master realm.
    accepted_token_realms: str = ""
    # Full issuer URLs (comma/space separated) of any other OIDC provider whose access
    # tokens are accepted, e.g. an Auth0 tenant "https://<tenant>.auth0.com/". Each one's
    # JWKS is found through <issuer>/.well-known/openid-configuration and `iss` must match
    # exactly (Auth0 issuers end with "/"). Independent of ACCEPT_REALM_TOKENS: setting it
    # is the opt-in.
    accepted_token_issuers: str = ""
    # Audiences (comma/space separated) for ACCEPTED_TOKEN_ISSUERS tokens; when set, `aud`
    # must contain one of them. Not applied to Keycloak realm tokens.
    accepted_token_audiences: str = ""
    # Issuers trusted to grant platform roles (super-admin) through the provider-neutral
    # role claims (`permissions` "m8flow:<role>", contract `platform_roles`). The Keycloak
    # master realm issuer is always trusted.
    platform_token_issuers: str = ""

    # m8flow claim contract, carried by non-Keycloak providers. Keep CONTRACT_CLAIM_KEY
    # equal to the backend's M8FLOW_AUTH_CONTRACT_CLAIM_KEY.
    m8flow_contract_claim_key: str = "https://m8flow.io/claims"
    m8flow_user_claim_key: str = "https://m8flow.io/user"

    # Multi-tenancy
    default_tenant_id: str | None = None
    # Shared-realm identifier used as SpiffWorkflow-Authentication-Identifier when driving the
    # backend tenant-finalization endpoint. Defaults to keycloak_realm (the shared realm, e.g. "m8flow").
    shared_realm_identifier: str | None = None
    # Keycloak "organization" client scope requested at sign-in so the token enumerates the user's
    # organization memberships (mirrors the web app's shared-realm sign-in). Set empty to disable.
    # Only requested when the sign-in provider is a Keycloak realm (see organization_scope_applies).
    organization_scope: str = "organization:*"

    # Logging
    log_level: str = "INFO"
    log_format: Literal["json", "text"] = "json"

    # Development
    debug: bool = False
    reload: bool = False

    @property
    def is_remote(self) -> bool:
        """Check if server is running in remote (HTTP) mode."""
        return self.server_type == "remote"

    @property
    def required_scopes_list(self) -> list[str]:
        """Parse the comma/space-separated required scopes into a list."""
        return [s for s in self.required_scopes.replace(",", " ").split() if s]

    @property
    def auth_scopes_list(self) -> list[str]:
        """Scopes requested at sign-in: required scopes plus the organization scope.

        Adds the Keycloak ``organization`` client scope so the issued token enumerates the user's
        organization memberships, enabling multi-tenant selection. Used for OIDC browser login
        (remote) and ROPC (stdio). Kept separate from ``required_scopes_list`` so the organization
        scope is not enforced by the token verifier / advertised as a hard requirement.
        """
        scopes = list(self.required_scopes_list)
        org_scope = (self.organization_scope or "").strip()
        if org_scope and self.organization_scope_applies and org_scope not in scopes:
            scopes.append(org_scope)
        return scopes

    @property
    def oidc_discovery_url(self) -> str:
        """OIDC discovery document used for browser login (defaults to the Keycloak realm's)."""
        return self.oidc_config_url or self.keycloak_well_known_url

    @property
    def organization_scope_applies(self) -> bool:
        """True when the sign-in provider is a Keycloak realm, which defines ``organization``.

        Other providers reject or ignore an unknown scope, so it is only requested from a
        Keycloak realm (a discovery URL containing ``/realms/``, which the default is).
        """
        return "/realms/" in self.oidc_discovery_url

    @property
    def effective_shared_realm_identifier(self) -> str:
        """Shared-realm auth identifier (defaults to the configured Keycloak realm)."""
        return (self.shared_realm_identifier or self.keycloak_realm or "").strip()

    @property
    def oidc_base_url(self) -> str:
        """Public base URL used by OIDCProxy for OAuth callbacks/metadata."""
        return (self.mcp_oidc_base_url or f"http://localhost:{self.port}").rstrip("/")

    @property
    def oidc_issuer_url(self) -> str:
        """Issuer URL advertised in OAuth metadata (defaults to base URL)."""
        return (self.mcp_oidc_issuer_url or self.oidc_base_url).rstrip("/")

    @property
    def has_oidc_client(self) -> bool:
        """True only when browser login has been explicitly opted into.

        ``client_secret`` alone is not enough: ROPC auto-login also requires it
        (confidential client), so a bare secret does not imply "enable browser
        OAuth". ``mcp_oidc_base_url`` is the field the README documents users
        setting specifically to turn browser login on -- requiring it here keeps
        ROPC/static-bearer setups (e.g. a backend forwarding a caller's own
        token) from being silently routed through the OIDCProxy, which only
        recognizes tokens it issued itself and otherwise hangs instead of
        rejecting cleanly.
        """
        return bool(self.client_id and self.client_secret and self.mcp_oidc_base_url)

    @property
    def has_ropc_credentials(self) -> bool:
        """True when username/password are configured for ROPC auto-login."""
        return bool(self.keycloak_username and self.keycloak_password)

    @property
    def transport_required_scopes_list(self) -> list[str]:
        """Scopes enforced on every inbound token; empty means enforce none."""
        return [x for x in (self.transport_required_scopes or "").replace(",", " ").split() if x]

    @property
    def accepted_token_realms_list(self) -> list[str]:
        """Realms whose access tokens are verified against their own JWKS.

        Defaults to just ``keycloak_realm``; returns an empty list when
        ``accept_realm_tokens`` is off, which disables realm-token verification entirely.
        """
        if not self.accept_realm_tokens:
            return []
        explicit = [r for r in (self.accepted_token_realms or "").replace(",", " ").split() if r]
        if explicit:
            return explicit
        return [self.keycloak_realm] if self.keycloak_realm else []

    @property
    def accepted_token_issuers_list(self) -> list[str]:
        """Full issuer URLs of other OIDC providers whose tokens are accepted, verbatim."""
        return _split(self.accepted_token_issuers)

    @property
    def accepted_token_audiences_list(self) -> list[str]:
        """Audiences an ACCEPTED_TOKEN_ISSUERS token must carry one of; empty = not checked."""
        return _split(self.accepted_token_audiences)

    def is_platform_issuer(self, issuer: str | None) -> bool:
        """Whether ``issuer`` may grant platform roles through provider-neutral role claims.

        The Keycloak master realm always may (super-admins sign in there); any other
        issuer only when listed in PLATFORM_TOKEN_ISSUERS. Exact string match.
        """
        if not issuer:
            return False
        return issuer == self.realm_issuer("master") or issuer in _split(self.platform_token_issuers)

    def realm_issuer(self, realm: str) -> str:
        """The ``iss`` claim Keycloak stamps on tokens from ``realm``."""
        return f"{self.keycloak_url.rstrip('/')}/realms/{realm}"

    def realm_jwks_uri(self, realm: str) -> str:
        """The JWKS endpoint used to verify signatures on ``realm``'s tokens."""
        return f"{self.realm_issuer(realm)}/protocol/openid-connect/certs"

    @property
    def keycloak_token_url(self) -> str:
        """Get Keycloak token endpoint URL."""
        return f"{self.keycloak_url}/realms/{self.keycloak_realm}/protocol/openid-connect/token"

    @property
    def keycloak_well_known_url(self) -> str:
        """Get Keycloak OIDC discovery endpoint."""
        return f"{self.keycloak_url}/realms/{self.keycloak_realm}/.well-known/openid-configuration"


def _split(raw: str | None) -> list[str]:
    return [x for x in (raw or "").replace(",", " ").split() if x]


# Global settings instance
settings = Settings()
