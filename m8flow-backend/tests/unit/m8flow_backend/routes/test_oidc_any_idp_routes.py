"""Real host routes with ``M8FLOW_AUTH_PROVIDER=oidc`` against IdPs that
differ from the Auth0-shaped default: an Okta-shaped IdP whose tokens name no
tenant (G1), token-named tenants that don't exist yet (G2), and the hardened
sign-in transaction (PKCE, nonce, signed state, RFC 9207 ``iss``), logout
without an ID token, refresh-token revocation and the redirect-URI override.
"""
from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy import select

from m8flow_backend.auth.tenant_context import SELECTED_TENANT_COOKIE_NAME
from m8flow_backend.identity import ensure_tenant, import_yaml
from m8flow_backend.integrations.auth import reset_auth_provider
from m8flow_backend.integrations.auth.testing.fake_oidc_issuer import FakeOidcIssuer

_ISSUER = "https://acme.okta.example/oauth2/default"
_REDIRECT = "http://localhost:6853/"


def _configure(monkeypatch, fake: FakeOidcIssuer, **extra: str) -> None:
    monkeypatch.setattr("requests.get", fake.get)
    monkeypatch.setattr("requests.post", fake.post)
    for name, value in {
        "M8FLOW_AUTH_PROVIDER": "oidc",
        "M8FLOW_OIDC_ISSUER": fake.issuer,
        "M8FLOW_OIDC_CLIENT_ID": fake.client_id,
        "M8FLOW_OIDC_CLIENT_SECRET": fake.client_secret,
        "M8FLOW_OIDC_AUDIENCES": fake.audience,
        "M8FLOW_OIDC_CLAIM_PRESET": "okta",
        "M8FLOW_OIDC_DEFAULT_TENANT": "t1",
        **extra,
    }.items():
        monkeypatch.setenv(name, value)
    reset_auth_provider()


@pytest.fixture
def okta(monkeypatch):
    fake = FakeOidcIssuer(_ISSUER, shape="okta")
    _configure(monkeypatch, fake)
    return fake


def _login(client, idp, username: str = "editor"):
    start = client.get("/v1.0/login", query_string={"redirect_url": _REDIRECT})
    assert start.status_code == 302, start.get_json()
    state, code = idp.authorize(start.headers["Location"], username)
    return start, state, code


# --- G1: an IdP without a tenant claim ---------------------------------------


@pytest.mark.parametrize(("username", "role"), [("editor", "editor"), ("reviewer", "reviewer")])
def test_a_token_without_a_tenant_claim_works_in_the_default_tenant(client, db_session, okta, username, role):
    """Okta, Authentik, Zitadel, Ping and Cognito tokens name no tenant: the
    user works in M8FLOW_OIDC_DEFAULT_TENANT with the token's roles."""
    from m8flow_core.models.user import UserModel

    ensure_tenant(db_session, tenant_id="t1", slug="t1")
    import_yaml(db_session, tenant_id="t1")
    db_session.commit()
    client.set_cookie(SELECTED_TENANT_COOKIE_NAME, "t1")
    headers = {"Authorization": f"Bearer {okta.access_token(username, groups=[role])}"}

    onboarding = client.get("/v1.0/onboarding", headers=headers)
    tasks = client.get("/v1.0/tasks", headers=headers)

    assert onboarding.status_code == 200, onboarding.get_json()
    assert onboarding.get_json()["tenant_id"] == "t1"
    assert tasks.status_code == 200, tasks.get_json()
    db_session.expire_all()
    user = db_session.scalars(select(UserModel).where(UserModel.username == username)).one()
    assert f"t1:{role}" in {group.identifier for group in user.groups}


def test_the_session_view_lists_the_default_tenant_for_a_token_without_one(client, okta):
    token = okta.access_token("editor", groups=["editor"])

    body = client.get("/v1.0/m8flow/session", headers={"Authorization": f"Bearer {token}"}).get_json()

    assert body["token_active_tenant"]["alias"] == "t1"


# --- G2: tenants named by the token -----------------------------------------


