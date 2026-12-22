"""Tokens from OIDC providers other than Keycloak (Auth0 shape).

The m8flow backend can sign users in through any OIDC provider, and its "MCP Tools"
page forwards the user's own access token here. These tests pin that such a token is
verified against its issuer's JWKS, that tenants, roles and username are read from the
provider-neutral claims, and that Keycloak tokens are read exactly as before.
"""

from __future__ import annotations

import asyncio
import base64
import json

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from fastmcp.server.auth.providers.jwt import JWTVerifier, RSAKeyPair

import src.main as main
from src.auth.jwt_utils import username_from_claims
from src.auth.rbac import get_user_roles
from src.auth.tenant_selection import organization_memberships
from src.config import settings

AUTH0_ISSUER = "https://dev-x.us.auth0.com/"
AUDIENCE = "https://api.m8flow.local"
JWKS_URI = "https://dev-x.us.auth0.com/.well-known/jwks.json"
CONTRACT = "https://m8flow.io/claims"
KID = "test-key"


def _unsigned(claims: dict) -> str:
    def seg(data: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")

    return f"{seg({'alg': 'none'})}.{seg(claims)}.signature"


def _b64_uint(value: int) -> str:
    raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


@pytest.fixture(scope="module")
def key_pair() -> RSAKeyPair:
    return RSAKeyPair.generate()


@pytest.fixture
def auth0_idp(monkeypatch, key_pair):
    """Serve the Auth0 discovery document and JWKS without any network."""
    numbers = serialization.load_pem_public_key(key_pair.public_key.encode()).public_numbers()
    jwks = {
        "keys": [
            {
                "kty": "RSA",
                "kid": KID,
                "use": "sig",
                "alg": "RS256",
                "n": _b64_uint(numbers.n),
                "e": _b64_uint(numbers.e),
            }
        ]
    }
    discovery_requests: list[str] = []

    def fake_get(url, **kwargs):
        discovery_requests.append(url)
        if url == f"{AUTH0_ISSUER.rstrip('/')}/.well-known/openid-configuration":
            return httpx.Response(
                200, json={"issuer": AUTH0_ISSUER, "jwks_uri": JWKS_URI}, request=httpx.Request("GET", url)
            )
        return httpx.Response(404, request=httpx.Request("GET", url))

    async def fake_fetch_jwks(self):
        assert self.jwks_uri == JWKS_URI
        return jwks

    monkeypatch.setattr(httpx, "get", fake_get)
    monkeypatch.setattr(JWTVerifier, "_fetch_jwks", fake_fetch_jwks)
    monkeypatch.setattr(settings, "accepted_token_issuers", AUTH0_ISSUER)
    monkeypatch.setattr(settings, "accepted_token_audiences", AUDIENCE)
    return discovery_requests


def _verify(verifier, token: str):
    return asyncio.run(verifier.load_access_token(token))


# --------------------------------------------------------------------------- #
# Inbound verification (ACCEPTED_TOKEN_ISSUERS)
# --------------------------------------------------------------------------- #


def test_auth0_token_is_accepted_through_its_discovered_jwks(auth0_idp, key_pair):
    verifiers = main._build_issuer_token_verifiers()
    assert len(verifiers) == 1
    assert auth0_idp == ["https://dev-x.us.auth0.com/.well-known/openid-configuration"]

    token = key_pair.create_token(subject="auth0|42", issuer=AUTH0_ISSUER, audience=[AUDIENCE], kid=KID)
    assert _verify(verifiers[0], token) is not None


def test_token_from_an_unlisted_issuer_is_rejected(auth0_idp, key_pair):
    (verifier,) = main._build_issuer_token_verifiers()
    # Same signing key, so only the issuer check can reject it.
    token = key_pair.create_token(issuer="https://evil.example.com/", audience=[AUDIENCE], kid=KID)
    assert _verify(verifier, token) is None


def test_issuer_match_is_exact(auth0_idp, key_pair):
    """Auth0's issuer ends with "/"; the slash-less form is a different issuer."""
    (verifier,) = main._build_issuer_token_verifiers()
    token = key_pair.create_token(issuer=AUTH0_ISSUER.rstrip("/"), audience=[AUDIENCE], kid=KID)
    assert _verify(verifier, token) is None


def test_token_for_another_audience_is_rejected(auth0_idp, key_pair):
    (verifier,) = main._build_issuer_token_verifiers()
    token = key_pair.create_token(issuer=AUTH0_ISSUER, audience=["https://other.api"], kid=KID)
    assert _verify(verifier, token) is None


def test_audience_is_not_checked_when_unset(auth0_idp, key_pair, monkeypatch):
    monkeypatch.setattr(settings, "accepted_token_audiences", "")
    (verifier,) = main._build_issuer_token_verifiers()
    token = key_pair.create_token(issuer=AUTH0_ISSUER, audience=["https://other.api"], kid=KID)
    assert _verify(verifier, token) is not None


def test_no_issuer_verifiers_by_default(monkeypatch):
    monkeypatch.setattr(settings, "accepted_token_issuers", "")
    assert main._build_issuer_token_verifiers() == []


def test_unreachable_issuer_refuses_to_start_remote(auth0_idp, monkeypatch):
    monkeypatch.setattr(settings, "server_type", "remote")
    monkeypatch.setattr(settings, "accepted_token_issuers", "https://unreachable.example.com/")
    with pytest.raises(RuntimeError, match="Refusing to start"):
        main._build_issuer_token_verifiers()


def test_issuer_verifiers_compose_with_realm_verifiers(auth0_idp, monkeypatch):
    monkeypatch.setattr(settings, "accept_realm_tokens", True)
    monkeypatch.setattr(settings, "accepted_token_realms", "m8flow")
    verifiers = main._build_realm_token_verifiers() + main._build_issuer_token_verifiers()
    assert len(verifiers) == 2
    assert type(main._compose_auth(None, verifiers)).__name__ == "MultiAuth"


# --------------------------------------------------------------------------- #
# Tenant memberships
# --------------------------------------------------------------------------- #


def test_memberships_from_the_contract_claim():
    acme = {"id": "t-1", "alias": "acme", "name": "Acme"}
    globex = {"id": "t-2", "alias": "globex", "name": "Globex"}
    claims = {
        CONTRACT: {
            "v": 1,
            "active_tenant": acme,
            "tenants": [
                {"tenant": acme, "roles": [], "groups": [], "roles_complete": False},
                {"tenant": globex, "roles": [], "groups": [], "roles_complete": False},
            ],
            "tenants_complete": True,
        }
    }
    assert organization_memberships(claims) == [acme, globex]


def test_memberships_from_the_contract_active_tenant_alone():
    acme = {"id": "t-1", "alias": "acme", "name": "Acme"}
    claims = {CONTRACT: {"v": 1, "active_tenant": acme, "tenants": []}}
    assert organization_memberships(_unsigned(claims)) == [acme]


def test_unknown_contract_version_is_ignored():
    claims = {CONTRACT: {"v": 2, "active_tenant": {"id": "t-1", "alias": "acme"}}}
    assert organization_memberships(claims) == []


def test_memberships_from_auth0_org_claims():
    claims = {"org_id": "org_abc", "org_name": "acme"}
    assert organization_memberships(claims) == [{"alias": "acme", "id": "org_abc", "name": "acme"}]


def test_organization_claim_still_wins():
    claims = {
        "organization": {"acme": {"id": "kc-1"}},
        CONTRACT: {"v": 1, "active_tenant": {"id": "t-2", "alias": "globex"}},
        "org_id": "org_abc",
    }
    assert organization_memberships(claims) == [{"alias": "acme", "id": "kc-1", "name": None}]


def test_contract_claim_key_is_configurable(monkeypatch):
    monkeypatch.setattr(settings, "m8flow_contract_claim_key", "https://example.com/m8flow")
    claims = {"https://example.com/m8flow": {"v": 1, "active_tenant": {"id": "t-1", "alias": "acme"}}}
    assert organization_memberships(claims) == [{"alias": "acme", "id": "t-1", "name": None}]


# --------------------------------------------------------------------------- #
# Roles
# --------------------------------------------------------------------------- #


def test_roles_from_auth0_permissions():
    token = _unsigned({"iss": AUTH0_ISSUER, "permissions": ["m8flow:Editor", "read:things", "m8flow:"]})
    assert get_user_roles(token) == ["editor"]


def test_roles_from_the_contract_claim():
    token = _unsigned(
        {
            "iss": AUTH0_ISSUER,
            CONTRACT: {"v": 1, "tenants": [{"tenant": {"alias": "acme"}, "roles": ["reviewer"]}]},
        }
    )
    assert get_user_roles(token) == ["reviewer"]


def test_super_admin_from_permissions_is_ignored_for_an_untrusted_issuer(monkeypatch):
    monkeypatch.setattr(settings, "platform_token_issuers", "")
    token = _unsigned({"iss": AUTH0_ISSUER, "permissions": ["m8flow:super-admin", "m8flow:editor"]})
    assert get_user_roles(token) == ["editor"]


def test_super_admin_from_platform_roles_is_ignored_for_an_untrusted_issuer(monkeypatch):
    monkeypatch.setattr(settings, "platform_token_issuers", "")
    token = _unsigned({"iss": AUTH0_ISSUER, CONTRACT: {"v": 1, "platform_roles": ["super-admin"]}})
    assert get_user_roles(token) == []


def test_super_admin_from_permissions_is_honoured_for_a_platform_issuer(monkeypatch):
    monkeypatch.setattr(settings, "platform_token_issuers", AUTH0_ISSUER)
    token = _unsigned({"iss": AUTH0_ISSUER, "permissions": ["m8flow:super-admin"]})
    assert get_user_roles(token) == ["super-admin"]


def test_super_admin_from_permissions_is_honoured_for_the_master_realm(monkeypatch):
    monkeypatch.setattr(settings, "platform_token_issuers", "")
    monkeypatch.setattr(settings, "keycloak_url", "http://localhost:6842")
    token = _unsigned({"iss": "http://localhost:6842/realms/master", "permissions": ["m8flow:super-admin"]})
    assert get_user_roles(token) == ["super-admin"]


def test_keycloak_roles_ignore_permissions():
    """A token with Keycloak roles is read exactly as before."""
    token = _unsigned(
        {
            "iss": "http://localhost:6842/realms/m8flow",
            "realm_access": {"roles": ["editor"]},
            "permissions": ["m8flow:reviewer"],
        }
    )
    assert get_user_roles(token) == ["editor"]


def test_keycloak_super_admin_realm_role_is_unchanged(monkeypatch):
    monkeypatch.setattr(settings, "platform_token_issuers", "")
    token = _unsigned({"iss": "http://localhost:6842/realms/m8flow", "realm_access": {"roles": ["super-admin"]}})
    assert get_user_roles(token) == ["super-admin"]


# --------------------------------------------------------------------------- #
# Username
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "claims,expected",
    [
        ({"preferred_username": "editor", "https://m8flow.io/user": {"username": "x"}}, "editor"),
        ({"https://m8flow.io/user": {"username": "jane"}, "email": "j@x.io", "sub": "auth0|1"}, "jane"),
        ({"email": "j@x.io", "sub": "auth0|1"}, "j@x.io"),
        ({"sub": "auth0|1"}, "auth0|1"),
        ({}, None),
    ],
)
def test_username_fallbacks(claims, expected):
    assert username_from_claims(claims) == expected


# --------------------------------------------------------------------------- #
# Sign-in scopes
# --------------------------------------------------------------------------- #


def test_organization_scope_requested_from_keycloak_by_default(monkeypatch):
    monkeypatch.setattr(settings, "oidc_config_url", None)
    monkeypatch.setattr(settings, "organization_scope", "organization:*")
    assert "organization:*" in settings.auth_scopes_list


def test_organization_scope_not_requested_from_another_provider(monkeypatch):
    monkeypatch.setattr(settings, "oidc_config_url", "https://dev-x.us.auth0.com/.well-known/openid-configuration")
    monkeypatch.setattr(settings, "organization_scope", "organization:*")
    assert "organization:*" not in settings.auth_scopes_list
