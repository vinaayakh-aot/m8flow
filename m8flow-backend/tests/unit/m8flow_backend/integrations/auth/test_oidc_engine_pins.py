"""Characterization pins for ``OidcClient.verify_access_token`` (seam 1).

These pin TODAY's behaviour of the OIDC token-verification engine with the
identity provider mocked at the HTTP boundary (``requests.get``), so the
auth-provider OIDC roadmap (.scratch/auth-provider-oidc/) cannot change it
silently. Several pins record behaviour the gap report calls a defect
(ID token accepted as an access token, ``aud=account`` accepted, ``use=enc``
keys used, no clock-skew leeway, RS256 only). When a later change flips one
on purpose, update the pin in the same change and name the gap (G2, G4, G9).
"""
from __future__ import annotations

import json
import time
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from jwt.algorithms import ECAlgorithm, RSAAlgorithm

from m8flow_backend.integrations.auth.base.errors import ProviderUnavailable, TokenInvalid
from m8flow_backend.integrations.auth.keycloak.jwks import reset_jwks_cache
from m8flow_backend.integrations.auth.keycloak.oidc import oidc_client
from m8flow_backend.integrations.auth.keycloak.settings import reset_keycloak_settings

_INTERNAL = "http://keycloak.internal"
_PUBLIC = "http://keycloak.public"
_CLIENT_ID = "m8flow-backend"
_REALM = "m8flow"
_ISSUER = f"{_PUBLIC}/realms/{_REALM}"


@pytest.fixture(autouse=True)
def _keycloak_env(monkeypatch):
    monkeypatch.setenv("KEYCLOAK_URL", _INTERNAL)
    monkeypatch.setenv("KEYCLOAK_HOSTNAME", _PUBLIC)
    monkeypatch.delenv("M8FLOW_AUTH_STRICT_ISSUERS", raising=False)
    monkeypatch.delenv("M8FLOW_KEYCLOAK_TRUSTED_REALMS", raising=False)
    reset_jwks_cache()
    reset_keycloak_settings()
    yield
    reset_jwks_cache()
    reset_keycloak_settings()


def _rsa_key(kid: str = "kid-1", **extra: str):
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk.update({"kid": kid, "alg": "RS256", "use": "sig"})
    jwk.update(extra)
    return private_key, jwk


def _token(private_key, *, kid: str | None = "kid-1", alg: str = "RS256", **claims: Any) -> str:
    now = int(time.time())
    payload: dict[str, Any] = {
        "sub": "user-1",
        "iss": _ISSUER,
        "azp": _CLIENT_ID,
        "preferred_username": "editor",
        "iat": now,
        "exp": now + 3600,
    }
    payload.update(claims)
    payload = {key: value for key, value in payload.items() if value is not None}
    headers = {"kid": kid} if kid is not None else {}
    return jwt.encode(payload, private_key, algorithm=alg, headers=headers)


class _Response:
    def __init__(self, payload: Any, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"http {self.status_code}")

    def json(self):
        return self._payload


class _FakeIdp:
    """Discovery + JWKS for any realm on the configured Keycloak host. Records
    every URL fetched so pins can assert on fetch counts and targets."""

    def __init__(self, keys: list[dict[str, Any]], *, jwks_uri_base: str = _PUBLIC):
        self.keys = keys
        self.jwks_uri_base = jwks_uri_base
        self.discovery: dict[str, Any] | None = None
        self.discovery_status = 200
        self.jwks_payload: Any = None
        self.fetched: list[str] = []

    def get(self, url: str, timeout=None):
        del timeout
        self.fetched.append(url)
        if url.endswith("/.well-known/openid-configuration"):
            realm = url.split("/realms/")[1].split("/")[0]
            document = self.discovery if self.discovery is not None else {
                "jwks_uri": f"{self.jwks_uri_base}/realms/{realm}/protocol/openid-connect/certs"
            }
            return _Response(document, self.discovery_status)
        if url.endswith("/protocol/openid-connect/certs"):
            payload = self.jwks_payload if self.jwks_payload is not None else {"keys": list(self.keys)}
            return _Response(payload)
        raise AssertionError(f"unexpected url {url}")


@pytest.fixture
def idp(monkeypatch):
    private_key, jwk = _rsa_key()
    fake = _FakeIdp([jwk])
    fake.private_key = private_key  # type: ignore[attr-defined]
    monkeypatch.setattr("m8flow_backend.integrations.auth.base.oidc.requests.get", fake.get)
    return fake


# --- accepted today ---------------------------------------------------------


def test_valid_access_token_returns_the_verified_payload(idp):
    payload = oidc_client.verify_access_token(_token(idp.private_key, sub="abc", email="e@x.test"))

    assert payload["sub"] == "abc"
    assert payload["email"] == "e@x.test"
    assert payload["iss"] == _ISSUER


def test_discovery_is_fetched_from_the_internal_base_and_jwks_uri_is_internalized(idp):
    oidc_client.verify_access_token(_token(idp.private_key))

    assert idp.fetched == [
        f"{_INTERNAL}/realms/{_REALM}/.well-known/openid-configuration",
        f"{_INTERNAL}/realms/{_REALM}/protocol/openid-connect/certs",
    ]