def _finalize(client, token: str, tenant: str):
    client.set_cookie("access_token", token)
    client.set_cookie("authentication_identifier", "default")
    return client.get(
        "/v1.0/login", query_string={"tenant": tenant, "tenant_finalization": "1", "redirect_url": _REDIRECT}
    )


def test_a_token_named_tenant_is_provisioned_on_first_selection_when_enabled(client, db_session, monkeypatch):
    from m8flow_core.models.tenant import M8flowTenantModel

    fake = FakeOidcIssuer(_ISSUER, shape="entra")
    _configure(
        monkeypatch,
        fake,
        M8FLOW_OIDC_CLAIM_PRESET="entra",
        M8FLOW_OIDC_PROVISION_TENANTS="true",
    )

    response = _finalize(client, fake.access_token("editor", tid="org-new", roles=["editor"]), "org-new")

    assert response.status_code == 302, response.get_json()
    db_session.expire_all()
    assert db_session.scalars(select(M8flowTenantModel).where(M8flowTenantModel.slug == "org-new")).first()


def test_a_token_named_tenant_is_not_provisioned_by_default(client, db_session, monkeypatch):
    fake = FakeOidcIssuer(_ISSUER, shape="entra")
    _configure(monkeypatch, fake, M8FLOW_OIDC_CLAIM_PRESET="entra")

    response = _finalize(client, fake.access_token("editor", tid="org-new", roles=["editor"]), "org-new")

    assert response.status_code == 404


def test_a_tenant_the_token_does_not_name_is_never_provisioned(client, db_session, monkeypatch):
    fake = FakeOidcIssuer(_ISSUER, shape="entra")
    _configure(monkeypatch, fake, M8FLOW_OIDC_CLAIM_PRESET="entra", M8FLOW_OIDC_PROVISION_TENANTS="true")

    response = _finalize(client, fake.access_token("editor", tid="org-a", roles=["editor"]), "org-b")

    assert response.status_code == 404


# --- hardened sign-in transaction ---------------------------------------------


def test_login_sends_pkce_and_a_nonce_and_binds_the_attempt_to_a_signed_cookie(client, okta):
    start = client.get("/v1.0/login", query_string={"redirect_url": _REDIRECT})

    query = parse_qs(urlparse(start.headers["Location"]).query)
    assert query["code_challenge_method"] == ["S256"]
    assert len(query["code_challenge"][0]) == 43
    assert query["nonce"][0]
    cookies = start.headers.getlist("Set-Cookie")
    transaction = [c for c in cookies if c.startswith("m8flow_login_")]
    assert len(transaction) == 1
    assert "HttpOnly" in transaction[0] and "Path=/v1.0/login_return" in transaction[0]
    assert query["nonce"][0] not in transaction[0]  # signed and opaque, not the raw nonce


def test_the_callback_sends_the_pkce_verifier_and_validates_the_id_token(client, okta):
    _, state, code = _login(client, okta)

    response = client.get("/v1.0/login_return", query_string={"state": state, "code": code, "iss": _ISSUER})

    assert response.status_code == 302, response.get_json()
    assert response.headers["Location"] == _REDIRECT
    token_call = [c for c in okta.calls if c["method"] == "POST"][-1]
    assert token_call["data"]["code_verifier"]
    cookies = response.headers.getlist("Set-Cookie")
    assert any(c.startswith("access_token=ey") for c in cookies)


def test_a_tampered_state_is_refused(client, okta):
    _, state, code = _login(client, okta)

    response = client.get("/v1.0/login_return", query_string={"state": state[:-2] + "xx", "code": code})

    assert response.status_code == 400
    assert response.get_json()["error_code"] == "invalid_state"


def test_an_unsigned_original_format_state_is_refused(client, okta):
    import base64

    forged = base64.b64encode(
        str({"authentication_identifier": "default", "redirect_url": _REDIRECT, "nonce": "n"}).encode()
    ).decode()
    client.set_cookie("m8flow_oauth_nonce_n", "n", path="/v1.0/login_return")

    response = client.get("/v1.0/login_return", query_string={"state": forged, "code": okta.issue_code("editor")})

    assert response.status_code == 400


