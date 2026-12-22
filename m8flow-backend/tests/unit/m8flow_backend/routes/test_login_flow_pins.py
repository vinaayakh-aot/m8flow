"""Characterization pins for the browser login routes (seam 2):
``GET /v1.0/login``, ``GET /v1.0/login_return``, ``POST /v1.0/refresh`` and
``GET /v1.0/logout``, through the Flask test client with the identity
provider mocked at the HTTP boundary (``requests.get`` / ``requests.post``).

They pin TODAY's observable behaviour so the auth-provider OIDC roadmap
(.scratch/auth-provider-oidc/) cannot change it silently. Several pins record
behaviour the gap report calls a defect (no nonce/PKCE on the authorize
request, the ``iss`` callback parameter ignored, the refreshed ID token
stored unchecked, logout trusting the ``authentication_identifier`` query
parameter, no revocation). A change that flips one on purpose updates the pin
in the same change and names the gap (G3, G14, G15, G18).

Complements test_login_controller.py, which already pins cookie names, the
nonce-cookie restart flow and error codes; nothing here repeats those.
"""
from __future__ import annotations

import base64
import json
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from m8flow_backend.integrations.auth.keycloak.oidc import oidc_client
from m8flow_backend.integrations.auth.keycloak.settings import reset_keycloak_settings

_INTERNAL = "http://keycloak.internal"
_PUBLIC = "http://keycloak.public"
_REALM = "m8flow"
_CLIENT_ID = "m8flow-backend"
_REDIRECT = "http://localhost:6853/"


@pytest.fixture(autouse=True)
def _keycloak_env(monkeypatch):
    monkeypatch.setenv("KEYCLOAK_URL", _INTERNAL)
    monkeypatch.setenv("KEYCLOAK_HOSTNAME", _PUBLIC)
    monkeypatch.setenv("M8FLOW_KEYCLOAK_SPOKE_CLIENT_SECRET", "spoke-secret")
    monkeypatch.delenv("M8FLOW_AUTH_STRICT_ISSUERS", raising=False)
    monkeypatch.delenv("M8FLOW_KEYCLOAK_TRUSTED_REALMS", raising=False)
    monkeypatch.delenv("M8FLOW_KEYCLOAK_ADDITIONAL_LOGOUT_REDIRECT_URIS", raising=False)
    monkeypatch.delenv("M8FLOW_AUTH_ADDITIONAL_LOGOUT_REDIRECT_URIS", raising=False)
    reset_keycloak_settings()
    oidc_client.reset_cache()
    yield
    reset_keycloak_settings()
    oidc_client.reset_cache()


class _TokenEndpoint:
    """Stands in for the IdP token endpoint; records every POST."""

    def __init__(self, payload: dict[str, Any] | None = None):
        self.payload = payload or {"access_token": "new-access", "id_token": "new-id", "expires_in": 1800}
        self.calls: list[dict[str, Any]] = []

    def post(self, url, data=None, headers=None, timeout=None, **kwargs):
        self.calls.append({"url": url, "data": dict(data or {}), "headers": dict(headers or {}), **kwargs})
        payload = self.payload

        class _Response:
            ok = True
            status_code = 200
            text = ""

            def json(self):
                return payload

        return _Response()


@pytest.fixture
def token_endpoint(monkeypatch):
    endpoint = _TokenEndpoint()
    monkeypatch.setattr("m8flow_backend.integrations.auth.base.oidc.requests.post", endpoint.post)
    return endpoint


def _start_login(client, **params) -> tuple[Any, dict[str, list[str]]]:
    response = client.get("/v1.0/login", query_string={"redirect_url": _REDIRECT, **params})
    assert response.status_code == 302
    return response, parse_qs(urlparse(response.headers["Location"]).query)


def _cookie(response, name: str) -> str | None:
    for header in response.headers.getlist("Set-Cookie"):
        if header.startswith(f"{name}="):
            return header
    return None