def test_jwks_is_cached_per_realm_between_verifications(idp):
    oidc_client.verify_access_token(_token(idp.private_key))
    oidc_client.verify_access_token(_token(idp.private_key, sub="other"))

    assert len(idp.fetched) == 2


@pytest.mark.parametrize(
    "claims",
    [
        # G2: an ID token (aud = client_id, typ = ID) passes the access-token rules.
        pytest.param({"aud": _CLIENT_ID, "azp": _CLIENT_ID, "typ": "ID", "nonce": "n"}, id="id-token"),
        # G2: Keycloak adds "account" to tokens minted for other clients in the realm.
        pytest.param({"aud": "account", "azp": "some-other-client"}, id="other-client-aud-account"),
        pytest.param({"aud": ["other-api", "account"], "azp": "some-other-client"}, id="aud-list-with-account"),
        # G2: neither aud nor azp is accepted unless strict mode is on.
        pytest.param({"azp": None}, id="no-aud-no-azp"),
        # No typ check of any kind today (RFC 9068 at+jwt not required either).
        pytest.param({"typ": "Refresh"}, id="typ-refresh"),
    ],
)
def test_token_confusion_cases_are_accepted_today(idp, claims):
    payload = oidc_client.verify_access_token(_token(idp.private_key, **claims))

    assert payload["sub"] == "user-1"


def test_internal_issuer_base_is_accepted(idp):
    payload = oidc_client.verify_access_token(_token(idp.private_key, iss=f"{_INTERNAL}/realms/{_REALM}"))

    assert payload["iss"] == f"{_INTERNAL}/realms/{_REALM}"


def test_any_realm_on_the_keycloak_host_is_trusted_by_default(idp):
    payload = oidc_client.verify_access_token(_token(idp.private_key, iss=f"{_PUBLIC}/realms/spoke-7"))

    assert payload["iss"] == f"{_PUBLIC}/realms/spoke-7"
    assert idp.fetched[0] == f"{_INTERNAL}/realms/spoke-7/.well-known/openid-configuration"


def test_token_without_kid_uses_the_first_rsa_key(idp):
    payload = oidc_client.verify_access_token(_token(idp.private_key, kid=None))

    assert payload["sub"] == "user-1"


def test_jwk_use_enc_is_not_filtered_out(monkeypatch):
    # G9: JWK ``use`` and ``alg`` are ignored when selecting the key.
    private_key, jwk = _rsa_key(use="enc", alg="RSA-OAEP")
    fake = _FakeIdp([jwk])
    monkeypatch.setattr("m8flow_backend.integrations.auth.base.oidc.requests.get", fake.get)

    assert oidc_client.verify_access_token(_token(private_key))["sub"] == "user-1"


def test_unknown_kid_forces_one_jwks_refetch_and_accepts_a_rotated_key(monkeypatch):
    old_private, old_jwk = _rsa_key("old")
    new_private, new_jwk = _rsa_key("new")
    fake = _FakeIdp([old_jwk])
    monkeypatch.setattr("m8flow_backend.integrations.auth.base.oidc.requests.get", fake.get)
    oidc_client.verify_access_token(_token(old_private, kid="old"))
    fake.keys = [old_jwk, new_jwk]

    payload = oidc_client.verify_access_token(_token(new_private, kid="new"))

    assert payload["sub"] == "user-1"
    # 2 for the first verify, 2 more for the forced refetch.
    assert len(fake.fetched) == 4


# --- rejected today -------------------------------------------------------


def _assert_invalid(token: str, message: str) -> None:
    with pytest.raises(TokenInvalid) as excinfo:
        oidc_client.verify_access_token(token)
    assert str(excinfo.value) == message


@pytest.mark.parametrize(
    ("iss", "message"),
    [
        ("https://tenant.auth0.com/", "Token issuer is not a configured Keycloak realm"),
        ("http://evil.example/realms/m8flow", "Token issuer is not a configured Keycloak realm"),
        (f"{_PUBLIC}/not-a-realm-path", "Token issuer is not a configured Keycloak realm"),
        (None, "Token issuer is not a configured Keycloak realm"),
    ],
)
def test_issuers_that_are_not_realms_on_the_keycloak_host_are_rejected_before_any_fetch(idp, iss, message):
    _assert_invalid(_token(idp.private_key, iss=iss), message)

    assert idp.fetched == []


def test_strict_mode_rejects_untrusted_realms_and_accepts_trusted_ones(idp, monkeypatch):
    monkeypatch.setenv("M8FLOW_AUTH_STRICT_ISSUERS", "true")
    monkeypatch.setenv("M8FLOW_KEYCLOAK_TRUSTED_REALMS", "spoke-ok")
    reset_keycloak_settings()

    _assert_invalid(
        _token(idp.private_key, iss=f"{_PUBLIC}/realms/spoke-7"),
        "Token issuer is not a configured Keycloak realm",
    )
    assert oidc_client.verify_access_token(_token(idp.private_key, iss=f"{_PUBLIC}/realms/spoke-ok"))["sub"]