def test_a_callback_without_its_transaction_cookie_restarts_once(client, okta):
    start, state, code = _login(client, okta)
    for cookie in start.headers.getlist("Set-Cookie"):
        name = cookie.split("=", 1)[0]
        if name.startswith("m8flow_login_"):
            client.delete_cookie(name, path="/v1.0/login_return")

    response = client.get("/v1.0/login_return", query_string={"state": state, "code": code})

    assert response.status_code == 302
    assert response.headers["Location"].startswith(okta.url("authorize"))
    assert not any(c["method"] == "POST" and c["url"] == okta.url("token") for c in okta.calls)


def test_an_id_token_for_another_nonce_fails_the_sign_in(client, okta):
    start = client.get("/v1.0/login", query_string={"redirect_url": _REDIRECT})
    state = parse_qs(urlparse(start.headers["Location"]).query)["state"][0]
    code = okta.issue_code("editor", nonce="someone-elses-nonce")

    response = client.get("/v1.0/login_return", query_string={"state": state, "code": code})

    assert response.status_code == 401


def test_a_code_redeemed_without_the_matching_verifier_fails(client, okta):
    start = client.get("/v1.0/login", query_string={"redirect_url": _REDIRECT})
    query = parse_qs(urlparse(start.headers["Location"]).query)
    code = okta.issue_code("editor", nonce=query["nonce"][0], code_challenge="A" * 43)

    response = client.get("/v1.0/login_return", query_string={"state": query["state"][0], "code": code})

    assert response.status_code == 401


def test_an_authorization_response_from_another_issuer_is_refused(client, okta):
    """RFC 9207 mix-up defence."""
    _, state, code = _login(client, okta)

    response = client.get(
        "/v1.0/login_return", query_string={"state": state, "code": code, "iss": "https://evil.example/"}
    )

    assert response.status_code == 401


def test_an_unknown_issuer_hint_falls_back_to_the_default_issuer(client, okta):
    start = client.get(
        "/v1.0/login", query_string={"redirect_url": _REDIRECT, "authentication_identifier": "evil"}
    )

    assert start.headers["Location"].startswith(okta.url("authorize"))


# --- logout ------------------------------------------------------------------


def test_logout_revokes_the_refresh_token_and_ends_the_idp_session_without_an_id_token(client, okta):
    _, state, code = _login(client, okta)
    client.get("/v1.0/login_return", query_string={"state": state, "code": code})
    client.delete_cookie("id_token")

    logout = client.get("/v1.0/logout", query_string={"redirect_url": _REDIRECT})

    target = urlparse(logout.headers["Location"])
    assert f"{target.scheme}://{target.netloc}{target.path}" == okta.url("logout")
    query = parse_qs(target.query)
    assert query["client_id"] == [okta.client_id]
    assert "id_token_hint" not in query
    assert any(c["method"] == "POST" and c["url"] == okta.url("revoke") for c in okta.calls)
    assert client.post("/v1.0/refresh").status_code == 401


# --- redirect URI behind a proxy ----------------------------------------------


def test_the_redirect_uri_can_be_pinned_for_a_proxied_deployment(client, okta, monkeypatch):
    monkeypatch.setenv("M8FLOW_AUTH_REDIRECT_URI", "https://m8flow.example/v1.0/login_return")

    start = client.get("/v1.0/login", query_string={"redirect_url": _REDIRECT})
    state, code = okta.authorize(start.headers["Location"], "editor")
    client.get("/v1.0/login_return", query_string={"state": state, "code": code})

    assert parse_qs(urlparse(start.headers["Location"]).query)["redirect_uri"] == [
        "https://m8flow.example/v1.0/login_return"
    ]
    token_call = [c for c in okta.calls if c["method"] == "POST"][-1]
    assert token_call["data"]["redirect_uri"] == "https://m8flow.example/v1.0/login_return"
