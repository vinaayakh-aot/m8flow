"""Settings for the ``auth0`` provider.

The sign-in side reuses every ``M8FLOW_OIDC_*`` variable of the generic
``oidc`` provider, with Auth0 defaults filled in (claim preset ``auth0``,
``client_secret_post``). The directory side reads ``M8FLOW_AUTH0_*``:

- ``M8FLOW_AUTH0_DOMAIN``: the Auth0 tenant domain for the Management API
  (default: the host of ``M8FLOW_OIDC_ISSUER``; set it when the issuer is a
  custom domain, because the Management API is only on the canonical domain).
- ``M8FLOW_AUTH0_MGMT_CLIENT_ID`` / ``M8FLOW_AUTH0_MGMT_CLIENT_SECRET``: a
  machine-to-machine application authorized for the Management API.
- ``M8FLOW_AUTH0_CONNECTION``: the database connection users live in.
- ``M8FLOW_AUTH0_API_IDENTIFIER``: the API whose ``m8flow:<role>``
  permissions carry m8flow roles (default: the first accepted audience).
- ``M8FLOW_AUTH0_PLATFORM_ORGANIZATION``: the id (``org_…``) of the
  organization platform administrators sign in through, in this same tenant.
  It turns on platform sign-in without a second Auth0 tenant; it is never an
  m8flow tenant. Use it or ``M8FLOW_OIDC_PLATFORM_ISSUER``, not both.
- ``M8FLOW_AUTH0_LOGIN_PAGE_PLATFORM_LINK``: ``true`` when Auth0's login page
  shows the platform-admin link (a page template set by the bootstrap script;
  needs a custom domain), so the designer doesn't offer its own.

Unless set, the sign-in requests ``offline_access`` (refresh tokens) and
``audience=<first M8FLOW_OIDC_AUDIENCES value>``, which makes Auth0 issue a
JWT access token for the m8flow API.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from urllib.parse import urlencode, urlparse

from m8flow_backend.integrations.auth.oidc.settings import (
    DEFAULT_PLATFORM_ISSUER_KEY,
    OidcConfigurationError,
    OidcSettings,
)

DEFAULT_CONNECTION = "Username-Password-Authentication"
#: Namespace of the claims the m8flow post-login Action adds.
DEFAULT_CLAIM_NAMESPACE = "https://m8flow.io"
#: Permission prefix on the m8flow API: ``m8flow:editor`` grants ``editor``.
PERMISSION_PREFIX = "m8flow:"
#: Separator between a tenant alias and a group name in an Auth0 role name.
GROUP_SEPARATOR = "/"
#: Organization metadata key holding the m8flow tenant id.
TENANT_ID_METADATA_KEY = "m8flow_tenant_id"


@dataclass(frozen=True)
class Auth0Settings:
    oidc: OidcSettings
    domain: str
    mgmt_client_id: str
    mgmt_client_secret: str
    connection: str = DEFAULT_CONNECTION
    api_identifier: str = ""
    claim_namespace: str = DEFAULT_CLAIM_NAMESPACE
    #: The organization platform administrators sign in through (``org_…``).
    platform_organization: str = ""
    #: The routing key of the platform sign-in (``authentication_identifier``).
    platform_key: str = DEFAULT_PLATFORM_ISSUER_KEY
    login_page_platform_link: bool = False

    @property
    def management_base_url(self) -> str:
        return f"https://{self.domain}/api/v2"

    @property
    def management_audience(self) -> str:
        return f"https://{self.domain}/api/v2/"

    @property
    def token_url(self) -> str:
        return f"https://{self.domain}/oauth/token"

    @property
    def has_management_api(self) -> bool:
        return bool(self.domain and self.mgmt_client_id and self.mgmt_client_secret)

    @property
    def contract_claim_key(self) -> str:
        return f"{self.claim_namespace}/claims"

    @property
    def user_claim_key(self) -> str:
        return f"{self.claim_namespace}/user"

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Auth0Settings:
        def get(name: str, default: str = "") -> str:
            return (env.get(name) or "").strip() or default

        oidc_env = dict(env)
        oidc_env.setdefault("M8FLOW_OIDC_CLAIM_PRESET", "auth0")
        oidc_env.setdefault("M8FLOW_OIDC_CLIENT_AUTH", "client_secret_post")
        # Refresh tokens need offline_access; Auth0 issues a JWT access token
        # for the m8flow API only when the authorize request names it.
        oidc_env.setdefault("M8FLOW_OIDC_SCOPES", "openid email profile offline_access")
        audiences = [a.strip() for a in get("M8FLOW_OIDC_AUDIENCES").split(",") if a.strip()]
        if audiences and not get("M8FLOW_OIDC_AUTHORIZE_PARAMS"):
            oidc_env["M8FLOW_OIDC_AUTHORIZE_PARAMS"] = urlencode({"audience": audiences[0]})
        # The platform issuer (a second Auth0 tenant) issues tokens for the
        # same m8flow API, so it needs the same audience on authorize.
        if audiences and get("M8FLOW_OIDC_PLATFORM_ISSUER") and not get("M8FLOW_OIDC_PLATFORM_AUTHORIZE_PARAMS"):
            oidc_env["M8FLOW_OIDC_PLATFORM_AUTHORIZE_PARAMS"] = urlencode({"audience": audiences[0]})
        oidc = _with_auth0_logout(OidcSettings.from_env(oidc_env))

        domain = get("M8FLOW_AUTH0_DOMAIN") or (urlparse(oidc.default_issuer.issuer).hostname or "")
        if not domain:
            raise OidcConfigurationError("Set M8FLOW_AUTH0_DOMAIN (the Auth0 tenant domain)")
        api_identifier = get("M8FLOW_AUTH0_API_IDENTIFIER") or next(
            iter(oidc.default_issuer.accepted_audiences), ""
        )
        platform_organization = get("M8FLOW_AUTH0_PLATFORM_ORGANIZATION")
        if platform_organization:
            if not platform_organization.startswith("org_"):
                raise OidcConfigurationError(
                    "M8FLOW_AUTH0_PLATFORM_ORGANIZATION must be an Auth0 organization id (org_...)"
                )
            if get("M8FLOW_OIDC_PLATFORM_ISSUER"):
                raise OidcConfigurationError(
                    "Set M8FLOW_AUTH0_PLATFORM_ORGANIZATION or M8FLOW_OIDC_PLATFORM_ISSUER, not both"
                )
        return cls(
            oidc=oidc,
            domain=domain,
            mgmt_client_id=get("M8FLOW_AUTH0_MGMT_CLIENT_ID"),
            mgmt_client_secret=get("M8FLOW_AUTH0_MGMT_CLIENT_SECRET"),
            connection=get("M8FLOW_AUTH0_CONNECTION", DEFAULT_CONNECTION),
            api_identifier=api_identifier,
            claim_namespace=get("M8FLOW_AUTH0_CLAIM_NAMESPACE", DEFAULT_CLAIM_NAMESPACE).rstrip("/"),
            platform_organization=platform_organization,
            platform_key=get("M8FLOW_OIDC_PLATFORM_ISSUER_KEY", DEFAULT_PLATFORM_ISSUER_KEY),
            login_page_platform_link=get("M8FLOW_AUTH0_LOGIN_PAGE_PLATFORM_LINK").lower() in {"1", "true", "yes"},
        )


def _with_auth0_logout(oidc: OidcSettings) -> OidcSettings:
    """Every Auth0 tenant serves RP-initiated logout at ``/oidc/logout``, but
    discovery only advertises it when the tenant's "RP-Initiated Logout End
    Session Endpoint Discovery" setting is on. Default to it so sign-out ends
    the Auth0 session either way."""
    issuers = tuple(
        config
        if config.end_session_endpoint or config.is_template
        else replace(config, end_session_endpoint=f"{config.issuer.rstrip('/')}/oidc/logout")
        for config in oidc.issuers
    )
    return replace(oidc, issuers=issuers)
