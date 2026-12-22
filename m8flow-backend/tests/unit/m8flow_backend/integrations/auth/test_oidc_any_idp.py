"""The generic ``oidc`` provider against IdP behaviours beyond the common
case: ID tokens without Keycloak's ``typ``, Cognito access tokens with no
``aud``, Google-style opaque tokens checked through userinfo, access tokens
without profile claims, unverified email, refresh-token scopes, public
clients, back-channel URLs, JWKS hardening and ``x5c``-only keys.

Seam: ``OidcProvider`` (``verify_token``, ``build_login_url``,
``exchange_code``) and ``OidcSettings``, with ``FakeOidcIssuer`` as the IdP.
"""
from __future__ import annotations

import base64
import datetime
from urllib.parse import parse_qs, urlparse

import pytest

from m8flow_backend.integrations.auth.base.errors import TokenInvalid
from m8flow_backend.integrations.auth.base.models import IssuerRef, TenantRef, TrustDomain
from m8flow_backend.integrations.auth.core.login import LoginComplete, LoginFlow, LoginRestart, pkce_challenge
from m8flow_backend.integrations.auth.oidc.claims import ClaimMapping
from m8flow_backend.integrations.auth.oidc.provider import OidcProvider
from m8flow_backend.integrations.auth.oidc.settings import IssuerConfig, OidcConfigurationError, OidcSettings
from m8flow_backend.integrations.auth.testing.fake_oidc_issuer import FakeOidcIssuer

_OKTA = "https://acme.okta.example/oauth2/default"
_SECRET = "test-signing-secret"


def _install(monkeypatch, fake: FakeOidcIssuer, *, internal: str | None = None) -> None:
    origin = "{0.scheme}://{0.netloc}".format(urlparse(fake.base))

    def route(url: str) -> str:
        if internal and url.startswith(internal):
            return origin + url[len(internal):]
        assert url.startswith(fake.base), f"unexpected IdP call {url}"
        return url

    monkeypatch.setattr("requests.get", lambda url, **kw: fake.get(route(url), **kw))
    monkeypatch.setattr("requests.post", lambda url, **kw: fake.post(route(url), **kw))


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
            claims=claims or ClaimMapping.preset("okta"),
            default_tenant=TenantRef(alias="m8flow", name="m8flow"),
        )
    )


@pytest.fixture
def okta(monkeypatch):
    fake = FakeOidcIssuer(_OKTA, shape="okta")
    _install(monkeypatch, fake)
    return fake


# --- ID tokens are never bearer tokens ----------------------------------------


@pytest.mark.parametrize(
    "id_token_claims",
    [
        {"typ": None, "nonce": "n"},  # most IdPs: no typ claim, but a nonce
        {"typ": None, "nonce": None, "at_hash": "abc"},
        {"typ": None, "nonce": None, "token_use": "id"},  # Cognito
    ],
)
def test_an_id_token_is_refused_even_without_keycloaks_typ_claim(okta, id_token_claims):
    """When no API audience is configured the client id is accepted, so an
    ID token's ``aud`` passes; the ID-token-only claims must stop it."""
    provider = _provider(okta, audiences=())
    token = okta.id_token("editor", **id_token_claims)

    with pytest.raises(TokenInvalid):
        provider.verify_token(token)


# --- Cognito: access tokens with client_id, no aud -------------------------------


def test_a_cognito_access_token_is_accepted_only_when_the_issuer_opts_in(okta):
    token = okta.access_token("editor", aud=None, client_id=okta.client_id, token_use="access")

    with pytest.raises(TokenInvalid):
        _provider(okta).verify_token(token)
    assert _provider(okta, accept_client_id_claim=True).verify_token(token).username == "editor"


def test_the_client_id_fallback_never_accepts_another_clients_token(okta):
    token = okta.access_token("editor", aud=None, client_id="someone-else", token_use="access")

    with pytest.raises(TokenInvalid):
        _provider(okta, accept_client_id_claim=True).verify_token(token)


# --- Google: opaque tokens checked through tokeninfo + userinfo -------------------


def test_an_opaque_token_is_validated_through_tokeninfo_and_userinfo(okta):
    provider = _provider(okta, token_validation="userinfo", tokeninfo_endpoint=okta.url("tokeninfo"))
    token = okta.opaque_token("editor")

    claims = provider.verify_token(token)

    assert claims.subject == "sub-editor"
    assert claims.username == "editor"
    assert claims.email == "editor@example.test"
    assert claims.issuer == okta.issuer


