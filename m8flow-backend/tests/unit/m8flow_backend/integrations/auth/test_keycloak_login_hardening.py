"""Keycloak's opt-in login hardening (``M8FLOW_AUTH_LOGIN_HARDENING``).

Off (the default), the sign-in transaction is byte-for-byte the original:
base64 dict-repr ``state``, a ``m8flow_oauth_nonce_<nonce>`` cookie, no
PKCE and no nonce at Keycloak. On, Keycloak gets the same transaction as
the generic provider. Seam: ``LoginFlow`` over ``KeycloakAuthProvider``.
"""
from __future__ import annotations

import ast
import base64
from urllib.parse import parse_qs, urlparse

import pytest

from m8flow_backend.integrations.auth.base.models import IssuerRef
from m8flow_backend.integrations.auth.core.login import LoginFlow, _decode_original_state
from m8flow_backend.integrations.auth.keycloak.oidc import oidc_client
from m8flow_backend.integrations.auth.keycloak.provider import KeycloakAuthProvider
from m8flow_backend.integrations.auth.keycloak.settings import LOGIN_HARDENING_ENV, reset_keycloak_settings

from tests.unit.m8flow_backend.integrations.auth.test_keycloak_behavior_pins import _CLIENT_ID, _PUBLIC, _settings


@pytest.fixture
def provider():
    reset_keycloak_settings()
    oidc_client.reset_cache()
    yield KeycloakAuthProvider(_settings())
    reset_keycloak_settings()
    oidc_client.reset_cache()


def test_hardening_is_off_by_default_and_the_original_transaction_is_unchanged(provider, monkeypatch):
    monkeypatch.delenv(LOGIN_HARDENING_ENV, raising=False)
    flow = LoginFlow(provider, secret="s")

    start = flow.begin(issuer=IssuerRef("m8flow"), redirect_uri="https://app/cb", return_to="/home")

    assert flow.hardened is False
    query = parse_qs(urlparse(start.url).query)
    assert set(query) == {"client_id", "redirect_uri", "response_type", "scope", "state"}
    state = ast.literal_eval(base64.b64decode(query["state"][0]).decode())
    assert state == {"authentication_identifier": "m8flow", "redirect_url": "/home", "nonce": state["nonce"]}
    assert start.cookie_name == f"m8flow_oauth_nonce_{state['nonce']}"
    assert start.cookie_value == state["nonce"]
    assert provider.build_logout_url(issuer=IssuerRef("m8flow")) == (
        f"{_PUBLIC}/realms/m8flow/protocol/openid-connect/logout"
    )


def test_the_original_mode_routes_any_realm_hint(provider, monkeypatch):
    monkeypatch.delenv(LOGIN_HARDENING_ENV, raising=False)
    assert LoginFlow(provider, secret="s").resolve_issuer("tenant-realm-7") == IssuerRef("tenant-realm-7")


def test_hardening_adds_pkce_a_nonce_and_a_signed_state(provider, monkeypatch):
    monkeypatch.setenv(LOGIN_HARDENING_ENV, "true")
    flow = LoginFlow(provider, secret="s")

    start = flow.begin(issuer=IssuerRef("m8flow"), redirect_uri="https://app/cb", return_to="/home")

    assert flow.hardened is True
    query = parse_qs(urlparse(start.url).query)
    assert query["code_challenge_method"] == ["S256"]
    assert query["nonce"][0]
    assert start.cookie_name.startswith("m8flow_login_")
    # Signed, not the original base64 dict repr.
    assert _decode_original_state(query["state"][0]) is None


def test_hardening_only_accepts_known_realm_hints(provider, monkeypatch):
    monkeypatch.setenv(LOGIN_HARDENING_ENV, "1")
    flow = LoginFlow(provider, secret="s")

    assert flow.resolve_issuer("master") == IssuerRef("master")
    assert flow.resolve_issuer("not-a-trusted-realm") == IssuerRef("m8flow")


def test_hardened_logout_names_the_client(provider, monkeypatch):
    monkeypatch.setenv(LOGIN_HARDENING_ENV, "1")

    url = provider.build_logout_url(issuer=IssuerRef("m8flow"), redirect_uri="https://app/")

    assert parse_qs(urlparse(url).query) == {"client_id": [_CLIENT_ID], "post_logout_redirect_uri": ["https://app/"]}
