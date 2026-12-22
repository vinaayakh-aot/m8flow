"""Settings for the generic, configuration-only OpenID Connect provider.

Selected with ``M8FLOW_AUTH_PROVIDER=oidc``. Nothing here is read unless that
provider is selected, so Keycloak deployments are untouched.

Two ways to configure issuers:

* **One issuer** (most deployments): ``M8FLOW_OIDC_ISSUER``,
  ``M8FLOW_OIDC_CLIENT_ID``, ``M8FLOW_OIDC_CLIENT_SECRET`` plus the optional
  ``M8FLOW_OIDC_*`` variables below. An optional platform-admin issuer is
  added with ``M8FLOW_OIDC_PLATFORM_ISSUER``.
* **Several issuers**: ``M8FLOW_OIDC_ISSUERS``, a JSON list of objects whose
  keys are the ``IssuerConfig`` field names. When set, it replaces the
  single-issuer variables.

Claim mapping is a preset (``M8FLOW_OIDC_CLAIM_PRESET``) plus optional
per-claim overrides; see ``claims.py``.
"""
from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from m8flow_backend.integrations.auth.base.errors import ProviderUnavailable
from m8flow_backend.integrations.auth.base.models import TenantRef, TrustDomain
from m8flow_backend.integrations.auth.oidc.claims import ClaimMapping

#: JWS algorithms an issuer may use. Never ``none`` or HS* (a shared-secret
#: algorithm would let anyone holding the client secret mint tokens).
SAFE_ALGORITHMS = ("RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA")
CLIENT_AUTH_METHODS = ("client_secret_basic", "client_secret_post", "private_key_jwt", "none")
#: ``jwt``: local signature checks. ``introspection``: RFC 7662. ``userinfo``:
#: opaque tokens checked by calling userinfo, bound to m8flow's client
#: through ``tokeninfo_endpoint`` (Google).
TOKEN_VALIDATION_STRATEGIES = ("jwt", "introspection", "userinfo")
TENANT_PLACEHOLDER = "{tenantid}"
DEFAULT_ISSUER_KEY = "default"
#: The designer's platform-admin login sends ``authentication_identifier=master``.
DEFAULT_PLATFORM_ISSUER_KEY = "master"


class OidcConfigurationError(ProviderUnavailable):
    """The ``oidc`` provider's settings are missing or invalid."""


