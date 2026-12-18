"""Pins for what the OIDC-engine adapters share: the claim-mapping sequence
(generic ``oidc`` and ``auth0``, including the introspection path) and the
exact authorize/logout URLs each one builds.

They drive providers only through the ``AuthProvider`` interface, so they keep
passing when the generic provider takes over the claim sequence and the engine
takes over URL building.
"""
from __future__ import annotations

import pytest

from m8flow_backend.integrations.auth.auth0.provider import Auth0Provider
from m8flow_backend.integrations.auth.auth0.settings import Auth0Settings
from m8flow_backend.integrations.auth.base.errors import TokenInvalid
from m8flow_backend.integrations.auth.base.models import IssuerRef, TenantRef, TrustDomain
from m8flow_backend.integrations.auth.core.contract import CONTRACT_CLAIMS_ENV, DEFAULT_CONTRACT_CLAIM_KEY
from m8flow_backend.integrations.auth.oidc.claims import ClaimMapping
from m8flow_backend.integrations.auth.oidc.provider import OidcProvider
from m8flow_backend.integrations.auth.oidc.settings import IssuerConfig, OidcSettings
from m8flow_backend.integrations.auth.testing.fake_oidc_issuer import FakeOidcIssuer

_OKTA = "https://acme.okta.example/oauth2/default"
_PLATFORM = "https://admin.okta.example/oauth2/default"
_AUTH0 = "https://acme.auth0.example/"
_NS = "https://m8flow.io"


@pytest.fixture
def fakes(monkeypatch):
    shared = FakeOidcIssuer(_OKTA, shape="okta")
    platform = FakeOidcIssuer(_PLATFORM, shape="okta", end_session=False)
    by_base = {shared.base: shared, platform.base: platform}

    def _route(url: str) -> FakeOidcIssuer:
        return next(fake for base, fake in by_base.items() if url.startswith(base))

    monkeypatch.setattr("requests.get", lambda url, **kw: _route(url).get(url, **kw))
    monkeypatch.setattr("requests.post", lambda url, **kw: _route(url).post(url, **kw))
    return shared, platform


def _two_issuers(shared: FakeOidcIssuer, platform: FakeOidcIssuer, **shared_config) -> OidcProvider:
    return OidcProvider(
        OidcSettings(
            issuers=(
                IssuerConfig(
                    key="default",
                    issuer=shared.issuer,
                    client_id=shared.client_id,
                    client_secret=shared.client_secret,
                    audiences=(shared.audience,),
                    scopes=("openid", "email", "offline_access"),
                    authorize_params={"audience": shared.audience},
                    **shared_config,
                ),
                IssuerConfig(
                    key="master",
                    issuer=platform.issuer,
                    client_id="ops-client",
                    client_secret=platform.client_secret,
                    audiences=(platform.audience,),
                    trust_domain=TrustDomain.PLATFORM,
                ),
            ),
            claims=ClaimMapping(),
            default_tenant=TenantRef(alias="m8flow"),
        )
    )


# --- exact URLs: per-issuer scopes, parameters and logout ---------------------


def test_each_issuer_gets_its_own_scopes_client_and_parameters(fakes):
    shared, platform = fakes
    provider = _two_issuers(shared, platform)

    assert provider.build_login_url(redirect_uri="https://app/cb", state="s1", issuer=IssuerRef("default")) == (
        f"{shared.url('authorize')}?client_id=m8flow-client&redirect_uri=https%3A%2F%2Fapp%2Fcb&response_type=code"
        "&scope=openid+email+offline_access&state=s1&audience=https%3A%2F%2Fapi.m8flow.example"
    )
    assert provider.build_login_url(
        redirect_uri="https://app/cb", state="s2", issuer=IssuerRef("master"), prompt="login"
    ) == (
        f"{platform.url('authorize')}?client_id=ops-client&redirect_uri=https%3A%2F%2Fapp%2Fcb&response_type=code"
        "&scope=openid+email+profile&state=s2&prompt=login"
    )


def test_logout_names_the_issuers_client_first_and_falls_back_to_local_logout(fakes):
    shared, platform = fakes
    provider = _two_issuers(shared, platform)

    assert provider.build_logout_url(issuer=IssuerRef("default"), redirect_uri="https://app/", id_token_hint="h") == (
        f"{shared.url('logout')}?client_id=m8flow-client&id_token_hint=h"
        "&post_logout_redirect_uri=https%3A%2F%2Fapp%2F"
    )
    assert provider.build_logout_url(issuer=IssuerRef("default")) == f"{shared.url('logout')}?client_id=m8flow-client"
    # The platform issuer advertises no end-session endpoint.
    assert provider.build_logout_url(issuer=IssuerRef("master"), redirect_uri="https://app/") == "https://app/"
    assert provider.build_logout_url(issuer=IssuerRef("master")) == "/"