def _max_age(header: str) -> int:
    for part in header.split(";"):
        part = part.strip()
        if part.lower().startswith("max-age="):
            return int(part.split("=", 1)[1])
    raise AssertionError(f"no Max-Age in {header!r}")


# --- GET /v1.0/login ------------------------------------------------------


def test_authorize_request_sends_exactly_five_parameters_without_nonce_or_pkce(client):
    # G3: no nonce, code_challenge or code_challenge_method reach the IdP.
    response, query = _start_login(client)

    parsed = urlparse(response.headers["Location"])
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == (
        f"{_PUBLIC}/realms/{_REALM}/protocol/openid-connect/auth"
    )
    assert set(query) == {"client_id", "redirect_uri", "response_type", "scope", "state"}
    assert query["client_id"] == [_CLIENT_ID]
    assert query["response_type"] == ["code"]
    assert query["scope"] == ["openid email profile"]
    assert query["redirect_uri"] == ["http://testserver/v1.0/login_return"]


def test_authorize_request_targets_the_realm_named_by_authentication_identifier(client):
    response, query = _start_login(client, authentication_identifier="master", prompt="login")

    assert urlparse(response.headers["Location"]).path == "/realms/master/protocol/openid-connect/auth"
    assert query["prompt"] == ["login"]


def test_state_is_base64_of_a_python_dict_literal(client):
    # G18: the state value is unsigned base64 of a Python repr (ast.literal_eval on return).
    _, query = _start_login(client)

    raw = base64.b64decode(query["state"][0]).decode("utf-8")
    assert raw.startswith("{'authentication_identifier': 'm8flow', 'redirect_url': 'http://localhost:6853/', 'nonce': '")
    assert "restarted" not in raw


@pytest.mark.parametrize(
    "state",
    [
        "%%%not-base64",
        base64.b64encode(b"['a', 'list']").decode(),
        base64.b64encode(b"__import__('os')").decode(),
    ],
)
def test_login_return_rejects_states_that_do_not_decode_to_a_dict(client, state):
    response = client.get("/v1.0/login_return", query_string={"state": state, "code": "c"})

    assert response.status_code == 400
    assert response.get_json()["error_code"] == "invalid_state"


def test_login_return_accepts_a_json_object_state_because_literal_eval_parses_it(client, token_endpoint):
    # G18: any dict literal decodes; the nonce cookie is the only binding to the browser.
    nonce = "fixed-nonce"
    client.set_cookie(f"m8flow_oauth_nonce_{nonce}", nonce, path="/v1.0/login_return")
    state = base64.b64encode(
        json.dumps({"authentication_identifier": _REALM, "redirect_url": _REDIRECT, "nonce": nonce}).encode()
    ).decode()

    response = client.get("/v1.0/login_return", query_string={"state": state, "code": "c"})

    assert response.status_code == 302
    assert response.headers["Location"] == _REDIRECT
    assert len(token_endpoint.calls) == 1


# --- GET /v1.0/login_return -----------------------------------------------


def _complete_login(client, query, **extra):
    return client.get("/v1.0/login_return", query_string={"state": query["state"][0], "code": "the-code", **extra})


def test_code_exchange_posts_client_secret_in_the_body_without_code_verifier(client, token_endpoint):
    # G3 (no PKCE verifier) + G10 (client_secret_post only, no HTTP Basic).
    _, query = _start_login(client)

    response = _complete_login(client, query)

    assert response.status_code == 302
    [call] = token_endpoint.calls
    assert call["url"] == f"{_INTERNAL}/realms/{_REALM}/protocol/openid-connect/token"
    assert call["data"] == {
        "grant_type": "authorization_code",
        "code": "the-code",
        "redirect_uri": "http://testserver/v1.0/login_return",
        "client_id": _CLIENT_ID,
        "client_secret": "spoke-secret",
    }
    assert call["headers"] == {"Content-Type": "application/x-www-form-urlencoded"}
    assert "auth" not in call


