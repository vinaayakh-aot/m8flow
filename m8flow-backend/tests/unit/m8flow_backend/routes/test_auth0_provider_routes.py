"""The real host routes with ``M8FLOW_AUTH_PROVIDER=auth0``, a
``FakeOidcIssuer`` and a ``FakeAuth0Management``: the public auth config, the
session view, the REAUTHORIZE tenant finalization, and the AGENTS.md non-admin
regression bar (``GET /v1.0/onboarding`` + ``GET /v1.0/tasks``), single- and
multi-organization. Nothing Keycloak is configured or contacted.
"""
from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import pytest

from m8flow_backend.auth.tenant_context import SELECTED_TENANT_COOKIE_NAME
from m8flow_backend.identity import ensure_membership, ensure_tenant, ensure_user, import_yaml, sync_groups
from m8flow_backend.integrations.auth import reset_auth_provider
from m8flow_backend.integrations.auth.testing.fake_auth0_management import FakeAuth0Management
from m8flow_backend.integrations.auth.testing.fake_oidc_issuer import FakeOidcIssuer

_ISSUER = "https://acme.auth0.example/"
_REDIRECT = "http://localhost:6853/"
_NS = "https://m8flow.io"


@pytest.fixture
def idp(monkeypatch):
    fake = FakeOidcIssuer(_ISSUER, shape="auth0")
    mgmt = FakeAuth0Management("acme-mgmt.auth0.example", api_identifier=fake.audience)
    monkeypatch.setattr("requests.get", fake.get)
    monkeypatch.setattr("requests.post", fake.post)
    monkeypatch.setattr("requests.request", mgmt.request)
    for name, value in {
        "M8FLOW_AUTH_PROVIDER": "auth0",
        "M8FLOW_OIDC_ISSUER": _ISSUER,
        "M8FLOW_OIDC_CLIENT_ID": fake.client_id,
        "M8FLOW_OIDC_CLIENT_SECRET": fake.client_secret,
        "M8FLOW_OIDC_AUDIENCES": fake.audience,
        "M8FLOW_OIDC_DEFAULT_TENANT": "t1",
        "M8FLOW_AUTH0_DOMAIN": mgmt.domain,
        "M8FLOW_AUTH0_MGMT_CLIENT_ID": mgmt.client_id,
        "M8FLOW_AUTH0_MGMT_CLIENT_SECRET": mgmt.client_secret,
    }.items():
        monkeypatch.setenv(name, value)
    reset_auth_provider()
    fake.mgmt = mgmt
    yield fake
    reset_auth_provider()


def _org_token(idp, username: str, tenant_id: str | None, *, roles: list[str], groups: list[str] = ()) -> str:
    claims = {f"{_NS}/user": {"username": username, "email": f"{username}@example.test", "email_verified": True}}
    if tenant_id is None:
        claims[f"{_NS}/claims"] = {"v": 1, "tenants": [], "tenants_complete": False}
    else:
        tenant = {"id": tenant_id, "alias": tenant_id, "name": tenant_id}
        claims[f"{_NS}/claims"] = {
            "v": 1,
            "active_tenant": tenant,
            "tenants": [{"tenant": tenant, "groups": list(groups)}],
        }
    return idp.access_token(username, permissions=[f"m8flow:{r}" for r in roles], **claims)


def _seed_directory(idp, username: str, tenants: dict[str, str]) -> None:
    """The Auth0 side: one org per tenant (metadata = tenant id), the user a
    member holding ``<alias>/<Group>`` with ``m8flow:<role>``."""
    from m8flow_backend.integrations.auth.base.roles import DEFAULT_GROUP_FOR_TENANT_ROLE

    mgmt = idp.mgmt
    user = mgmt.add_user(username)
    for tenant_id, role in tenants.items():
        org = mgmt.add_org(tenant_id, tenant_id=tenant_id)
        group = DEFAULT_GROUP_FOR_TENANT_ROLE[role]
        mgmt.add_role(f"{tenant_id}/{group}", permissions=(f"m8flow:{role}",))
        mgmt.add_member(org, user, f"{tenant_id}/{group}")


def _provision(db_session, *, username: str, tenants: dict[str, str]) -> None:
    from m8flow_core.services.authorization import ensure_v1_role

    user = ensure_user(db_session, username=username, service=_ISSUER, service_id=f"sub-{username}")
    for tenant_id, role in tenants.items():
        tenant = ensure_tenant(db_session, tenant_id=tenant_id, slug=tenant_id)
        ensure_membership(db_session, user, tenant)
        sync_groups(db_session, user=user, group_identifiers=[f"{tenant_id}:{role}"], tenant_id=tenant_id)
        import_yaml(db_session, tenant_id=tenant_id)
        ensure_v1_role(db_session, tenant_id=tenant_id, role_name="user", user_ids=(user.id,))
    db_session.commit()


def test_auth_config_is_public_and_names_the_provider(client, idp):
    response = client.get("/v1.0/m8flow/auth-config")

    assert response.status_code == 200
    assert response.get_json() == {
        "provider": "auth0", "platform_login": False, "platform_issuer": None, "switch_mode": "reauthorize",
    }