def test_strict_mode_rejects_a_token_without_aud_or_azp(idp, monkeypatch):
    monkeypatch.setenv("M8FLOW_AUTH_STRICT_ISSUERS", "true")
    reset_keycloak_settings()

    _assert_invalid(_token(idp.private_key, azp=None), "Token audience does not match the configured client")


@pytest.mark.parametrize(
    "claims",
    [{"aud": "other", "azp": None}, {"azp": "other"}, {"aud": ["other"], "azp": "other"}],
)
def test_audience_naming_neither_the_client_nor_account_is_rejected(idp, claims):
    _assert_invalid(_token(idp.private_key, **claims), "Token audience does not match the configured client")


def test_hs256_token_with_a_keycloak_issuer_is_rejected_by_the_engine(idp):
    token = jwt.encode(
        {"sub": "x", "iss": _ISSUER, "exp": int(time.time()) + 60}, "s" * 32, algorithm="HS256"
    )

    _assert_invalid(token, "Unsupported token algorithm 'HS256'")
    assert idp.fetched == []


def test_es256_token_is_rejected_as_an_unsupported_algorithm(idp):
    # G9: only RS256 is accepted.
    ec_private = ec.generate_private_key(ec.SECP256R1())

    _assert_invalid(_token(ec_private, alg="ES256"), "Unsupported token algorithm 'ES256'")


def test_ec_only_jwks_has_no_usable_key(monkeypatch):
    # G9: _signing_key builds RSA keys only, so an EC JWK is never a candidate.
    private_key, _ = _rsa_key()
    ec_jwk = json.loads(ECAlgorithm.to_jwk(ec.generate_private_key(ec.SECP256R1()).public_key()))
    ec_jwk["kid"] = "kid-1"
    fake = _FakeIdp([ec_jwk])
    monkeypatch.setattr("m8flow_backend.integrations.auth.base.oidc.requests.get", fake.get)

    _assert_invalid(_token(private_key), "Token signing key was not found in JWKS")
    assert len(fake.fetched) == 4  # cached fetch + one forced refetch, then give up


def test_unknown_kid_after_refetch_is_rejected(idp):
    _assert_invalid(_token(idp.private_key, kid="missing"), "Token signing key was not found in JWKS")
    assert len(idp.fetched) == 4


def test_token_signed_by_another_key_fails_signature_verification(idp):
    other_private, _ = _rsa_key()

    _assert_invalid(_token(other_private), "Token signature verification failed")


def test_token_without_kid_is_checked_against_the_first_key_only(monkeypatch):
    first_private, first_jwk = _rsa_key("a")
    second_private, second_jwk = _rsa_key("b")
    del first_private
    fake = _FakeIdp([first_jwk, second_jwk])
    monkeypatch.setattr("m8flow_backend.integrations.auth.base.oidc.requests.get", fake.get)

    _assert_invalid(_token(second_private, kid=None), "Token signature verification failed")


def test_expired_token_is_rejected(idp):
    now = int(time.time())

    _assert_invalid(_token(idp.private_key, iat=now - 7200, exp=now - 3600), "Token has expired")


def test_token_expired_by_a_few_seconds_is_rejected_without_leeway(idp):
    # G9: no clock-skew leeway is configured.
    _assert_invalid(_token(idp.private_key, exp=int(time.time()) - 5), "Token has expired")


def test_token_without_exp_is_rejected(idp):
    _assert_invalid(_token(idp.private_key, exp=None), "Token signature verification failed")


@pytest.mark.parametrize("token", ["", "not-a-jwt", "a.b", "a.b.c"])
def test_malformed_tokens_are_rejected_before_any_fetch(idp, token):
    _assert_invalid(token, "Token is malformed")
    assert idp.fetched == []


# --- identity provider unavailable -----------------------------------------


def test_discovery_http_error_is_provider_unavailable(idp):
    idp.discovery_status = 500

    with pytest.raises(ProviderUnavailable, match="Could not fetch JWKS for realm 'm8flow'"):
        oidc_client.verify_access_token(_token(idp.private_key))


def test_discovery_without_jwks_uri_is_provider_unavailable(idp):
    idp.discovery = {"issuer": _ISSUER}

    with pytest.raises(ProviderUnavailable, match="omitted jwks_uri"):
        oidc_client.verify_access_token(_token(idp.private_key))


@pytest.mark.parametrize("jwks", [{"keys": "nope"}, ["not", "a", "dict"], {}])
def test_malformed_jwks_is_provider_unavailable(idp, jwks):
    idp.jwks_payload = jwks

    with pytest.raises(ProviderUnavailable, match="is malformed"):
        oidc_client.verify_access_token(_token(idp.private_key))


def test_discovery_issuer_is_not_compared_with_the_token_issuer(idp):
    # G4: OIDC Discovery §4.3 issuer equality is not checked.
    idp.discovery = {
        "issuer": "https://somewhere-else.example/",
        "jwks_uri": f"{_PUBLIC}/realms/{_REALM}/protocol/openid-connect/certs",
    }

    assert oidc_client.verify_access_token(_token(idp.private_key))["sub"] == "user-1"
