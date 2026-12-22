"""Characterization pins for request authentication with real Keycloak-signed
tokens (seam 3) and the ``/v1.0/m8flow/session`` contract from the real
Keycloak provider (seam 4).

Unlike test_onboarding_and_tasks.py (which stubs ``verify_token``), these go
through the real ``KeycloakAuthProvider`` -> ``OidcClient`` path with only the
IdP's discovery/JWKS mocked at ``requests.get``. They pin TODAY's behaviour,
including what the gap report calls token confusion (G2): an ID token or a
token minted for another client in the realm is accepted as a bearer
credential on protected routes. A change that flips one on purpose updates
the pin in the same change and names the gap.
"""
from __future__ import annotations

import json
import time
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from m8flow_backend.auth import jwt_secret
from m8flow_backend.auth.tenant_context import SELECTED_TENANT_COOKIE_NAME
from m8flow_backend.identity import ensure_membership, ensure_tenant, ensure_user, sync_groups
from m8flow_backend.integrations.auth.keycloak.oidc import oidc_client
from m8flow_backend.integrations.auth.keycloak.settings import reset_keycloak_settings

_INTERNAL = "http://keycloak.internal"
_PUBLIC = "http://keycloak.public"
_REALM = "m8flow"
_ISSUER = f"{_PUBLIC}/realms/{_REALM}"
_CLIENT_ID = "m8flow-backend"
_SUBJECT = "kc-editor-1"


@pytest.fixture(autouse=True)
def _keycloak_env(monkeypatch):
    monkeypatch.setenv("KEYCLOAK_URL", _INTERNAL)
    monkeypatch.setenv("KEYCLOAK_HOSTNAME", _PUBLIC)
    monkeypatch.delenv("M8FLOW_AUTH_STRICT_ISSUERS", raising=False)
    monkeypatch.delenv("M8FLOW_KEYCLOAK_TRUSTED_REALMS", raising=False)
    reset_keycloak_settings()
    oidc_client.reset_cache()
    yield
    reset_keycloak_settings()
    oidc_client.reset_cache()


@pytest.fixture
def signing_key(monkeypatch):
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk.update({"kid": "kid-1", "alg": "RS256", "use": "sig"})

    class _Response:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    def _get(url, timeout=None, **kwargs):
        if url == f"{_INTERNAL}/realms/{_REALM}/.well-known/openid-configuration":
            return _Response({"jwks_uri": f"{_PUBLIC}/realms/{_REALM}/protocol/openid-connect/certs"})
        if url == f"{_INTERNAL}/realms/{_REALM}/protocol/openid-connect/certs":
            return _Response({"keys": [jwk]})
        raise AssertionError(f"unexpected IdP call {url}")

    monkeypatch.setattr("m8flow_backend.integrations.auth.base.oidc.requests.get", _get)
    return private_key


def _token(private_key, **claims: Any) -> str:
    now = int(time.time())
    payload: dict[str, Any] = {
        "iss": _ISSUER,
        "sub": _SUBJECT,
        "azp": _CLIENT_ID,
        "typ": "Bearer",
        "preferred_username": "editor",
        "iat": now,
        "exp": now + 3600,
    }
    payload.update(claims)
    payload = {key: value for key, value in payload.items() if value is not None}
    return jwt.encode(payload, private_key, algorithm="RS256", headers={"kid": "kid-1"})


@pytest.fixture
def editor(client, db_session):
    """An existing shared-realm editor in tenant t1, keyed the way a Keycloak
    login stores it (service = issuer, service_id = sub)."""
    from m8flow_core.services.authorization import ensure_v1_role

    tenant = ensure_tenant(db_session, tenant_id="t1", slug="t1")
    user = ensure_user(db_session, username="editor", service=_ISSUER, service_id=_SUBJECT)
    ensure_membership(db_session, user, tenant)
    sync_groups(db_session, user=user, group_identifiers=["t1:editor"], tenant_id="t1")
    ensure_v1_role(db_session, tenant_id="t1", role_name="user", user_ids=(user.id,))
    db_session.commit()
    client.set_cookie(SELECTED_TENANT_COOKIE_NAME, "t1")
    return user


def _protected_statuses(client, token: str) -> tuple[int, int]:
    headers = {"Authorization": f"Bearer {token}"}
    return (
        client.get("/v1.0/onboarding", headers=headers).status_code,
        client.get("/v1.0/tasks", headers=headers).status_code,
    )


def test_normal_access_token_is_accepted_on_protected_routes(client, editor, signing_key):
    assert _protected_statuses(client, _token(signing_key)) == (200, 200)