def test_session_describes_an_auth0_session(client, idp):
    token = _org_token(idp, "editor", "t1", roles=["editor"], groups=["Designers"])

    body = client.get("/v1.0/m8flow/session", headers={"Authorization": f"Bearer {token}"}).get_json()

    assert body["username"] == "editor"
    assert body["switch_mode"] == "reauthorize"
    assert body["token_active_tenant"] == {"id": "t1", "alias": "t1", "name": "t1"}
    assert body["capabilities"] == {
        "user_admin": True, "tenant_admin": True, "group_admin": True, "role_admin": True,
        "directory_admin": True, "provisioning": False,
    }


def test_tenant_finalization_reauthorizes_through_the_organization(client, db_session, idp):
    _seed_directory(idp, "editor", {"t1": "editor"})
    _provision(db_session, username="editor", tenants={"t1": "editor"})
    client.set_cookie("access_token", _org_token(idp, "editor", None, roles=[]))
    client.set_cookie("authentication_identifier", "default")

    response = client.get(
        "/v1.0/login", query_string={"tenant": "t1", "tenant_finalization": "1", "redirect_url": _REDIRECT}
    )

    assert response.status_code == 302, response.get_json()
    location = urlparse(response.headers["Location"])
    assert f"{location.scheme}://{location.netloc}{location.path}" == idp.url("authorize")
    org_id = next(iter(idp.mgmt.orgs))
    assert parse_qs(location.query)["organization"] == [org_id]
    cookies = response.headers.getlist("Set-Cookie")
    assert any(c.startswith(f"{SELECTED_TENANT_COOKIE_NAME}=t1") for c in cookies)


def test_tenant_finalization_skips_reauthorize_when_the_token_is_for_the_tenant(client, db_session, idp):
    _seed_directory(idp, "editor", {"t1": "editor"})
    _provision(db_session, username="editor", tenants={"t1": "editor"})
    client.set_cookie("access_token", _org_token(idp, "editor", "t1", roles=["editor"], groups=["Designers"]))
    client.set_cookie("authentication_identifier", "default")

    response = client.get(
        "/v1.0/login", query_string={"tenant": "t1", "tenant_finalization": "1", "redirect_url": _REDIRECT}
    )

    assert response.status_code == 302
    assert response.headers["Location"] == _REDIRECT


def test_tenant_finalization_refuses_a_tenant_the_user_is_not_in(client, db_session, idp):
    _seed_directory(idp, "editor", {"t1": "editor"})
    _provision(db_session, username="editor", tenants={"t1": "editor"})
    ensure_tenant(db_session, tenant_id="t2", slug="t2")
    db_session.commit()
    client.set_cookie("access_token", _org_token(idp, "editor", None, roles=[]))
    client.set_cookie("authentication_identifier", "default")

    response = client.get(
        "/v1.0/login", query_string={"tenant": "t2", "tenant_finalization": "1", "redirect_url": _REDIRECT}
    )

    assert response.status_code == 403


@pytest.mark.parametrize(("username", "role"), [("editor", "editor"), ("reviewer", "reviewer")])
def test_non_admin_users_reach_onboarding_and_tasks(client, db_session, idp, username, role):
    _seed_directory(idp, username, {"t1": role})
    _provision(db_session, username=username, tenants={"t1": role})
    client.set_cookie(SELECTED_TENANT_COOKIE_NAME, "t1")
    headers = {"Authorization": f"Bearer {_org_token(idp, username, 't1', roles=[role])}"}

    onboarding = client.get("/v1.0/onboarding", headers=headers)
    tasks = client.get("/v1.0/tasks", headers=headers)

    assert onboarding.status_code == 200, onboarding.get_json()
    assert onboarding.get_json()["username"] == username
    assert tasks.status_code == 200, tasks.get_json()


def test_a_user_in_two_organizations_reaches_onboarding_and_tasks_in_each(client, db_session, idp):
    _seed_directory(idp, "editor", {"org-a": "editor", "org-b": "editor"})
    _provision(db_session, username="editor", tenants={"org-a": "editor", "org-b": "editor"})

    for tenant_id in ("org-a", "org-b"):
        client.set_cookie(SELECTED_TENANT_COOKIE_NAME, tenant_id)
        headers = {"Authorization": f"Bearer {_org_token(idp, 'editor', tenant_id, roles=['editor'])}"}

        onboarding = client.get("/v1.0/onboarding", headers=headers)
        tasks = client.get("/v1.0/tasks", headers=headers)

        assert onboarding.status_code == 200, (tenant_id, onboarding.get_json())
        assert onboarding.get_json()["tenant_id"] == tenant_id
        assert tasks.status_code == 200, (tenant_id, tasks.get_json())


def test_a_stale_token_for_another_org_is_enriched_from_the_directory(client, db_session, idp):
    """The token is still for org-a, the cookie already says org-b: the
    directory supplies org-b's groups, so the user lands with org-b's role."""
    from sqlalchemy import select

    from m8flow_core.models.user import UserModel

    _seed_directory(idp, "editor", {"org-a": "editor", "org-b": "reviewer"})
    _provision(db_session, username="editor", tenants={"org-a": "editor", "org-b": "reviewer"})
    client.set_cookie(SELECTED_TENANT_COOKIE_NAME, "org-b")
    headers = {"Authorization": f"Bearer {_org_token(idp, 'editor', 'org-a', roles=['editor'])}"}

    assert client.get("/v1.0/onboarding", headers=headers).status_code == 200
    assert client.get("/v1.0/tasks", headers=headers).status_code == 200
    db_session.expire_all()
    user = db_session.scalars(select(UserModel).where(UserModel.username == "editor")).one()
    assert "org-b:reviewer" in {group.identifier for group in user.groups}