def test_iss_callback_parameter_is_ignored(client, token_endpoint):
    # G3: RFC 9207 iss on the authorization response is not checked.
    _, query = _start_login(client)

    response = _complete_login(client, query, iss="https://attacker.example/")

    assert response.status_code == 302
    assert response.headers["Location"] == _REDIRECT
    assert len(token_endpoint.calls) == 1


def test_id_token_from_the_token_response_is_stored_without_validation(client, token_endpoint):
    # G3: the ID token's signature, iss, aud, exp and nonce are never checked.
    token_endpoint.payload = {"access_token": "a", "id_token": "not-even-a-jwt", "expires_in": 600}
    _, query = _start_login(client)

    response = _complete_login(client, query)

    assert response.status_code == 302
    id_cookie = _cookie(response, "id_token")
    assert id_cookie is not None and id_cookie.startswith("id_token=not-even-a-jwt;")
    assert _max_age(id_cookie) == 600


def test_code_exchange_network_failure_is_reported_as_401(client, monkeypatch):
    import requests

    def _boom(*args, **kwargs):
        raise requests.ConnectionError("down")

    monkeypatch.setattr("m8flow_backend.integrations.auth.base.oidc.requests.post", _boom)
    _, query = _start_login(client)

    response = _complete_login(client, query)

    assert response.status_code == 401
    assert response.get_json()["error_code"] == "keycloak_token_exchange_failed"


def test_identifier_in_state_selects_the_token_endpoint_realm(client, token_endpoint):
    _, query = _start_login(client, authentication_identifier="spoke-9")

    response = _complete_login(client, query)

    assert response.status_code == 302
    assert token_endpoint.calls[0]["url"] == f"{_INTERNAL}/realms/spoke-9/protocol/openid-connect/token"
    assert _cookie(response, "authentication_identifier").startswith("authentication_identifier=spoke-9;")


# --- POST /v1.0/refresh ---------------------------------------------------


def test_refresh_posts_client_secret_in_the_body(client, token_endpoint):
    client.set_cookie("refresh_token", "old-refresh", path="/")
    client.set_cookie("authentication_identifier", _REALM, path="/")

    response = client.post("/v1.0/refresh")

    assert response.status_code == 200
    [call] = token_endpoint.calls
    assert call["data"] == {
        "grant_type": "refresh_token",
        "refresh_token": "old-refresh",
        "client_id": _CLIENT_ID,
        "client_secret": "spoke-secret",
    }
    assert call["headers"] == {"Content-Type": "application/x-www-form-urlencoded"}


def test_refreshed_id_token_for_a_different_subject_is_stored_unchecked(client, token_endpoint):
    # G14: OIDC Core §12.2 iss/sub/aud continuity is not checked on refresh.
    other_subject = jwt.encode({"sub": "someone-else", "iss": "https://elsewhere/"}, "k" * 32, algorithm="HS256")
    token_endpoint.payload = {"access_token": "a2", "id_token": other_subject, "refresh_token": "r2", "expires_in": 900}
    client.set_cookie("refresh_token", "old-refresh", path="/")

    response = client.post("/v1.0/refresh")

    assert response.status_code == 200
    assert _cookie(response, "id_token").startswith(f"id_token={other_subject};")


def test_refresh_cookie_lifetime_falls_back_to_one_day_without_refresh_expires_in(client, token_endpoint):
    # G14: only Keycloak sends refresh_expires_in; everyone else gets 86400.
    token_endpoint.payload = {"access_token": "a2", "refresh_token": "r2", "expires_in": 900}
    client.set_cookie("refresh_token", "old-refresh", path="/")

    response = client.post("/v1.0/refresh")

    assert _max_age(_cookie(response, "access_token")) == 900
    assert _max_age(_cookie(response, "refresh_token")) == 86400
    assert _max_age(_cookie(response, "authentication_identifier")) == 86400
    assert "HttpOnly" in _cookie(response, "refresh_token")