@dataclass(frozen=True)
class IssuerConfig:
    """One trusted issuer. ``key`` is the opaque ``IssuerRef`` value the host
    uses for it (the ``authentication_identifier`` cookie)."""

    key: str
    issuer: str
    client_id: str
    client_secret: str = ""
    #: ``None``: chosen from discovery ``token_endpoint_auth_methods_supported``
    #: (``client_secret_basic`` when advertised or nothing is advertised).
    client_auth: str | None = None
    private_key_path: str | None = None
    private_key_id: str | None = None
    #: Accepted access-token ``aud`` values. Default: the client id.
    audiences: tuple[str, ...] = ()
    scopes: tuple[str, ...] = ("openid", "email", "profile")
    authorize_params: Mapping[str, str] = field(default_factory=dict)
    token_validation: str = "jwt"
    trust_domain: TrustDomain = TrustDomain.SHARED
    #: Override the discovery document URL (default
    #: ``{issuer}/.well-known/openid-configuration``; required for templates).
    discovery_url: str | None = None
    #: For an ``issuer`` containing ``{tenantid}``: the tenant ids accepted.
    allowed_tenants: tuple[str, ...] = ()
    #: ``None``: discovery ``id_token_signing_alg_values_supported`` ∩ safe list.
    algorithms: tuple[str, ...] | None = None
    leeway_seconds: int = 60
    introspection_cache_seconds: int = 30
    #: Back-channel origin for discovery-advertised URLs (token, JWKS,
    #: introspection, userinfo), e.g. ``http://authentik:9000`` when the
    #: issuer's public origin is not reachable from the backend container.
    internal_base_url: str | None = None
    #: Accept a JWT access token with no ``aud`` whose ``client_id`` claim
    #: names this client (Amazon Cognito access tokens).
    accept_client_id_claim: bool = False
    #: Add ``offline_access`` when discovery lists it, to get a refresh token.
    request_offline_access: bool = True
    #: Fill a missing username or email from the userinfo endpoint (cached).
    userinfo_enrichment: bool = False
    #: For ``token_validation=userinfo``: a token-info URL returning the
    #: token's ``aud``/``azp``, called with ``?access_token=``.
    tokeninfo_endpoint: str | None = None
    #: Create the m8flow tenant row for a tenant named in a verified token
    #: the first time a user selects it.
    provision_tenants: bool = False
    jwks_refetch_cooldown_seconds: int = 30
    #: RP-initiated logout URL used when discovery advertises no
    #: ``end_session_endpoint`` (Auth0 only advertises it behind a tenant
    #: setting). Without either, logout is local only.
    end_session_endpoint: str | None = None

    @property
    def accepted_audiences(self) -> tuple[str, ...]:
        return self.audiences or (self.client_id,)

    @property
    def is_template(self) -> bool:
        return TENANT_PLACEHOLDER in self.issuer

    def matches(self, iss: str) -> bool:
        """Exact issuer match, or a template match whose tenant id is on the
        allow-list. Never parses paths."""
        if not isinstance(iss, str) or not iss:
            return False
        if not self.is_template:
            return iss == self.issuer
        prefix, _, suffix = self.issuer.partition(TENANT_PLACEHOLDER)
        if not (iss.startswith(prefix) and iss.endswith(suffix)) or len(iss) <= len(prefix) + len(suffix):
            return False
        tenant = iss[len(prefix) : len(iss) - len(suffix)]
        return "/" not in tenant and tenant in self.allowed_tenants

    def public_origin(self) -> str:
        """``scheme://host[:port]`` of the issuer (template placeholder kept out)."""
        parsed = urlsplit(self.issuer.replace(TENANT_PLACEHOLDER, "tenant"))
        return f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else ""

    def discovery_document_url(self) -> str:
        if self.discovery_url:
            return self.discovery_url
        return f"{self.issuer.rstrip('/')}/.well-known/openid-configuration"


@dataclass(frozen=True)
class OidcSettings:
    issuers: tuple[IssuerConfig, ...]
    claims: ClaimMapping
    default_tenant: TenantRef

    def __post_init__(self) -> None:
        if not self.issuers:
            raise OidcConfigurationError("The oidc auth provider needs at least one issuer")
        keys = [config.key for config in self.issuers]
        if len(set(keys)) != len(keys):
            raise OidcConfigurationError(f"Duplicate oidc issuer keys: {keys}")

    @property
    def default_issuer(self) -> IssuerConfig:
        for config in self.issuers:
            if config.trust_domain is not TrustDomain.PLATFORM:
                return config
        return self.issuers[0]

    def issuer_by_key(self, key: str) -> IssuerConfig | None:
        return next((config for config in self.issuers if config.key == key), None)

    def resolve(self, iss: str) -> IssuerConfig | None:
        return next((config for config in self.issuers if config.matches(iss)), None)

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> OidcSettings:
        def get(name: str, default: str = "") -> str:
            return (env.get(name) or default).strip()

        raw_issuers = get("M8FLOW_OIDC_ISSUERS")
        if raw_issuers:
            issuers = tuple(_issuer_from_mapping(item) for item in _json_list(raw_issuers))
        else:
            issuers = _single_issuer_from_env(get)
        return cls(
            issuers=issuers,
            claims=ClaimMapping.from_env(env),
            default_tenant=TenantRef(
                alias=get("M8FLOW_OIDC_DEFAULT_TENANT", "m8flow"),
                name=get("M8FLOW_OIDC_DEFAULT_TENANT_NAME") or get("M8FLOW_OIDC_DEFAULT_TENANT", "m8flow"),
            ),
        )


