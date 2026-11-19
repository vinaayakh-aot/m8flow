"""Behaviour of the generic, configuration-only ``oidc`` provider against a
``FakeOidcIssuer`` (Auth0-, Entra- and Okta-shaped). Seam: the
``AuthProvider`` interface (``verify_token``, ``build_login_url``,
``exchange_code``, ``refresh``, ``build_logout_url``) plus
``OidcSettings.from_env``.
"""
from __future__ import annotations

import base64
import time
from urllib.parse import parse_qs, urlparse

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from m8flow_backend.integrations.auth.base.errors import ProviderUnavailable, TokenInvalid, UserNotFound
from m8flow_backend.integrations.auth.base.models import IssuerRef, TenantRef, TrustDomain
from m8flow_backend.integrations.auth.core import AuthService, SwitchMode
from m8flow_backend.integrations.auth.oidc.claims import ClaimMapping
from m8flow_backend.integrations.auth.oidc.provider import OidcProvider
from m8flow_backend.integrations.auth.oidc.settings import (
    IssuerConfig,
    OidcConfigurationError,
    OidcSettings,
)
from m8flow_backend.integrations.auth.testing.fake_oidc_issuer import FakeOidcIssuer

_AUTH0 = "https://acme.auth0.example/"
_OKTA = "https://acme.okta.example/oauth2/default"
_ENTRA_TEMPLATE = "https://login.microsoftonline.example/{tenantid}/v2.0"


def _install(monkeypatch, *issuers: FakeOidcIssuer) -> None:
    by_prefix = {fake.base: fake for fake in issuers}

    def _route(url: str):
        for base, fake in by_prefix.items():
            if url.startswith(base):
                return fake
        raise AssertionError(f"unexpected IdP call {url}")

    monkeypatch.setattr("requests.get", lambda url, **kw: _route(url).get(url, **kw))
    monkeypatch.setattr("requests.post", lambda url, **kw: _route(url).post(url, **kw))


def _provider(fake: FakeOidcIssuer, *, claims: ClaimMapping | None = None, **config) -> OidcProvider:
    values = {
        "key": "default",
        "issuer": fake.issuer,
        "client_id": fake.client_id,
        "client_secret": fake.client_secret,
        "audiences": (fake.audience,),
        **config,
    }
    return OidcProvider(
        OidcSettings(
            issuers=(IssuerConfig(**values),),
            claims=claims or ClaimMapping(),
            default_tenant=TenantRef(alias="m8flow", name="m8flow"),
        )
    )


@pytest.fixture
def okta(monkeypatch):
    fake = FakeOidcIssuer(_OKTA, shape="okta")
    _install(monkeypatch, fake)
    return fake


# --- access-token rules ------------------------------------------------------


def test_access_token_for_the_configured_audience_is_accepted(okta):
    claims = _provider(okta).verify_token(okta.access_token("editor"))

    assert claims.username == "editor"
    assert claims.subject == "sub-editor"
    assert claims.issuer == _OKTA
    assert claims.issuer_key == "default"
    assert claims.trust_domain is TrustDomain.SHARED
    assert claims.memberships_complete is True


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"aud": "https://other-api.example"}, "Token audience does not match the configured client"),
        ({"aud": None}, "Token audience does not match the configured client"),
        ({"aud": "m8flow-client", "typ": "ID"}, "Token audience does not match the configured client"),
        ({"iss": "https://evil.example/"}, "Token issuer is not a configured OIDC issuer"),
        ({"exp": int(time.time()) - 600}, "Token has expired"),
    ],
)
def test_access_tokens_failing_the_rules_are_rejected(okta, overrides, message):
    with pytest.raises(TokenInvalid) as excinfo:
        _provider(okta).verify_token(okta.access_token("editor", **overrides))
    assert str(excinfo.value) == message


def test_an_id_token_is_not_accepted_as_an_access_token(okta):
    with pytest.raises(TokenInvalid):
        _provider(okta).verify_token(okta.id_token("editor"))


def test_small_clock_skew_is_tolerated_by_default_leeway(okta):
    claims = _provider(okta).verify_token(okta.access_token("editor", exp=int(time.time()) - 20))

    assert claims.username == "editor"