def test_refresh_without_a_rotated_refresh_token_keeps_the_old_cookie(client, token_endpoint):
    token_endpoint.payload = {"access_token": "a2", "expires_in": 900}
    client.set_cookie("refresh_token", "old-refresh", path="/")

    response = client.post("/v1.0/refresh")

    assert response.status_code == 200
    assert _cookie(response, "refresh_token") is None
    # The identifier cookie then follows the access token's lifetime.
    assert _max_age(_cookie(response, "authentication_identifier")) == 900


def test_refresh_sends_one_token_request_per_call(client, token_endpoint):
    # G14: no server-side single-flight; each call reaches the token endpoint.
    client.set_cookie("refresh_token", "old-refresh", path="/")
    token_endpoint.payload = {"access_token": "a2", "expires_in": 900}

    for _ in range(3):
        assert client.post("/v1.0/refresh").status_code == 200

    assert len(token_endpoint.calls) == 3


# --- GET /v1.0/logout -----------------------------------------------------


def _logout_target(response) -> tuple[str, dict[str, list[str]]]:
    parsed = urlparse(response.headers["Location"])
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}", parse_qs(parsed.query)


def test_logout_url_carries_only_id_token_hint_and_post_logout_redirect_uri(client):
    # G15: no client_id is sent.
    response = client.get("/v1.0/logout", query_string={"redirect_url": _REDIRECT, "id_token": "hint"})

    target, query = _logout_target(response)
    assert target == f"{_PUBLIC}/realms/{_REALM}/protocol/openid-connect/logout"
    assert query == {"id_token_hint": ["hint"], "post_logout_redirect_uri": [_REDIRECT]}


def test_logout_trusts_an_unknown_authentication_identifier_from_the_query(client):
    # G15: unlike /refresh, logout does not check the identifier against known_issuers().
    response = client.get(
        "/v1.0/logout",
        query_string={"redirect_url": _REDIRECT, "id_token": "hint", "authentication_identifier": "not-a-known-realm"},
    )

    target, _ = _logout_target(response)
    assert target == f"{_PUBLIC}/realms/not-a-known-realm/protocol/openid-connect/logout"


def test_logout_falls_back_to_the_identifier_and_id_token_cookies(client):
    client.set_cookie("authentication_identifier", "master", path="/")
    client.set_cookie("id_token", "cookie-hint", path="/")

    response = client.get("/v1.0/logout", query_string={"redirect_url": _REDIRECT})

    target, query = _logout_target(response)
    assert target == f"{_PUBLIC}/realms/master/protocol/openid-connect/logout"
    assert query["id_token_hint"] == ["cookie-hint"]


def test_logout_prefers_the_id_token_query_parameter_over_the_cookie(client):
    # G15: the ID token is read from the URL (the designer sends it there).
    client.set_cookie("id_token", "cookie-hint", path="/")

    response = client.get("/v1.0/logout", query_string={"redirect_url": _REDIRECT, "id_token": "query-hint"})

    _, query = _logout_target(response)
    assert query["id_token_hint"] == ["query-hint"]


def test_logout_without_any_id_token_skips_the_idp(client):
    response = client.get("/v1.0/logout", query_string={"redirect_url": _REDIRECT})

    assert response.status_code == 302
    assert response.headers["Location"] == _REDIRECT
    assert _cookie(response, "access_token").startswith("access_token=;")


def test_logout_makes_no_revocation_call(client, monkeypatch):
    # G15: no RFC 7009 revocation of the refresh token.
    def _no_post(*args, **kwargs):
        raise AssertionError("logout must not POST to the IdP today")

    monkeypatch.setattr("m8flow_backend.integrations.auth.base.oidc.requests.post", _no_post)
    client.set_cookie("refresh_token", "r", path="/")

    response = client.get("/v1.0/logout", query_string={"redirect_url": _REDIRECT, "id_token": "hint"})

    assert response.status_code == 302


def test_logout_redirect_outside_the_allow_list_falls_back_to_root(client):
    response = client.get("/v1.0/logout", query_string={"redirect_url": "https://evil.example/"})

    assert response.headers["Location"] == "/"


