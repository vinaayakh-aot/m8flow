"""The real host routes with ``M8FLOW_AUTH_PROVIDER=oidc`` and a
``FakeOidcIssuer`` (Auth0-shaped URLs, organization tokens): login, callback,
refresh, logout, ``/session``, and the AGENTS.md non-admin regression bar
(``GET /v1.0/onboarding`` + ``GET /v1.0/tasks``, including a user in two
organizations). Nothing Keycloak is configured or contacted.
"""
from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import pytest

from m8flow_backend.auth.tenant_context import SELECTED_TENANT_COOKIE_NAME
from m8flow_backend.identity import ensure_membership, ensure_tenant, ensure_user, import_yaml, sync_groups
from m8flow_backend.integrations.auth import get_auth_provider, reset_auth_provider
from m8flow_backend.integrations.auth.testing.fake_oidc_issuer import FakeOidcIssuer

_ISSUER = "https://acme.auth0.example/"
_REDIRECT = "http://localhost:6853/"


@pytest.fixture
def idp(monkeypatch):
    fake = FakeOidcIssuer(_ISSUER, shape="auth0")
    monkeypatch.setattr("requests.get", fake.get)
    monkeypatch.setattr("requests.post", fake.post)
    for name, value in {
        "M8FLOW_AUTH_PROVIDER": "oidc",
        "M8FLOW_OIDC_ISSUER": _ISSUER,
        "M8FLOW_OIDC_CLIENT_ID": fake.client_id,
        "M8FLOW_OIDC_CLIENT_SECRET": fake.client_secret,
        "M8FLOW_OIDC_AUDIENCES": fake.audience,
        "M8FLOW_OIDC_CLAIM_PRESET": "auth0",
        "M8FLOW_OIDC_ROLE_CLAIMS": "roles",
        "M8FLOW_OIDC_DEFAULT_TENANT": "t1",
    }.items():
        monkeypatch.setenv(name, value)
    # The app fixture may already have built (and cached) the default provider.
    reset_auth_provider()
    return fake


def test_oidc_is_selected_without_importing_keycloak_settings(idp):
    from m8flow_backend.integrations.auth.oidc.provider import OidcProvider

    assert isinstance(get_auth_provider(), OidcProvider)


def test_login_redirects_to_the_discovered_authorize_endpoint(client, idp):
    response = client.get("/v1.0/login", query_string={"redirect_url": _REDIRECT})

    assert response.status_code == 302
    location = urlparse(response.headers["Location"])
    assert f"{location.scheme}://{location.netloc}{location.path}" == idp.url("authorize")
    query = parse_qs(location.query)
    assert query["client_id"] == [idp.client_id]
    assert query["redirect_uri"] == ["http://testserver/v1.0/login_return"]


def test_login_callback_exchanges_the_code_and_sets_session_cookies(client, idp):
    start = client.get("/v1.0/login", query_string={"redirect_url": _REDIRECT})
    state = parse_qs(urlparse(start.headers["Location"]).query)["state"][0]

    response = client.get("/v1.0/login_return", query_string={"state": state, "code": idp.issue_code("editor")})

    assert response.status_code == 302
    assert response.headers["Location"] == _REDIRECT
    cookies = response.headers.getlist("Set-Cookie")
    assert any(c.startswith("access_token=ey") for c in cookies)
    assert any(c.startswith("refresh_token=") and "HttpOnly" in c for c in cookies)
    assert any(c.startswith("authentication_identifier=default;") for c in cookies)
    token_call = [c for c in idp.calls if c["method"] == "POST"][-1]
    assert token_call["url"] == idp.url("token")
    assert token_call["headers"]["Authorization"].startswith("Basic ")


def test_refresh_and_logout_use_the_discovered_endpoints(client, idp):
    start = client.get("/v1.0/login", query_string={"redirect_url": _REDIRECT})
    state = parse_qs(urlparse(start.headers["Location"]).query)["state"][0]
    client.get("/v1.0/login_return", query_string={"state": state, "code": idp.issue_code("editor")})

    refreshed = client.post("/v1.0/refresh")
    logout = client.get("/v1.0/logout", query_string={"redirect_url": _REDIRECT})

    assert refreshed.status_code == 200
    target = urlparse(logout.headers["Location"])
    assert f"{target.scheme}://{target.netloc}{target.path}" == idp.url("logout")
    assert parse_qs(target.query)["client_id"] == [idp.client_id]


