"""Characterization pins for Keycloak client authentication (seam 6), at the
``requests.post`` boundary and the public functions of keycloak/client_auth.py.

Pins TODAY's behaviour the OIDC roadmap changes on purpose:
- G17: the Admin API token comes from the Resource Owner Password Credentials
  grant (master-realm admin username + password on ``admin-cli``).
- G10: the RFC 7523 client assertion has no ``kid``/``x5t#S256`` header and
  uses the realm issuer (internal base) as ``aud``.
Update the matching pin in the change that flips it, naming the gap.
"""
from __future__ import annotations

import datetime

import jwt
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import BestAvailableEncryption, pkcs12
from cryptography.x509.oid import NameOID

from m8flow_backend.integrations.auth.base.errors import ProviderUnavailable
from m8flow_backend.integrations.auth.keycloak import client_auth
from m8flow_backend.integrations.auth.keycloak.settings import reset_keycloak_settings

_INTERNAL = "http://keycloak.internal"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("KEYCLOAK_URL", _INTERNAL)
    monkeypatch.setenv("KEYCLOAK_HOSTNAME", "http://keycloak.public")
    monkeypatch.setenv("KEYCLOAK_ADMIN_USER", "kc-admin")
    monkeypatch.setenv("KEYCLOAK_ADMIN_PASSWORD", "kc-admin-pw")
    monkeypatch.setenv("M8FLOW_KEYCLOAK_SPOKE_CLIENT_ID", "m8flow-backend")
    reset_keycloak_settings()
    client_auth.reset_master_admin_token_cache()
    yield
    client_auth.reset_master_admin_token_cache()
    reset_keycloak_settings()


class _Response:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests

            raise requests.HTTPError(f"http {self.status_code}")

    def json(self):
        return self._payload


def test_admin_token_uses_the_password_grant_on_admin_cli(monkeypatch):
    calls = []

    def _post(url, data=None, headers=None, timeout=None):
        calls.append({"url": url, "data": dict(data), "headers": dict(headers)})
        return _Response({"access_token": "admin-token", "expires_in": 60})

    monkeypatch.setattr("m8flow_backend.integrations.auth.keycloak.client_auth.requests.post", _post)

    assert client_auth.fetch_master_admin_token() == "admin-token"
    assert calls == [
        {
            "url": f"{_INTERNAL}/realms/master/protocol/openid-connect/token",
            "data": {
                "grant_type": "password",
                "client_id": "admin-cli",
                "username": "kc-admin",
                "password": "kc-admin-pw",
            },
            "headers": {"Content-Type": "application/x-www-form-urlencoded"},
        }
    ]


def test_admin_token_requires_an_admin_password(monkeypatch):
    monkeypatch.setenv("KEYCLOAK_ADMIN_PASSWORD", "")
    monkeypatch.delenv("M8FLOW_KEYCLOAK_ADMIN_PASSWORD", raising=False)
    reset_keycloak_settings()
    monkeypatch.setattr(
        "m8flow_backend.integrations.auth.keycloak.client_auth.requests.post",
        lambda *a, **k: pytest.fail("must not call Keycloak without a password"),
    )

    with pytest.raises(ValueError, match="KEYCLOAK_ADMIN_PASSWORD"):
        client_auth.fetch_master_admin_token()


def test_admin_token_rejection_is_provider_unavailable(monkeypatch):
    monkeypatch.setattr(
        "m8flow_backend.integrations.auth.keycloak.client_auth.requests.post",
        lambda *a, **k: _Response({"error": "invalid_grant"}, status_code=401),
    )

    with pytest.raises(ProviderUnavailable, match="master admin token"):
        client_auth.fetch_master_admin_token()


@pytest.fixture
def keystore(tmp_path, monkeypatch):
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "m8flow-backend")])
    now = datetime.datetime.now(datetime.timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(private_key.public_key())
        .serial_number(1)
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(private_key, hashes.SHA256())
    )
    path = tmp_path / "keystore.p12"
    path.write_bytes(
        pkcs12.serialize_key_and_certificates(
            b"spoke", private_key, certificate, None, BestAvailableEncryption(b"ks-pw")
        )
    )
    monkeypatch.setenv("M8FLOW_KEYCLOAK_SPOKE_KEYSTORE_P12", str(path))
    monkeypatch.setenv("M8FLOW_KEYCLOAK_SPOKE_KEYSTORE_PASSWORD", "ks-pw")
    reset_keycloak_settings()
    return private_key


def test_client_assertion_has_no_key_id_headers_and_targets_the_internal_realm_issuer(keystore):
    assertion = client_auth.build_client_assertion_jwt("ignored-token-url", "spoke-1")

    header = jwt.get_unverified_header(assertion)
    assert header == {"alg": "RS256", "typ": "JWT"}
    payload = jwt.decode(assertion, keystore.public_key(), algorithms=["RS256"], audience=f"{_INTERNAL}/realms/spoke-1")
    assert payload["iss"] == payload["sub"] == "m8flow-backend"
    assert payload["exp"] - payload["iat"] == 60
    assert payload["jti"]


def test_client_assertion_requires_a_keystore_password(keystore, monkeypatch):
    monkeypatch.setenv("M8FLOW_KEYCLOAK_SPOKE_KEYSTORE_PASSWORD", "")
    reset_keycloak_settings()

    with pytest.raises(ValueError, match="KEYSTORE_PASSWORD"):
        client_auth.build_client_assertion_jwt("u", "spoke-1")


def test_spoke_certificate_pem_comes_from_the_keystore(keystore):
    pem = client_auth.spoke_certificate_pem()

    assert pem.startswith("-----BEGIN CERTIFICATE-----")
    loaded = x509.load_pem_x509_certificate(pem.encode())
    assert loaded.public_key().public_numbers() == keystore.public_key().public_numbers()