def test_hs256_token_with_the_issuer_is_rejected(okta):
    token = jwt.encode({"iss": _OKTA, "sub": "x", "aud": okta.audience, "exp": int(time.time()) + 60}, "s" * 32)

    with pytest.raises(TokenInvalid, match="Unsupported token algorithm 'HS256'"):
        _provider(okta).verify_token(token)


def test_es256_issuer_is_supported(monkeypatch):
    fake = FakeOidcIssuer(_OKTA, shape="okta", algorithm="ES256")
    _install(monkeypatch, fake)

    assert _provider(fake).verify_token(fake.access_token("editor")).username == "editor"


def test_keys_marked_for_encryption_are_never_used_to_verify(okta):
    okta.jwks["keys"][0]["use"] = "enc"

    with pytest.raises(TokenInvalid, match="signing key was not found"):
        _provider(okta).verify_token(okta.access_token("editor"))


def test_discovery_issuer_must_equal_the_configured_issuer(monkeypatch):
    fake = FakeOidcIssuer(_OKTA, shape="okta", discovery_issuer_override="https://elsewhere.example/")
    _install(monkeypatch, fake)

    with pytest.raises(ProviderUnavailable, match="does not match configured"):
        _provider(fake).verify_token(fake.access_token("editor"))


def test_super_admin_from_a_shared_issuer_is_dropped_but_kept_from_the_platform_issuer(monkeypatch):
    shared = FakeOidcIssuer(_OKTA, shape="okta")
    platform = FakeOidcIssuer("https://admin.okta.example/oauth2/default", shape="okta")
    _install(monkeypatch, shared, platform)
    provider = OidcProvider(
        OidcSettings(
            issuers=(
                IssuerConfig(key="default", issuer=shared.issuer, client_id="m8flow-client",
                             client_secret="m8flow-secret", audiences=(shared.audience,)),
                IssuerConfig(key="master", issuer=platform.issuer, client_id="m8flow-client",
                             client_secret="m8flow-secret", audiences=(platform.audience,),
                             trust_domain=TrustDomain.PLATFORM),
            ),
            claims=ClaimMapping(),
            default_tenant=TenantRef(alias="m8flow"),
        )
    )

    shared_claims = provider.verify_token(shared.access_token("mallory", roles=["super-admin"]))
    platform_claims = provider.verify_token(platform.access_token("root", roles=["super-admin"]))

    assert "super-admin" not in shared_claims.roles
    assert "super-admin" in platform_claims.roles
    assert AuthService(provider).is_platform_session(platform_claims) is True
    assert provider.default_issuer() == IssuerRef(value="default")
    assert provider.known_issuers() == (IssuerRef(value="default"), IssuerRef(value="master"))


# --- Entra-style multi-tenant issuer template ------------------------------------


def test_issuer_template_accepts_allowed_tenants_only(monkeypatch):
    allowed = FakeOidcIssuer("https://login.microsoftonline.example/tid-allowed/v2.0", shape="entra")
    other = FakeOidcIssuer("https://login.microsoftonline.example/tid-other/v2.0", shape="entra")
    common = FakeOidcIssuer(_ENTRA_TEMPLATE.replace("{tenantid}", "common"), shape="entra")
    # Entra's multi-tenant discovery document names the template itself as issuer.
    common.discovery_issuer_override = _ENTRA_TEMPLATE
    common.jwks = allowed.jwks
    _install(monkeypatch, common)
    provider = _provider(
        allowed,
        claims=ClaimMapping.preset("entra"),
        issuer=_ENTRA_TEMPLATE,
        discovery_url=common.discovery_url,
        allowed_tenants=("tid-allowed",),
    )

    claims = provider.verify_token(allowed.access_token("ana", tid="tid-allowed", roles=["editor"]))
    assert claims.issuer == allowed.issuer
    assert claims.active_tenant_ref == TenantRef(id="tid-allowed", alias="tid-allowed")
    assert claims.memberships[0].roles == ["editor"]

    with pytest.raises(TokenInvalid, match="not a configured OIDC issuer"):
        provider.verify_token(other.access_token("eve", tid="tid-other"))


# --- login, code exchange, refresh, logout --------------------------------------