def test_an_untrusted_issuer_is_named_in_the_providers_own_words(fakes):
    shared, platform = fakes
    provider = _two_issuers(shared, platform)

    with pytest.raises(TokenInvalid, match="^Token issuer is not a configured OIDC issuer$"):
        provider.verify_token(shared.access_token("editor", iss="https://evil.example/"))


# --- claim sequence: JWT and introspection paths agree ------------------------


@pytest.mark.parametrize("validation", ["jwt", "introspection"])
def test_both_validation_paths_map_claims_and_apply_the_trust_policy(fakes, monkeypatch, validation):
    shared, platform = fakes
    monkeypatch.setenv(CONTRACT_CLAIMS_ENV, "true")
    provider = _two_issuers(shared, platform, token_validation=validation)
    extra = {
        "roles": ["super-admin", "editor"],
        DEFAULT_CONTRACT_CLAIM_KEY: {
            "v": 1,
            "active_tenant": {"id": "t1", "alias": "acme"},
            "tenants": [{"tenant": {"id": "t1", "alias": "acme"}, "roles": ["reviewer"]}],
        },
    }
    token = shared.opaque_token("editor", **extra) if validation == "introspection" else shared.access_token("editor", **extra)

    claims = provider.verify_token(token)

    assert claims.username == "editor"
    assert claims.trust_domain is TrustDomain.SHARED
    assert "super-admin" not in claims.roles, "a shared issuer never grants super-admin"
    assert claims.roles == ["editor", "reviewer"]
    assert claims.active_tenant_ref == TenantRef(id="t1", alias="acme")


@pytest.fixture
def auth0(monkeypatch):
    fake = FakeOidcIssuer(_AUTH0, shape="auth0")
    monkeypatch.setattr("requests.get", fake.get)
    monkeypatch.setattr("requests.post", fake.post)
    env = {
        "M8FLOW_OIDC_ISSUER": _AUTH0,
        "M8FLOW_OIDC_CLIENT_ID": fake.client_id,
        "M8FLOW_OIDC_CLIENT_SECRET": fake.client_secret,
        "M8FLOW_OIDC_AUDIENCES": fake.audience,
    }
    return fake, Auth0Provider(Auth0Settings.from_env(env))


def test_auth0_reads_its_contract_claim_whatever_the_global_flag(auth0, monkeypatch):
    """The m8flow Auth0 Action always emits the contract claim, so Auth0 reads
    it under its own namespace even with ``M8FLOW_AUTH_CONTRACT_CLAIMS`` off."""
    fake, provider = auth0
    monkeypatch.delenv(CONTRACT_CLAIMS_ENV, raising=False)
    tenant = {"id": "t-9", "alias": "acme"}
    token = fake.access_token(
        "ana",
        permissions=["m8flow:editor"],
        **{f"{_NS}/claims": {"v": 1, "active_tenant": tenant, "tenants": [{"tenant": tenant, "groups": ["Designers"]}]}},
    )

    claims = provider.verify_token(token)

    assert claims.active_tenant_ref == TenantRef(id="t-9", alias="acme")
    assert [(m.tenant_ref.id, m.roles, m.groups, m.roles_complete) for m in claims.memberships] == [
        ("t-9", ["editor"], ["Designers"], True)
    ]
    assert claims.roles == ["editor"]


def test_auth0_login_and_logout_urls(auth0):
    fake, provider = auth0

    assert provider.build_login_url(redirect_uri="https://app/cb", state="s", issuer=IssuerRef("default")) == (
        f"{fake.url('authorize')}?client_id=m8flow-client&redirect_uri=https%3A%2F%2Fapp%2Fcb&response_type=code"
        "&scope=openid+email+profile+offline_access&state=s&audience=https%3A%2F%2Fapi.m8flow.example"
    )
    assert provider.build_logout_url(issuer=IssuerRef("default"), redirect_uri="https://app/") == (
        f"{fake.url('logout')}?client_id=m8flow-client&post_logout_redirect_uri=https%3A%2F%2Fapp%2F"
    )