@pytest.mark.parametrize(
    "claims",
    [
        pytest.param({"typ": "ID", "aud": _CLIENT_ID, "nonce": "n"}, id="id-token-as-bearer"),
        pytest.param({"aud": "account", "azp": "another-client"}, id="other-client-aud-account"),
        pytest.param({"azp": None, "aud": None}, id="no-aud-no-azp"),
    ],
)
def test_token_confusion_cases_are_accepted_on_protected_routes_today(client, editor, signing_key, claims):
    # G2: each of these is expected to become 401 once access-token rules tighten.
    assert _protected_statuses(client, _token(signing_key, **claims)) == (200, 200)


@pytest.mark.parametrize(
    "claims",
    [
        pytest.param({"aud": "other", "azp": "other"}, id="foreign-audience"),
        pytest.param({"iss": "https://tenant.auth0.com/"}, id="non-keycloak-issuer"),
        pytest.param({"exp": int(time.time()) - 5}, id="expired"),
    ],
)
def test_tokens_failing_the_access_token_rules_are_unauthenticated(client, editor, signing_key, claims):
    assert _protected_statuses(client, _token(signing_key, **claims)) == (401, 401)


def test_token_signed_by_an_unknown_key_is_unauthenticated(client, editor, signing_key):
    del signing_key
    forged = _token(rsa.generate_private_key(public_exponent=65537, key_size=2048))

    assert _protected_statuses(client, forged) == (401, 401)


def test_hs256_token_carrying_a_keycloak_issuer_is_verified_with_the_host_secret(client, editor):
    # G9: the verification path is chosen from the token's alg header, not its
    # issuer. An HS256 token signed with the host secret is a host token even
    # when its iss names the Keycloak realm.
    from m8flow_backend.auth import encode_auth_token

    token = encode_auth_token(user=editor, extra={"iss": _ISSUER})
    assert jwt.get_unverified_header(token)["alg"] == "HS256"

    assert _protected_statuses(client, token) == (200, 200)


def test_hs256_token_signed_with_another_secret_is_unauthenticated(client, editor):
    token = jwt.encode(
        {"sub": f"service:{_ISSUER}::service_id:{_SUBJECT}", "iss": _ISSUER, "exp": int(time.time()) + 60},
        "x" * 32 if jwt_secret() != "x" * 32 else "y" * 32,
        algorithm="HS256",
    )

    assert _protected_statuses(client, token) == (401, 401)


def test_access_token_cookie_authenticates_when_no_bearer_header(client, editor, signing_key):
    client.set_cookie("access_token", _token(signing_key))

    assert client.get("/v1.0/onboarding").status_code == 200


def test_id_token_cookie_alone_does_not_authenticate_requests(client, editor, signing_key):
    # Request auth reads only the Bearer header and the access_token cookie.
    client.set_cookie("id_token", _token(signing_key, typ="ID", aud=_CLIENT_ID))

    assert client.get("/v1.0/onboarding").status_code == 401


# --- GET /v1.0/m8flow/session from the real Keycloak provider (seam 4) ------


def test_session_view_has_a_fixed_key_set_and_keycloak_reports_every_capability(client, signing_key):
    response = client.get("/v1.0/m8flow/session", headers={"Authorization": f"Bearer {_token(signing_key)}"})

    assert response.status_code == 200
    body = response.get_json()
    assert set(body) == {
        "subject",
        "username",
        "email",
        "trust_domain",
        "is_platform_session",
        "is_super_admin",
        "selected_tenant",
        "token_active_tenant",
        "switch_mode",
        "capabilities",
    }
    assert body["subject"] == _SUBJECT
    assert body["username"] == "editor"
    assert body["trust_domain"] == "shared"
    assert body["is_platform_session"] is False
    assert body["switch_mode"] == "remint"
    assert body["capabilities"] == {
        "user_admin": True,
        "tenant_admin": True,
        "group_admin": True,
        "role_admin": True,
        "directory_admin": True,
        "provisioning": True,
    }


def test_session_view_accepts_an_id_token_as_the_bearer(client, signing_key):
    # G2 on the /session endpoint too.
    token = _token(signing_key, typ="ID", aud=_CLIENT_ID, nonce="n")

    response = client.get("/v1.0/m8flow/session", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 200
    assert response.get_json()["subject"] == _SUBJECT


def test_session_view_reports_a_master_realm_token_as_a_platform_session(client, monkeypatch):
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk.update({"kid": "kid-1"})

    class _Response:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    def _get(url, timeout=None, **kwargs):
        if url.endswith("/.well-known/openid-configuration"):
            return _Response({"jwks_uri": f"{_PUBLIC}/realms/master/protocol/openid-connect/certs"})
        return _Response({"keys": [jwk]})

    monkeypatch.setattr("m8flow_backend.integrations.auth.base.oidc.requests.get", _get)
    token = _token(private_key, iss=f"{_PUBLIC}/realms/master", preferred_username="super-admin")

    response = client.get("/v1.0/m8flow/session", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 200
    body = response.get_json()
    assert body["is_platform_session"] is True
    assert body["trust_domain"] == "platform"