def test_login_url_comes_from_discovery_with_configured_scopes_and_params(okta):
    provider = _provider(okta, scopes=("openid", "email", "offline_access"), authorize_params={"audience": okta.audience})

    url = urlparse(provider.build_login_url(redirect_uri="https://app/cb", state="s1", issuer=IssuerRef("default")))

    assert f"{url.scheme}://{url.netloc}{url.path}" == okta.url("authorize")
    assert parse_qs(url.query) == {
        "client_id": [okta.client_id],
        "redirect_uri": ["https://app/cb"],
        "response_type": ["code"],
        "scope": ["openid email offline_access"],
        "state": ["s1"],
        "audience": [okta.audience],
    }


def test_unknown_issuer_key_falls_back_to_the_default_issuer(okta):
    url = _provider(okta).build_login_url(redirect_uri="https://app/cb", state="s", issuer=IssuerRef("../evil"))

    assert url.startswith(okta.url("authorize") + "?")


@pytest.mark.parametrize(
    ("advertised", "configured", "expected"),
    [
        (["client_secret_basic", "client_secret_post"], None, "basic"),
        (None, None, "basic"),
        (["client_secret_post"], None, "post"),
        (["client_secret_basic"], "client_secret_post", "post"),
    ],
)
def test_client_authentication_method_follows_discovery_or_configuration(monkeypatch, advertised, configured, expected):
    fake = FakeOidcIssuer(_AUTH0, shape="auth0", auth_methods=advertised)
    _install(monkeypatch, fake)
    provider = _provider(fake, client_auth=configured)

    tokens = provider.exchange_code(code=fake.issue_code("editor"), redirect_uri="https://app/cb", issuer=IssuerRef("default"))

    call = [c for c in fake.calls if c["method"] == "POST"][-1]
    assert call["url"] == fake.url("token")
    if expected == "basic":
        user, _, password = base64.b64decode(call["headers"]["Authorization"][6:]).decode().partition(":")
        assert (user, password) == (fake.client_id, fake.client_secret)
        assert "client_secret" not in call["data"]
    else:
        assert "Authorization" not in call["headers"]
        assert call["data"]["client_secret"] == fake.client_secret
    assert provider.verify_token(tokens.access_token).username == "editor"