def _bool(value: str) -> bool:
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _csv(value: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in value.replace(" ", ",").split(",") if part.strip())


def _json_list(raw: str) -> list[Mapping[str, Any]]:
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise OidcConfigurationError("M8FLOW_OIDC_ISSUERS is not valid JSON") from exc
    if not isinstance(value, list) or not all(isinstance(item, Mapping) for item in value):
        raise OidcConfigurationError("M8FLOW_OIDC_ISSUERS must be a JSON list of objects")
    return value


def _issuer_from_mapping(raw: Mapping[str, Any]) -> IssuerConfig:
    known = {f.name for f in fields(IssuerConfig)}
    unknown = set(raw) - known
    if unknown:
        raise OidcConfigurationError(f"Unknown oidc issuer settings: {sorted(unknown)}")
    values = dict(raw)
    for name in ("audiences", "scopes", "allowed_tenants", "algorithms"):
        if isinstance(values.get(name), str):
            values[name] = _csv(values[name])
        elif isinstance(values.get(name), list):
            values[name] = tuple(values[name])
    if isinstance(values.get("authorize_params"), str):
        values["authorize_params"] = dict(parse_qsl(values["authorize_params"]))
    for name in ("accept_client_id_claim", "request_offline_access", "userinfo_enrichment", "provision_tenants"):
        if isinstance(values.get(name), str):
            values[name] = _bool(values[name])
    if "trust_domain" in values:
        values["trust_domain"] = TrustDomain(values["trust_domain"])
    for required in ("key", "issuer", "client_id"):
        if not isinstance(values.get(required), str) or not values[required].strip():
            raise OidcConfigurationError(f"oidc issuer setting {required!r} is required")
    return _validated(IssuerConfig(**values))


def _single_issuer_from_env(get) -> tuple[IssuerConfig, ...]:
    issuer = get("M8FLOW_OIDC_ISSUER")
    client_id = get("M8FLOW_OIDC_CLIENT_ID")
    if not issuer or not client_id:
        raise OidcConfigurationError("Set M8FLOW_OIDC_ISSUER and M8FLOW_OIDC_CLIENT_ID (or M8FLOW_OIDC_ISSUERS)")
    common: dict[str, Any] = {
        "client_id": client_id,
        "client_secret": get("M8FLOW_OIDC_CLIENT_SECRET"),
        "client_auth": get("M8FLOW_OIDC_CLIENT_AUTH") or None,
        "private_key_path": get("M8FLOW_OIDC_PRIVATE_KEY_PATH") or None,
        "private_key_id": get("M8FLOW_OIDC_PRIVATE_KEY_ID") or None,
        "audiences": _csv(get("M8FLOW_OIDC_AUDIENCES")),
        "token_validation": get("M8FLOW_OIDC_TOKEN_VALIDATION", "jwt"),
        "algorithms": _csv(get("M8FLOW_OIDC_ALGORITHMS")) or None,
        "leeway_seconds": int(get("M8FLOW_OIDC_LEEWAY_SECONDS", "60")),
        "introspection_cache_seconds": int(get("M8FLOW_OIDC_INTROSPECTION_CACHE_SECONDS", "30")),
        "accept_client_id_claim": _bool(get("M8FLOW_OIDC_ACCEPT_CLIENT_ID_CLAIM", "false")),
        "request_offline_access": _bool(get("M8FLOW_OIDC_REQUEST_OFFLINE_ACCESS", "true")),
        "userinfo_enrichment": _bool(get("M8FLOW_OIDC_USERINFO_ENRICHMENT", "false")),
        "tokeninfo_endpoint": get("M8FLOW_OIDC_TOKENINFO_ENDPOINT") or None,
        "provision_tenants": _bool(get("M8FLOW_OIDC_PROVISION_TENANTS", "false")),
        "jwks_refetch_cooldown_seconds": int(get("M8FLOW_OIDC_JWKS_REFETCH_COOLDOWN_SECONDS", "30")),
    }
    scopes = _csv(get("M8FLOW_OIDC_SCOPES"))
    if scopes:
        common["scopes"] = scopes
    primary = IssuerConfig(
        key=get("M8FLOW_OIDC_ISSUER_KEY", DEFAULT_ISSUER_KEY),
        issuer=issuer,
        discovery_url=get("M8FLOW_OIDC_DISCOVERY_URL") or None,
        internal_base_url=get("M8FLOW_OIDC_INTERNAL_BASE_URL") or None,
        allowed_tenants=_csv(get("M8FLOW_OIDC_ALLOWED_TENANTS")),
        authorize_params=dict(parse_qsl(get("M8FLOW_OIDC_AUTHORIZE_PARAMS"))),
        trust_domain=TrustDomain(get("M8FLOW_OIDC_TRUST_DOMAIN", TrustDomain.SHARED.value)),
        end_session_endpoint=get("M8FLOW_OIDC_END_SESSION_ENDPOINT") or None,
        **common,
    )
    configs = [_validated(primary)]
    platform_issuer = get("M8FLOW_OIDC_PLATFORM_ISSUER")
    if platform_issuer:
        platform_common = dict(common)
        platform_common["client_id"] = get("M8FLOW_OIDC_PLATFORM_CLIENT_ID") or client_id
        platform_common["client_secret"] = get("M8FLOW_OIDC_PLATFORM_CLIENT_SECRET") or common["client_secret"]
        configs.append(
            _validated(
                IssuerConfig(
                    key=get("M8FLOW_OIDC_PLATFORM_ISSUER_KEY", DEFAULT_PLATFORM_ISSUER_KEY),
                    issuer=platform_issuer,
                    discovery_url=get("M8FLOW_OIDC_PLATFORM_DISCOVERY_URL") or None,
                    authorize_params=dict(parse_qsl(get("M8FLOW_OIDC_PLATFORM_AUTHORIZE_PARAMS"))),
                    trust_domain=TrustDomain.PLATFORM,
                    end_session_endpoint=get("M8FLOW_OIDC_PLATFORM_END_SESSION_ENDPOINT") or None,
                    **platform_common,
                )
            )
        )
    return tuple(configs)