def test_an_opaque_token_issued_to_another_client_is_refused(okta):
    provider = _provider(okta, token_validation="userinfo", tokeninfo_endpoint=okta.url("tokeninfo"))
    token = okta.opaque_token("editor", aud="another-app", client_id="another-app")

    with pytest.raises(TokenInvalid):
        provider.verify_token(token)


def test_a_revoked_opaque_token_is_refused(okta):
    provider = _provider(okta, token_validation="userinfo", tokeninfo_endpoint=okta.url("tokeninfo"))
    token = okta.opaque_token("editor")
    okta.revoke(token)

    with pytest.raises(TokenInvalid):
        provider.verify_token(token)


def test_userinfo_validation_needs_a_tokeninfo_endpoint():
    with pytest.raises(OidcConfigurationError):
        OidcSettings.from_env(
            {
                "M8FLOW_OIDC_ISSUER": _OKTA,
                "M8FLOW_OIDC_CLIENT_ID": "c",
                "M8FLOW_OIDC_TOKEN_VALIDATION": "userinfo",
            }
        )


# --- missing profile claims -------------------------------------------------------


def test_missing_username_and_email_are_filled_from_userinfo_when_enabled(okta):
    token = okta.access_token("editor", preferred_username=None, email=None)

    plain = _provider(okta).verify_token(token)
    enriched = _provider(okta, userinfo_enrichment=True).verify_token(token)

    assert (plain.username, plain.email) == ("sub-editor", None)
    assert (enriched.username, enriched.email) == ("editor", "editor@example.test")


def test_userinfo_for_another_subject_is_ignored(okta):
    okta.userinfo_claims = {"sub": "someone-else", "email": "attacker@example.test"}
    token = okta.access_token("editor", email=None)

    claims = _provider(okta, userinfo_enrichment=True).verify_token(token)

    assert claims.email is None


def test_an_unverified_email_is_never_used(okta):
    claims = ClaimMapping(username_claims=("email", "sub")).to_verified_claims(
        {"sub": "s1", "iss": _OKTA, "email": "ceo@victim.example", "email_verified": False},
        issuer_key="default",
        trust_domain=TrustDomain.SHARED,
    )

    assert claims.email is None
    assert claims.username == "s1"


# --- G1 at the claim mapping ----------------------------------------------------


def test_a_token_without_a_tenant_belongs_to_the_default_tenant_with_its_roles(okta):
    claims = _provider(okta).verify_token(okta.access_token("editor", groups=["editor"]))

    assert [m.tenant_ref.alias for m in claims.memberships] == ["m8flow"]
    assert claims.memberships[0].roles == ["editor"]
    assert claims.active_tenant_ref == TenantRef(alias="m8flow", name="m8flow")


def test_a_platform_issuer_token_is_not_placed_in_the_default_tenant(okta):
    provider = _provider(okta, trust_domain=TrustDomain.PLATFORM)

    claims = provider.verify_token(okta.access_token("root", groups=["super-admin"]))

    assert claims.memberships == []


# --- authorization request ----------------------------------------------------------


def test_offline_access_is_requested_when_the_idp_supports_it(monkeypatch):
    fake = FakeOidcIssuer(_OKTA, shape="okta", scopes_supported=["openid", "email", "profile", "offline_access"])
    _install(monkeypatch, fake)

    url = _provider(fake).build_login_url(redirect_uri="https://app/cb", state="s", issuer=IssuerRef("default"))

    assert parse_qs(urlparse(url).query)["scope"] == ["openid email profile offline_access"]
    url = _provider(fake, request_offline_access=False).build_login_url(
        redirect_uri="https://app/cb", state="s", issuer=IssuerRef("default")
    )
    assert "offline_access" not in parse_qs(urlparse(url).query)["scope"][0]


def test_openid_is_always_requested(okta):
    url = _provider(okta, scopes=("email",)).build_login_url(
        redirect_uri="https://app/cb", state="s", issuer=IssuerRef("default")
    )

    assert parse_qs(urlparse(url).query)["scope"] == ["openid email"]


# --- the login transaction against a public client ----------------------------------


