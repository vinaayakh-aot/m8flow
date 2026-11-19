"""Opt-in Keycloak Admin API service account (client_credentials grant).
Without it, the password grant pinned in test_client_auth_pins.py is used
unchanged."""
from __future__ import annotations

import logging

import pytest

from m8flow_backend.integrations.auth.keycloak import client_auth
from m8flow_backend.integrations.auth.keycloak.settings import reset_keycloak_settings

_INTERNAL = "http://keycloak.internal"


class _Response:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


@pytest.fixture
def token_endpoint(monkeypatch):
    monkeypatch.setenv("KEYCLOAK_URL", _INTERNAL)
    monkeypatch.setenv("KEYCLOAK_ADMIN_USER", "kc-admin")
    monkeypatch.setenv("KEYCLOAK_ADMIN_PASSWORD", "kc-admin-pw")
    calls = []

    def _post(url, data=None, headers=None, timeout=None):
        calls.append({"url": url, "data": dict(data)})
        return _Response({"access_token": f"token-{len(calls)}", "expires_in": 60})

    monkeypatch.setattr("m8flow_backend.integrations.auth.keycloak.client_auth.requests.post", _post)
    client_auth.reset_master_admin_token_cache()
    yield calls
    client_auth.reset_master_admin_token_cache()
    reset_keycloak_settings()


def test_configured_service_account_uses_client_credentials_and_no_password(monkeypatch, token_endpoint):
    monkeypatch.setenv("M8FLOW_KEYCLOAK_ADMIN_CLIENT_ID", "m8flow-admin")
    monkeypatch.setenv("M8FLOW_KEYCLOAK_ADMIN_CLIENT_SECRET", "svc-secret")
    monkeypatch.setenv("KEYCLOAK_ADMIN_PASSWORD", "")
    reset_keycloak_settings()

    assert client_auth.fetch_master_admin_token() == "token-1"
    assert token_endpoint == [
        {
            "url": f"{_INTERNAL}/realms/master/protocol/openid-connect/token",
            "data": {"grant_type": "client_credentials", "client_id": "m8flow-admin", "client_secret": "svc-secret"},
        }
    ]


def test_half_configured_service_account_keeps_the_password_grant(monkeypatch, token_endpoint):
    monkeypatch.setenv("M8FLOW_KEYCLOAK_ADMIN_CLIENT_ID", "m8flow-admin")
    reset_keycloak_settings()

    client_auth.fetch_master_admin_token()

    assert token_endpoint[0]["data"]["grant_type"] == "password"


def test_password_grant_logs_a_deprecation_warning_once(monkeypatch, token_endpoint, caplog):
    reset_keycloak_settings()
    monkeypatch.setattr(client_auth, "_password_grant_warned", type(client_auth._password_grant_warned)())

    with caplog.at_level(logging.WARNING, logger=client_auth.__name__):
        client_auth.fetch_master_admin_token()
        client_auth.reset_master_admin_token_cache()
        client_auth.fetch_master_admin_token()

    warnings = [r for r in caplog.records if "deprecated password grant" in r.getMessage()]
    assert len(warnings) == 1
    assert len(token_endpoint) == 2