def test_logout_redirect_allow_list_includes_additional_logout_redirect_uris(client, monkeypatch):
    monkeypatch.setenv("M8FLOW_KEYCLOAK_ADDITIONAL_LOGOUT_REDIRECT_URIS", "https://ops.example, https://two.example")

    response = client.get("/v1.0/logout", query_string={"redirect_url": "https://two.example/after"})

    assert response.headers["Location"] == "https://two.example/after"


def test_logout_redirect_allow_list_reads_the_provider_neutral_variable(client, monkeypatch):
    monkeypatch.setenv("M8FLOW_AUTH_ADDITIONAL_LOGOUT_REDIRECT_URIS", "https://ops.example")

    response = client.get("/v1.0/logout", query_string={"redirect_url": "https://ops.example/after"})

    assert response.headers["Location"] == "https://ops.example/after"


# --- logout active-tenant cleanup with a real Keycloak-signed ID token ------


def _rsa_idp(monkeypatch):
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

    def _get(url, timeout=None):
        if url.endswith("/.well-known/openid-configuration"):
            return _Response({"jwks_uri": f"{_PUBLIC}/realms/{_REALM}/protocol/openid-connect/certs"})
        return _Response({"keys": [jwk]})

    monkeypatch.setattr("m8flow_backend.integrations.auth.base.oidc.requests.get", _get)
    return private_key


def _keycloak_id_token(private_key, **claims) -> str:
    now = int(time.time())
    payload = {
        "iss": f"{_PUBLIC}/realms/{_REALM}",
        "sub": "editor-sub",
        "aud": _CLIENT_ID,
        "azp": _CLIENT_ID,
        "typ": "ID",
        "nonce": "n",
        "iat": now,
        "exp": now + 300,
        **claims,
    }
    payload = {key: value for key, value in payload.items() if value is not None}
    return jwt.encode(payload, private_key, algorithm="RS256", headers={"kid": "kid-1"})


@pytest.fixture
def cleared(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(
        "m8flow_backend.integrations.auth.keycloak.provider.KeycloakAuthProvider.clear_active_tenant",
        lambda self, *, username: calls.append(username),
    )
    return calls


def test_logout_clears_active_tenant_using_a_keycloak_id_token_verified_as_an_access_token(
    client, monkeypatch, cleared
):
    # Hidden coupling (G2 x G15): logout reads preferred_username by passing the
    # ID token through decode_auth_token, i.e. the access-token rules. Rejecting
    # ID tokens as bearer credentials would silently stop this cleanup.
    private_key = _rsa_idp(monkeypatch)
    id_token = _keycloak_id_token(private_key, preferred_username="editor")

    response = client.get("/v1.0/logout", query_string={"redirect_url": _REDIRECT, "id_token": id_token})

    assert response.status_code == 302
    assert cleared == ["editor"]


def test_logout_cleans_up_by_the_verified_username_when_the_id_token_has_no_preferred_username(
    client, monkeypatch, cleared
):
    # G11 fixed: cleanup reads the provider's verified username, not the raw
    # Keycloak claim name, so a token carrying only ``username`` still cleans up.
    private_key = _rsa_idp(monkeypatch)
    id_token = _keycloak_id_token(private_key, preferred_username=None, username="editor")

    response = client.get("/v1.0/logout", query_string={"redirect_url": _REDIRECT, "id_token": id_token})

    assert response.status_code == 302
    assert cleared == ["editor"]


def test_logout_still_succeeds_when_the_id_token_cannot_be_verified(client, monkeypatch, cleared):
    _rsa_idp(monkeypatch)
    forged = _keycloak_id_token(rsa.generate_private_key(public_exponent=65537, key_size=2048), preferred_username="x")

    response = client.get("/v1.0/logout", query_string={"redirect_url": _REDIRECT, "id_token": forged})

    assert response.status_code == 302
    assert cleared == []
    # The unverifiable token is still forwarded as the IdP's id_token_hint.
    assert parse_qs(urlparse(response.headers["Location"]).query)["id_token_hint"] == [forged]