def test_a_public_client_signs_in_with_pkce_and_no_secret(monkeypatch):
    fake = FakeOidcIssuer(_OKTA, shape="okta", client_secret="")
    _install(monkeypatch, fake)
    flow = LoginFlow(_provider(fake), secret=_SECRET)

    start = flow.begin(issuer=IssuerRef("default"), redirect_uri="https://app/cb", return_to="/home")
    state, code = fake.authorize(start.url, "editor")
    result = flow.complete(
        params={"state": state, "code": code}, cookies={start.cookie_name: start.cookie_value}, redirect_uri="https://app/cb"
    )

    assert isinstance(result, LoginComplete)
    assert result.return_to == "/home"
    token_call = [c for c in fake.calls if c["method"] == "POST"][-1]
    assert "client_secret" not in token_call["data"] and "Authorization" not in token_call["headers"]
    assert token_call["data"]["client_id"] == fake.client_id


def test_the_login_flow_restarts_once_then_refuses(okta):
    flow = LoginFlow(_provider(okta), secret=_SECRET)
    start = flow.begin(issuer=IssuerRef("default"), redirect_uri="https://app/cb", return_to="/x")
    state, code = okta.authorize(start.url, "editor")

    restart = flow.complete(params={"state": state, "code": code}, cookies={}, redirect_uri="https://app/cb")
    assert isinstance(restart, LoginRestart) and restart.return_to == "/x"

    again = flow.begin(issuer=restart.issuer, redirect_uri="https://app/cb", return_to="/x", restarted=True)
    state, code = okta.authorize(again.url, "editor")
    from m8flow_backend.integrations.auth.core.login import LoginError

    with pytest.raises(LoginError):
        flow.complete(params={"state": state, "code": code}, cookies={}, redirect_uri="https://app/cb")


def test_a_transaction_cookie_from_another_attempt_is_refused(okta):
    flow = LoginFlow(_provider(okta), secret=_SECRET)
    first = flow.begin(issuer=IssuerRef("default"), redirect_uri="https://app/cb", return_to="/")
    second = flow.begin(issuer=IssuerRef("default"), redirect_uri="https://app/cb", return_to="/")
    state, code = okta.authorize(first.url, "editor")

    result = flow.complete(
        params={"state": state, "code": code},
        cookies={first.cookie_name: second.cookie_value},
        redirect_uri="https://app/cb",
    )

    assert isinstance(result, LoginRestart)


def test_pkce_challenge_matches_rfc_7636_appendix_b():
    assert pkce_challenge("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk") == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


# --- back-channel URLs, JWKS hardening, x5c -------------------------------------------


def test_back_channel_calls_use_the_internal_base_url(monkeypatch):
    fake = FakeOidcIssuer("https://auth.example/application/o/m8flow/", shape="okta")
    _install(monkeypatch, fake, internal="http://authentik:9000")
    provider = _provider(fake, internal_base_url="http://authentik:9000")

    login = provider.build_login_url(redirect_uri="https://app/cb", state="s", issuer=IssuerRef("default"))
    provider.verify_token(fake.access_token("editor"))
    provider.exchange_code(code=fake.issue_code("editor"), redirect_uri="https://app/cb", issuer=IssuerRef("default"))
    internal_calls = [c for c in fake.calls if c["url"] != fake.discovery_url]
    assert internal_calls and all(c["url"].startswith(fake.base) for c in internal_calls)

    assert login.startswith("https://auth.example/")  # the browser still goes to the public URL
    assert provider._client.policy("default").token_endpoint.startswith("http://authentik:9000/")
    assert provider._client.policy("default").jwks_uri.startswith("http://authentik:9000/")


def test_unknown_kids_trigger_at_most_one_jwks_refetch_per_cooldown(okta):
    provider = _provider(okta)
    provider.verify_token(okta.access_token("editor"))
    before = sum(1 for c in okta.calls if c["url"] == okta.url("jwks"))

    for _ in range(5):
        with pytest.raises(TokenInvalid):
            provider.verify_token(okta.sign({"iss": okta.issuer, "sub": "x", "exp": 9999999999}, kid="unknown"))

    assert sum(1 for c in okta.calls if c["url"] == okta.url("jwks")) - before == 1


def test_a_jwks_key_published_only_as_an_x5c_certificate_is_used(okta):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.x509.oid import NameOID

    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "idp")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(okta._private_key.public_key())
        .serial_number(1)
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(okta._private_key, hashes.SHA256())
    )
    okta.jwks = {
        "keys": [
            {
                "kty": "RSA",
                "kid": "fake-kid-1",
                "use": "sig",
                "x5c": [base64.b64encode(cert.public_bytes(serialization.Encoding.DER)).decode()],
            }
        ]
    }

    assert _provider(okta).verify_token(okta.access_token("editor")).username == "editor"