def test_session_describes_an_oidc_session(client, idp):
    token = idp.access_token("editor", org_id="t1", roles=["editor"])

    response = client.get("/v1.0/m8flow/session", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 200
    body = response.get_json()
    assert body["username"] == "editor"
    assert body["trust_domain"] == "shared"
    assert body["is_platform_session"] is False
    assert body["switch_mode"] == "cookie_only"
    assert body["token_active_tenant"] == {"id": "t1", "alias": "t1", "name": None}
    assert body["capabilities"] == dict.fromkeys(
        ("user_admin", "tenant_admin", "group_admin", "role_admin", "directory_admin", "provisioning"), False
    )


def test_an_id_token_is_refused_as_a_bearer_by_the_oidc_provider(client, idp):
    response = client.get("/v1.0/m8flow/session", headers={"Authorization": f"Bearer {idp.id_token('editor')}"})

    assert response.status_code == 401


# --- AGENTS.md non-admin regression bar --------------------------------------


def _provision(db_session, *, username: str, tenants: dict[str, str]) -> None:
    """A returning user keyed the way the oidc provider authenticates them
    (service = issuer, service_id = sub), with tenant groups."""
    from m8flow_core.services.authorization import ensure_v1_role

    user = ensure_user(db_session, username=username, service=_ISSUER, service_id=f"sub-{username}")
    for tenant_id, role in tenants.items():
        tenant = ensure_tenant(db_session, tenant_id=tenant_id, slug=tenant_id)
        ensure_membership(db_session, user, tenant)
        sync_groups(db_session, user=user, group_identifiers=[f"{tenant_id}:{role}"], tenant_id=tenant_id)
        import_yaml(db_session, tenant_id=tenant_id)
        ensure_v1_role(db_session, tenant_id=tenant_id, role_name="user", user_ids=(user.id,))
    db_session.commit()


@pytest.mark.parametrize(("username", "role"), [("editor", "editor"), ("reviewer", "reviewer")])
def test_non_admin_users_reach_onboarding_and_tasks(client, db_session, idp, username, role):
    _provision(db_session, username=username, tenants={"t1": role})
    client.set_cookie(SELECTED_TENANT_COOKIE_NAME, "t1")
    headers = {"Authorization": f"Bearer {idp.access_token(username, org_id='t1', roles=[role])}"}

    onboarding = client.get("/v1.0/onboarding", headers=headers)
    tasks = client.get("/v1.0/tasks", headers=headers)

    assert onboarding.status_code == 200, onboarding.get_json()
    assert onboarding.get_json()["username"] == username
    assert tasks.status_code == 200, tasks.get_json()


def test_a_user_in_two_organizations_reaches_onboarding_and_tasks_in_each(client, db_session, idp):
    _provision(db_session, username="editor", tenants={"org-a": "editor", "org-b": "editor"})

    for tenant_id in ("org-a", "org-b"):
        client.set_cookie(SELECTED_TENANT_COOKIE_NAME, tenant_id)
        # Auth0 organization tokens name one organization at a time.
        headers = {"Authorization": f"Bearer {idp.access_token('editor', org_id=tenant_id, roles=['editor'])}"}

        onboarding = client.get("/v1.0/onboarding", headers=headers)
        tasks = client.get("/v1.0/tasks", headers=headers)

        assert onboarding.status_code == 200, (tenant_id, onboarding.get_json())
        assert onboarding.get_json()["tenant_id"] == tenant_id
        assert tasks.status_code == 200, (tenant_id, tasks.get_json())


def test_unauthenticated_requests_stay_unauthenticated(client, idp):
    assert client.get("/v1.0/onboarding").status_code == 401
    forged = idp.access_token("editor", iss="https://evil.example/")
    assert client.get("/v1.0/onboarding", headers={"Authorization": f"Bearer {forged}"}).status_code == 401


def test_a_first_time_user_is_provisioned_from_the_token_alone(client, db_session, idp):
    """No directory exists, so the token's organization + roles must be enough
    to create the user and its tenant groups on the first request."""
    from sqlalchemy import select

    from m8flow_core.models.user import UserModel

    ensure_tenant(db_session, tenant_id="t1", slug="t1")
    import_yaml(db_session, tenant_id="t1")
    db_session.commit()
    client.set_cookie(SELECTED_TENANT_COOKIE_NAME, "t1")
    headers = {"Authorization": f"Bearer {idp.access_token('newcomer', org_id='t1', roles=['editor'])}"}

    onboarding = client.get("/v1.0/onboarding", headers=headers)
    tasks = client.get("/v1.0/tasks", headers=headers)

    assert onboarding.status_code == 200, onboarding.get_json()
    assert tasks.status_code == 200, tasks.get_json()
    db_session.expire_all()
    user = db_session.scalars(select(UserModel).where(UserModel.username == "newcomer")).one()
    assert (user.service, user.service_id) == (_ISSUER, "sub-newcomer")
    assert "t1:editor" in {group.identifier for group in user.groups}
