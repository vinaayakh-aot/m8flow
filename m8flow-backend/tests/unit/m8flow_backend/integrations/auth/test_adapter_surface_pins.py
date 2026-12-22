"""Pins for the provider surface every adapter repeats today: the generic
``oidc`` provider's contract-claim merge, the ``auth0`` provider without
Management API credentials, the self-description members
(``authorization_endpoint_url``, ``default_issuer_claim``), and agreement
between ``is_master_issuer`` and ``trust_domain``.

They drive providers only through the ``AuthProvider`` interface, so they keep
passing when shared code takes over what the adapters write themselves.
"""
from __future__ import annotations

import pytest

from m8flow_backend.integrations.auth.auth0.provider import Auth0Provider
from m8flow_backend.integrations.auth.auth0.settings import Auth0Settings
from m8flow_backend.integrations.auth.base.errors import CapabilityNotSupported, UserNotFound
from m8flow_backend.integrations.auth.base.models import IssuerRef, Membership, TenantRef, TrustDomain, VerifiedClaims
from m8flow_backend.integrations.auth.core import AuthService
from m8flow_backend.integrations.auth.core.contract import CONTRACT_CLAIMS_ENV, DEFAULT_CONTRACT_CLAIM_KEY
from m8flow_backend.integrations.auth.oidc.claims import ClaimMapping
from m8flow_backend.integrations.auth.oidc.provider import OidcProvider
from m8flow_backend.integrations.auth.oidc.settings import IssuerConfig, OidcSettings
from m8flow_backend.integrations.auth.testing.fake_oidc_issuer import FakeOidcIssuer

_OKTA = "https://acme.okta.example/oauth2/default"
_PLATFORM = "https://admin.okta.example/oauth2/default"
_AUTH0 = "https://acme.auth0.example/"

_CAPABILITIES = ("user_admin", "tenant_admin", "group_admin", "role_admin", "directory_admin", "provisioning")


def _oidc_provider(*fakes: FakeOidcIssuer, claims: ClaimMapping | None = None) -> OidcProvider:
    issuers = tuple(
        IssuerConfig(
            key="default" if index == 0 else "master",
            issuer=fake.issuer,
            client_id=fake.client_id,
            client_secret=fake.client_secret,
            audiences=(fake.audience,),
            trust_domain=TrustDomain.SHARED if index == 0 else TrustDomain.PLATFORM,
        )
        for index, fake in enumerate(fakes)
    )
    return OidcProvider(
        OidcSettings(issuers=issuers, claims=claims or ClaimMapping(), default_tenant=TenantRef(alias="m8flow"))
    )


@pytest.fixture
def okta(monkeypatch):
    shared = FakeOidcIssuer(_OKTA, shape="okta")
    platform = FakeOidcIssuer(_PLATFORM, shape="okta")
    fakes = {shared.base: shared, platform.base: platform}

    def _route(url: str) -> FakeOidcIssuer:
        return next(fake for base, fake in fakes.items() if url.startswith(base))

    monkeypatch.setattr("requests.get", lambda url, **kw: _route(url).get(url, **kw))
    monkeypatch.setattr("requests.post", lambda url, **kw: _route(url).post(url, **kw))
    return shared, platform


def _contract_payload(issuer: str, **claim) -> dict:
    return {
        "iss": issuer,
        "sub": "s",
        "preferred_username": "editor",
        "roles": ["offline_access"],
        DEFAULT_CONTRACT_CLAIM_KEY: {"v": 1, "domain": "shared", **claim},
    }


_TWO_TENANTS = [
    {"tenant": {"id": "t1", "alias": "acme"}, "roles": ["tenant-admin"]},
    {"tenant": {"id": "t2", "alias": "beta"}, "roles": ["viewer"], "groups": ["Viewers"], "roles_complete": True},
]


# --- oidc: contract-claim merge ---------------------------------------------


def test_oidc_contract_claim_is_ignored_when_the_flag_is_off(okta, monkeypatch):
    monkeypatch.delenv(CONTRACT_CLAIMS_ENV, raising=False)
    shared, _ = okta
    claims = _oidc_provider(shared).map_claims(
        _contract_payload(shared.issuer, active_tenant={"alias": "beta"}, tenants=_TWO_TENANTS)
    )
    # G1: a token that names no tenant belongs to the default tenant, with
    # the token's roles, instead of leaving the user with no membership.
    assert claims.memberships == [
        Membership(tenant_ref=TenantRef(alias="m8flow"), roles=["offline_access"], roles_complete=True)
    ]
    assert claims.roles == ["offline_access"]


def test_oidc_contract_claim_drives_memberships_and_scopes_roles_to_the_active_tenant(okta, monkeypatch):
    monkeypatch.setenv(CONTRACT_CLAIMS_ENV, "1")
    shared, _ = okta
    claims = _oidc_provider(shared).map_claims(
        _contract_payload(shared.issuer, active_tenant={"alias": "beta"}, tenants=_TWO_TENANTS, tenants_complete=True)
    )
    assert claims.memberships == [
        Membership(tenant_ref=TenantRef(id="t1", alias="acme"), roles=["tenant-admin"]),
        Membership(tenant_ref=TenantRef(id="t2", alias="beta"), roles=["viewer"], groups=["Viewers"],
                   roles_complete=True),
    ]
    assert claims.active_tenant_ref == TenantRef(alias="beta")
    assert claims.memberships_complete is True
    assert claims.roles == ["offline_access", "viewer"]