def _validated(config: IssuerConfig) -> IssuerConfig:
    if config.client_auth is not None and config.client_auth not in CLIENT_AUTH_METHODS:
        raise OidcConfigurationError(f"Unsupported client_auth {config.client_auth!r}; use one of {CLIENT_AUTH_METHODS}")
    if config.client_auth == "private_key_jwt" and not config.private_key_path:
        raise OidcConfigurationError("client_auth private_key_jwt needs private_key_path")
    if config.token_validation not in TOKEN_VALIDATION_STRATEGIES:
        raise OidcConfigurationError(
            f"Unsupported token_validation {config.token_validation!r}; use one of {TOKEN_VALIDATION_STRATEGIES}"
        )
    if config.algorithms is not None:
        unsafe = [alg for alg in config.algorithms if alg not in SAFE_ALGORITHMS]
        if unsafe:
            raise OidcConfigurationError(f"Unsafe or unknown token algorithms {unsafe}")
    if config.is_template and not (config.discovery_url and config.allowed_tenants):
        raise OidcConfigurationError(
            f"Issuer template {config.issuer!r} needs discovery_url and a non-empty allowed_tenants list"
        )
    if config.leeway_seconds < 0 or config.introspection_cache_seconds < 0 or config.jwks_refetch_cooldown_seconds < 0:
        raise OidcConfigurationError(
            "leeway_seconds, introspection_cache_seconds and jwks_refetch_cooldown_seconds must be >= 0"
        )
    if config.token_validation == "userinfo" and not config.tokeninfo_endpoint:
        # Userinfo alone can't tell which client a token was issued to, so any
        # app the user signed in to could replay its token here.
        raise OidcConfigurationError("token_validation userinfo needs tokeninfo_endpoint to bind tokens to this client")
    return config