def test_private_key_jwt_client_assertion_has_a_kid_and_targets_the_token_endpoint(monkeypatch, tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path = tmp_path / "client.pem"
    path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    fake = FakeOidcIssuer(_AUTH0, shape="auth0", auth_methods=["private_key_jwt"], client_assertion_key=key.public_key())
    _install(monkeypatch, fake)
    provider = _provider(fake, client_secret="", private_key_path=str(path), private_key_id="key-2026")

    tokens = provider.exchange_code(code=fake.issue_code("editor"), redirect_uri="https://app/cb", issuer=IssuerRef("default"))

    assertion = [c for c in fake.calls if c["method"] == "POST"][-1]["data"]["client_assertion"]
    assert jwt.get_unverified_header(assertion)["kid"] == "key-2026"
    assert jwt.decode(assertion, key.public_key(), algorithms=["RS256"], audience=fake.url("token"))["iss"] == fake.client_id
    assert tokens.refresh_token


def test_refresh_returns_new_tokens(okta):
    provider = _provider(okta)
    first = provider.exchange_code(code=okta.issue_code("editor"), redirect_uri="https://app/cb", issuer=IssuerRef("default"))

    refreshed = provider.refresh(refresh_token=first.refresh_token, issuer=IssuerRef("default"))

    assert refreshed.access_token != first.access_token
    assert provider.verify_token(refreshed.access_token).username == "editor"


def test_logout_uses_the_end_session_endpoint_with_client_id(okta):
    url = urlparse(
        _provider(okta).build_logout_url(issuer=IssuerRef("default"), redirect_uri="https://app/", id_token_hint="h")
    )

    assert f"{url.scheme}://{url.netloc}{url.path}" == okta.url("logout")
    assert parse_qs(url.query) == {
        "client_id": [okta.client_id],
        "id_token_hint": ["h"],
        "post_logout_redirect_uri": ["https://app/"],
    }


def test_logout_without_an_end_session_endpoint_is_local_only(monkeypatch):
    fake = FakeOidcIssuer(_OKTA, shape="okta", end_session=False)
    _install(monkeypatch, fake)

    assert _provider(fake).build_logout_url(issuer=IssuerRef("default"), redirect_uri="https://app/") == "https://app/"


# --- introspection strategy -------------------------------------------------


def test_opaque_tokens_are_validated_by_introspection_and_cached(okta):
    provider = _provider(okta, token_validation="introspection")
    token = okta.opaque_token("editor")

    first = provider.verify_token(token)
    second = provider.verify_token(token)

    assert first.username == second.username == "editor"
    assert first.issuer == _OKTA
    introspections = [c for c in okta.calls if c["method"] == "POST" and c["url"] == okta.url("introspect")]
    assert len(introspections) == 1
    assert introspections[0]["data"]["token_type_hint"] == "access_token"


@pytest.mark.parametrize(
    "overrides",
    [
        {"active": False},
        {"client_id": "another-app", "aud": "https://another-api.example"},
        {"exp": int(time.time()) - 600},
        {"iss": "https://evil.example/"},
    ],
)
def test_inactive_foreign_expired_or_wrong_issuer_introspection_results_are_rejected(okta, overrides):
    provider = _provider(okta, token_validation="introspection")

    with pytest.raises(TokenInvalid):
        provider.verify_token(okta.opaque_token("editor", **overrides))


def test_a_token_revoked_at_the_idp_fails_once_the_cache_window_passes(okta):
    provider = _provider(okta, token_validation="introspection", introspection_cache_seconds=0)
    token = okta.opaque_token("editor")
    assert provider.verify_token(token).username == "editor"

    okta.revoke(token)

    with pytest.raises(TokenInvalid, match="not active"):
        provider.verify_token(token)


def test_opaque_tokens_are_malformed_without_an_introspection_issuer(okta):
    with pytest.raises(TokenInvalid, match="malformed"):
        _provider(okta).verify_token("opaque-value")


# --- topology facts and the absent directory ------------------------------------


def test_the_oidc_provider_has_no_directory_and_switches_tenants_by_cookie(okta):
    provider = _provider(okta)

    assert provider.switch_mode is SwitchMode.COOKIE_ONLY
    assert AuthService(provider).capabilities() == dict.fromkeys(
        ("user_admin", "tenant_admin", "group_admin", "role_admin", "directory_admin", "provisioning"), False
    )
    assert provider.list_memberships(username="editor") == []
    assert provider.search_users(query="e", issuer=IssuerRef("default")) == []
    with pytest.raises(UserNotFound):
        provider.get_user(username="editor", issuer=IssuerRef("default"))
    assert provider.default_tenant_ref() == TenantRef(alias="m8flow", name="m8flow")
    assert provider.default_issuer_claim() == _OKTA
    assert provider.authorization_endpoint_url(IssuerRef("default")) == okta.url("authorize")


# --- claim presets (golden payloads) ---------------------------------------------


@pytest.mark.parametrize(
    ("preset", "payload", "username", "roles", "tenant"),
    [
        (
            "auth0",
            {"nickname": "ana", "org_id": "org_123", "org_name": "Acme", "permissions": ["editor"]},
            "ana",
            ["editor"],
            TenantRef(id="org_123", alias="org_123", name="Acme"),
        ),
        (
            "entra",
            {"upn": "ana@acme.example", "tid": "tid-1", "roles": ["reviewer"], "groups": ["g-1"]},
            "ana@acme.example",
            ["reviewer", "g-1"],
            TenantRef(id="tid-1", alias="tid-1"),
        ),
        ("okta", {"preferred_username": "ana", "groups": ["Everyone", "viewer"]}, "ana", ["Everyone", "viewer"], None),
        ("google", {"email": "ana@acme.example", "hd": "acme.example"}, "ana@acme.example", [], TenantRef(id="acme.example", alias="acme.example")),
        (
            "keycloak",
            {"preferred_username": "ana", "realm_access": {"roles": ["editor"]}, "organization": {"acme": {"id": "o1"}}},
            "ana",
            ["editor"],
            TenantRef(id="o1", alias="acme"),
        ),
    ],
)
def test_claim_presets_map_each_idp_shape(preset, payload, username, roles, tenant):
    claims = ClaimMapping.preset(preset).to_verified_claims(
        {"iss": "https://idp.example/", "sub": "s1", **payload}, issuer_key="default", trust_domain=TrustDomain.SHARED
    )

    assert claims.username == username
    assert claims.roles == roles
    assert claims.active_tenant_ref == tenant
    if tenant is not None:
        assert claims.memberships[0].roles_complete is True


def test_role_map_translates_idp_role_names_to_m8flow_roles():
    mapping = ClaimMapping.from_env({"M8FLOW_OIDC_ROLE_MAP": "Admins=tenant-admin;Writers=editor", "M8FLOW_OIDC_TENANT_CLAIM": "org"})

    claims = mapping.to_verified_claims(
        {"iss": "i", "sub": "s", "roles": ["Admins", "Writers", "Other"], "org": "acme"},
        issuer_key="default",
        trust_domain=TrustDomain.SHARED,
    )

    assert claims.roles == ["tenant-admin", "editor", "Other"]
    assert claims.memberships[0].roles == ["tenant-admin", "editor", "Other"]


# --- settings ------------------------------------------------------------------


def test_single_issuer_settings_from_env_with_a_platform_issuer():
    settings = OidcSettings.from_env(
        {
            "M8FLOW_OIDC_ISSUER": _OKTA,
            "M8FLOW_OIDC_CLIENT_ID": "cid",
            "M8FLOW_OIDC_CLIENT_SECRET": "sec",
            "M8FLOW_OIDC_AUDIENCES": "api://m8flow",
            "M8FLOW_OIDC_AUTHORIZE_PARAMS": "audience=api://m8flow&organization=org_1",
            "M8FLOW_OIDC_PLATFORM_ISSUER": "https://admin.okta.example/oauth2/default",
            "M8FLOW_OIDC_CLAIM_PRESET": "okta",
            "M8FLOW_OIDC_DEFAULT_TENANT": "acme",
        }
    )

    primary, platform = settings.issuers
    assert (primary.key, primary.client_id, primary.audiences) == ("default", "cid", ("api://m8flow",))
    assert dict(primary.authorize_params) == {"audience": "api://m8flow", "organization": "org_1"}
    assert (platform.key, platform.trust_domain, platform.client_id) == ("master", TrustDomain.PLATFORM, "cid")
    assert settings.default_tenant == TenantRef(alias="acme", name="acme")
    assert settings.claims == ClaimMapping.preset("okta")


def test_issuers_json_replaces_single_issuer_settings():
    settings = OidcSettings.from_env(
        {
            "M8FLOW_OIDC_ISSUER": "ignored",
            "M8FLOW_OIDC_ISSUERS": '[{"key": "acme", "issuer": "https://a.example/", "client_id": "c",'
            ' "scopes": "openid email", "token_validation": "introspection"}]',
        }
    )

    [config] = settings.issuers
    assert (config.key, config.scopes, config.token_validation) == ("acme", ("openid", "email"), "introspection")


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({}, "M8FLOW_OIDC_ISSUER"),
        ({"M8FLOW_OIDC_ISSUER": _OKTA, "M8FLOW_OIDC_CLIENT_ID": "c", "M8FLOW_OIDC_ALGORITHMS": "HS256"}, "Unsafe"),
        ({"M8FLOW_OIDC_ISSUER": _OKTA, "M8FLOW_OIDC_CLIENT_ID": "c", "M8FLOW_OIDC_CLIENT_AUTH": "magic"}, "client_auth"),
        ({"M8FLOW_OIDC_ISSUER": _ENTRA_TEMPLATE, "M8FLOW_OIDC_CLIENT_ID": "c"}, "allowed_tenants"),
        ({"M8FLOW_OIDC_ISSUERS": '[{"key": "a", "issuer": "i", "client_id": "c", "colour": "red"}]'}, "Unknown"),
        ({"M8FLOW_OIDC_ISSUERS": "not json"}, "valid JSON"),
    ],
)
def test_invalid_settings_fail_fast(env, message):
    with pytest.raises(OidcConfigurationError, match=message):
        OidcSettings.from_env(env)