def test_oidc_contract_without_an_active_tenant_merges_no_tenant_roles(okta, monkeypatch):
    monkeypatch.setenv(CONTRACT_CLAIMS_ENV, "1")
    shared, _ = okta
    claims = _oidc_provider(shared).map_claims(_contract_payload(shared.issuer, tenants=_TWO_TENANTS))
    assert claims.active_tenant_ref is None
    assert claims.roles == ["offline_access"]
    assert claims.memberships_complete is False


def test_oidc_contract_drops_mapped_tenant_roles_from_the_top_level(okta, monkeypatch):
    """Roles the claim mapping put into a token tenant are replaced by the
    contract's active-tenant roles, not kept beside them. With a tenant claim,
    the mapping files every unscoped role under that tenant, so none stay
    top-level."""
    monkeypatch.setenv(CONTRACT_CLAIMS_ENV, "1")
    shared, _ = okta
    provider = _oidc_provider(shared, claims=ClaimMapping(tenant_claim="org_id"))
    payload = _contract_payload(shared.issuer, active_tenant={"alias": "beta"}, tenants=_TWO_TENANTS)
    payload.update(org_id="legacy", roles=["offline_access", "editor"])

    claims = provider.map_claims(payload)

    assert claims.roles == ["viewer"]
    assert [m.tenant_ref.alias for m in claims.memberships] == ["acme", "beta"]


@pytest.mark.parametrize(
    ("active", "expected_roles"),
    [
        ({"id": "t2"}, ["offline_access", "viewer"]),
        ({"id": "t1", "alias": "beta"}, ["offline_access", "tenant-admin"]),  # id wins over alias
        ({"name": "Beta"}, ["offline_access"]),  # no shared identifier with either tenant
    ],
)
def test_oidc_contract_matches_the_active_tenant_on_its_strongest_identifier(okta, monkeypatch, active, expected_roles):
    monkeypatch.setenv(CONTRACT_CLAIMS_ENV, "1")
    shared, _ = okta
    claims = _oidc_provider(shared).map_claims(
        _contract_payload(shared.issuer, active_tenant=active, tenants=_TWO_TENANTS)
    )
    assert claims.roles == expected_roles


# --- trust facts agree ------------------------------------------------------


def test_oidc_is_master_issuer_agrees_with_trust_domain(okta):
    shared, platform = okta
    provider = _oidc_provider(shared, platform)
    shared_claims = provider.verify_token(shared.access_token("editor"))
    platform_claims = provider.verify_token(platform.access_token("root"))

    assert provider.trust_domain(shared_claims) is TrustDomain.SHARED
    assert provider.is_master_issuer(shared_claims) is False
    assert provider.trust_domain(platform_claims) is TrustDomain.PLATFORM
    assert provider.is_master_issuer(platform_claims) is True


def test_oidc_trust_domain_classifies_unstamped_claims_by_issuer(okta):
    shared, platform = okta
    provider = _oidc_provider(shared, platform)
    unstamped = VerifiedClaims(subject="s", issuer=platform.issuer)
    assert provider.trust_domain(unstamped) is TrustDomain.PLATFORM
    assert provider.is_master_issuer(unstamped) is True
    assert provider.trust_domain(VerifiedClaims(subject="s", issuer="https://unknown.example/")) is TrustDomain.SHARED


# --- self-description -------------------------------------------------------


def test_oidc_self_description(okta):
    shared, platform = okta
    provider = _oidc_provider(shared, platform)
    assert provider.authorization_endpoint_url(IssuerRef(value="default")) == shared.url("authorize")
    assert provider.authorization_endpoint_url(IssuerRef(value="master")) == platform.url("authorize")
    assert provider.default_issuer_claim() == shared.issuer
    assert provider.default_issuer() == IssuerRef(value="default")
    assert provider.platform_issuer() == IssuerRef(value="master")


# --- auth0 without Management API credentials --------------------------------


@pytest.fixture
def auth0_without_directory(monkeypatch):
    fake = FakeOidcIssuer(_AUTH0, shape="auth0")
    monkeypatch.setattr("requests.get", fake.get)
    monkeypatch.setattr("requests.post", fake.post)
    settings = Auth0Settings.from_env(
        {
            "M8FLOW_OIDC_ISSUER": _AUTH0,
            "M8FLOW_OIDC_CLIENT_ID": fake.client_id,
            "M8FLOW_OIDC_CLIENT_SECRET": fake.client_secret,
            "M8FLOW_OIDC_AUDIENCES": fake.audience,
        }
    )
    return fake, Auth0Provider(settings)


def test_auth0_without_a_directory_declines_every_admin_capability(auth0_without_directory):
    _, provider = auth0_without_directory
    for name in _CAPABILITIES:
        with pytest.raises(CapabilityNotSupported):
            getattr(provider, name)
    assert AuthService(provider).capabilities() == dict.fromkeys(_CAPABILITIES, False)


def test_auth0_without_a_directory_has_token_only_directory_reads(auth0_without_directory):
    _, provider = auth0_without_directory
    with pytest.raises(UserNotFound):
        provider.get_user(username="editor", issuer=IssuerRef(value="default"))
    assert provider.search_users(query="ed", issuer=IssuerRef(value="default")) == []
    assert provider.list_memberships(username="editor") == []


def test_auth0_self_description(auth0_without_directory):
    fake, provider = auth0_without_directory
    assert provider.authorization_endpoint_url(IssuerRef(value="default")) == fake.url("authorize")
    assert provider.default_issuer_claim() == _AUTH0
    claims = provider.verify_token(fake.access_token("editor"))
    assert provider.trust_domain(claims) is TrustDomain.SHARED
    assert provider.is_master_issuer(claims) is False
