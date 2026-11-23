"""The ``auth0`` provider: conformance, claim mapping and the Management API
directory, against ``FakeOidcIssuer(shape="auth0")`` and
``FakeAuth0Management``. No network."""
from __future__ import annotations

import time
from urllib.parse import parse_qs, urlparse

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from m8flow_backend.integrations.auth.auth0.provider import Auth0Provider
from m8flow_backend.integrations.auth.auth0.settings import Auth0Settings
from m8flow_backend.integrations.auth.base.errors import (
    CapabilityNotSupported,
    ProviderUnavailable,
    TenantNotFound,
    UserNotFound,
)
from m8flow_backend.integrations.auth.base.models import Group, IssuerRef, SwitchMode, TenantRef, TrustDomain
from m8flow_backend.integrations.auth.core import AuthService
from m8flow_backend.integrations.auth.testing.conformance import AuthProviderConformance
from m8flow_backend.integrations.auth.testing.fake_auth0_management import FakeAuth0Management
from m8flow_backend.integrations.auth.testing.fake_oidc_issuer import FakeOidcIssuer

ISSUER = "https://acme.auth0.example/"
PLATFORM_ISSUER = "https://ops.auth0.example/"
NS = "https://m8flow.io"


def _env(fake: FakeOidcIssuer, mgmt: FakeAuth0Management | None, **extra: str) -> dict[str, str]:
    env = {
        "M8FLOW_OIDC_ISSUER": ISSUER,
        "M8FLOW_OIDC_CLIENT_ID": fake.client_id,
        "M8FLOW_OIDC_CLIENT_SECRET": fake.client_secret,
        "M8FLOW_OIDC_AUDIENCES": fake.audience,
    }
    if mgmt is not None:
        env.update({
            "M8FLOW_AUTH0_DOMAIN": mgmt.domain,
            "M8FLOW_AUTH0_MGMT_CLIENT_ID": mgmt.client_id,
            "M8FLOW_AUTH0_MGMT_CLIENT_SECRET": mgmt.client_secret,
        })
    env.update(extra)
    return env


def _contract(alias: str, *, tenant_id: str | None = None, groups: list[str] | None = None) -> dict:
    tenant = {"id": tenant_id or f"id-{alias}", "alias": alias, "name": alias.title()}
    return {
        "v": 1,
        "active_tenant": tenant,
        "tenants": [{"tenant": tenant, "roles": [], "groups": groups or [], "roles_complete": False}],
        "tenants_complete": False,
    }


@pytest.fixture
def fake(monkeypatch):
    issuer = FakeOidcIssuer(ISSUER, shape="auth0")
    monkeypatch.setattr("requests.get", issuer.get)
    monkeypatch.setattr("requests.post", issuer.post)
    return issuer


@pytest.fixture
def mgmt(monkeypatch):
    management = FakeAuth0Management("acme-mgmt.auth0.example")
    monkeypatch.setattr("requests.request", management.request)
    monkeypatch.setattr("time.sleep", lambda _seconds: None)
    return management


@pytest.fixture
def provider(fake, mgmt):
    return Auth0Provider(Auth0Settings.from_env(_env(fake, mgmt)))


# --- conformance -----------------------------------------------------------------


class TestAuth0Conformance(AuthProviderConformance):
    declined_capabilities = frozenset({"provisioning"})

    @pytest.fixture(autouse=True)
    def _idp(self, fake, mgmt):
        self.fake = fake
        self.mgmt = mgmt
        mgmt.add_user("conformance-user")
        self.provider = Auth0Provider(Auth0Settings.from_env(_env(fake, mgmt)))

    def build_provider(self):
        return self.provider

    def issuer(self):
        return IssuerRef(value="default")

    def issue_authorization_code(self, *, username):
        self.fake.extra_claims = {f"{NS}/user": {"username": username, "email": f"{username}@x", "email_verified": True}}
        return self.fake.issue_code(username)

    def tampered_access_token(self, *, username):
        other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        claims = {"iss": ISSUER, "sub": "x", "aud": self.fake.audience, "exp": int(time.time()) + 60}
        return self.fake.sign(claims, key=other_key)

    def expired_access_token(self, *, username):
        return self.fake.access_token(username, exp=int(time.time()) - 600, iat=int(time.time()) - 4200)

    def wrong_issuer_access_token(self, *, username):
        return self.fake.access_token(username, iss="https://evil.example/")

    def access_token_with_multiple_memberships(self, *, username, tenant_refs):
        grants = [{"tenant": {"id": r.id, "alias": r.alias}, "groups": []} for r in tenant_refs]
        return self.fake.access_token(username, **{f"{NS}/claims": {"v": 1, "tenants": grants}})

    def trigger_provider_unavailable(self):
        self.mgmt.down = True
        with pytest.raises(ProviderUnavailable):
            self.provider.list_memberships(username="conformance-user")


# --- claims -------------------------------------------------------------------------


def test_an_organization_login_maps_tenant_groups_and_permission_roles(provider, fake):
    token = fake.access_token(
        "ana",
        org_id="org_9",
        permissions=["m8flow:editor", "m8flow:reviewer", "read:other", "m8flow:super-admin"],
        **{
            f"{NS}/claims": _contract("acme-sales", tenant_id="t-123", groups=["Designers", "Approvers"]),
            f"{NS}/user": {"username": "ana", "email": "ana@acme.example", "email_verified": True},
        },
    )

    claims = provider.verify_token(token)

    assert claims.username == "ana"
    assert claims.email == "ana@acme.example"
    assert claims.active_tenant_ref == TenantRef(id="t-123", alias="acme-sales", name="Acme-Sales")
    [membership] = claims.memberships
    assert membership.roles == ["editor", "reviewer"]
    assert membership.groups == ["Designers", "Approvers"]
    assert membership.roles_complete is True
    # super-admin never survives a shared issuer.
    assert claims.roles == ["editor", "reviewer"]
    assert claims.memberships_complete is False
    assert claims.trust_domain is TrustDomain.SHARED


def test_a_login_without_an_organization_has_no_tenant(provider, fake):
    token = fake.access_token("ana", permissions=["m8flow:editor"],
                              **{f"{NS}/claims": {"v": 1, "tenants": [], "tenants_complete": False}})

    claims = provider.verify_token(token)

    assert claims.active_tenant_ref is None
    assert claims.memberships == []
    assert claims.roles == []


def test_without_the_action_claim_org_id_still_names_the_tenant(provider, fake):
    claims = provider.verify_token(fake.access_token("ana", org_id="org_9", permissions=["m8flow:viewer"]))

    assert claims.active_tenant_ref == TenantRef(id="org_9", alias="org_9")
    assert claims.memberships[0].roles == ["viewer"]


def test_a_malformed_action_claim_rejects_the_token(provider, fake):
    from m8flow_backend.integrations.auth.base.errors import TokenInvalid

    with pytest.raises(TokenInvalid):
        provider.verify_token(fake.access_token("ana", **{f"{NS}/claims": {"v": 2}}))


def test_super_admin_comes_only_from_the_platform_issuer(fake, mgmt, monkeypatch):
    ops = FakeOidcIssuer(PLATFORM_ISSUER, shape="auth0")

    def get(url, **kwargs):
        return (ops if url.startswith(PLATFORM_ISSUER) else fake).get(url, **kwargs)

    monkeypatch.setattr("requests.get", get)
    provider = Auth0Provider(Auth0Settings.from_env(_env(
        fake, mgmt, M8FLOW_OIDC_PLATFORM_ISSUER=PLATFORM_ISSUER, M8FLOW_OIDC_PLATFORM_CLIENT_ID=ops.client_id,
    )))

    claims = provider.verify_token(ops.access_token("root", aud=[fake.audience], permissions=["m8flow:super-admin"]))

    assert claims.roles == ["super-admin"]
    assert AuthService(provider).is_platform_session(claims) is True
    assert provider.platform_issuer() == IssuerRef(value="master")


# --- topology -----------------------------------------------------------------------


def test_switching_is_reauthorize_with_the_organization_parameter(provider, mgmt):
    mgmt.add_org("acme-sales", tenant_id="t-123")

    url = provider.build_tenant_login_url(
        redirect_uri="https://app/cb", state="s", issuer=IssuerRef(value="default"),
        tenant_ref=TenantRef(id="t-123", alias="acme-sales"),
    )

    assert provider.switch_mode is SwitchMode.REAUTHORIZE
    query = parse_qs(urlparse(url).query)
    assert query["organization"] == ["org_1"]
    assert query["state"] == ["s"]


def test_without_management_credentials_the_provider_is_token_only(fake):
    provider = Auth0Provider(Auth0Settings.from_env(_env(fake, None)))

    assert provider.list_memberships(username="ana") == []
    with pytest.raises(CapabilityNotSupported):
        provider.directory_admin  # noqa: B018
    assert not any(AuthService(provider).capabilities().values())


def test_the_factory_builds_auth0_from_env(fake, mgmt, monkeypatch):
    from m8flow_backend.integrations.auth import get_auth_provider, reset_auth_provider

    for name, value in {"M8FLOW_AUTH_PROVIDER": "auth0", **_env(fake, mgmt)}.items():
        monkeypatch.setenv(name, value)
    reset_auth_provider()
    try:
        assert isinstance(get_auth_provider(), Auth0Provider)
    finally:
        reset_auth_provider()


# --- directory ------------------------------------------------------------------------


def test_create_tenant_creates_an_org_with_a_tenant_id_and_default_groups(provider, mgmt):
    tenant = provider.tenant_admin.create_tenant(alias="acme-sales", name="Acme Sales")

    [org] = mgmt.orgs.values()
    assert org["name"] == "acme-sales" and org["display_name"] == "Acme Sales"
    assert tenant.ref.id == org["metadata"]["m8flow_tenant_id"] != org["id"]
    assert mgmt.enabled_connections[org["id"]] == {mgmt.connection_id}
    groups = {g.identifier: provider.group_admin.roles_for_group(g) for g in provider.group_admin.list_groups(tenant.ref)}
    assert groups == {
        "Administrators": ["tenant-admin"], "Approvers": ["reviewer"], "Designers": ["editor"],
        "Submitters": ["submitter"], "Support": ["integrator"], "Viewers": ["viewer"],
    }
    assert {r["name"] for r in mgmt.roles.values()} >= {"acme-sales/Designers"}


def test_a_tenant_resolves_by_m8flow_id_alias_or_org_id(provider, mgmt):
    org = mgmt.add_org("acme-sales", tenant_id="t-123")

    for ref in (TenantRef(id="t-123"), TenantRef(alias="acme-sales"), TenantRef(id=org["id"])):
        assert provider.tenant_admin.get_tenant(ref).ref == TenantRef(id="t-123", alias="acme-sales", name="acme-sales")
    with pytest.raises(TenantNotFound):
        provider.tenant_admin.get_tenant(TenantRef(id="nope"))


def test_members_groups_and_memberships_round_trip(provider, mgmt):
    ana = mgmt.add_user("ana")
    tenant = provider.tenant_admin.create_tenant(alias="acme-sales")
    other = provider.tenant_admin.create_tenant(alias="acme-ops")
    admin = provider.directory_admin

    admin.add_member(username="ana", tenant_ref=tenant.ref)
    admin.add_group_member(Group(identifier="Designers", tenant_ref=tenant.ref), username="ana")
    admin.assign_roles(username="ana", tenant_ref=tenant.ref, roles=["reviewer"])
    custom = admin.create_group(tenant.ref, identifier="Finance")
    admin.set_group_roles(custom, roles=["submitter", "viewer"])
    admin.add_group_member(custom, username="ana")
    admin.add_member(username="ana", tenant_ref=other.ref)
    admin.assign_roles(username="ana", tenant_ref=other.ref, roles=["viewer"])

    memberships = {m.tenant_ref.alias: m for m in provider.list_memberships(username="ana")}

    assert set(memberships) == {"acme-sales", "acme-ops"}
    sales = memberships["acme-sales"]
    assert sales.tenant_ref.id == tenant.ref.id
    assert sorted(sales.groups) == ["Approvers", "Designers", "Finance"]
    assert sorted(sales.roles) == ["editor", "reviewer", "submitter", "viewer"]
    assert sales.roles_complete is True
    assert memberships["acme-ops"].roles == ["viewer"]
    assert [u.username for u in admin.list_members(tenant_ref=tenant.ref)] == ["ana"]
    assert [u.subject for u in admin.list_group_members(custom)] == [ana["user_id"]]
    assert sorted(g.identifier for g in admin.list_member_groups(username="ana", tenant_ref=tenant.ref)) == [
        "Approvers", "Designers", "Finance"]
    assert admin.get_member(username="ana", tenant_ref=tenant.ref).subject == ana["user_id"]

    renamed = admin.rename_group(custom, identifier="Accounts")
    assert renamed.identifier == "Accounts"
    assert admin.roles_for_group(renamed) == ["submitter", "viewer"]
    admin.remove_roles(username="ana", tenant_ref=tenant.ref, roles=["reviewer"])
    admin.remove_member(username="ana", tenant_ref=other.ref)
    memberships = {m.tenant_ref.alias: m for m in provider.list_memberships(username="ana")}
    assert set(memberships) == {"acme-sales"}
    assert "Approvers" not in memberships["acme-sales"].groups
    with pytest.raises(UserNotFound):
        admin.get_member(username="ana", tenant_ref=other.ref)


def test_users_create_search_and_delete(provider, mgmt):
    user = provider.user_admin.create_user(username="bo", authentication_identifier="default", email="bo@x.example")

    assert provider.get_user(username="bo", issuer=IssuerRef(value="default")).subject == user.subject
    assert [u.username for u in provider.search_users(query="b", issuer=IssuerRef(value="default"))] == ["bo"]
    provider.user_admin.delete_user(username="bo", authentication_identifier="default")
    with pytest.raises(UserNotFound):
        provider.get_user(username="bo", issuer=IssuerRef(value="default"))


def test_delete_tenant_removes_the_org_and_its_roles(provider, mgmt):
    tenant = provider.tenant_admin.create_tenant(alias="acme-sales")

    provider.tenant_admin.delete_tenant(tenant.ref)

    assert mgmt.orgs == {}
    assert not any(r["name"].startswith("acme-sales/") for r in mgmt.roles.values())


def test_a_rate_limited_call_is_retried_once(provider, mgmt):
    mgmt.add_user("ana")
    provider.list_memberships(username="ana")  # warm the token
    mgmt.rate_limit_next = 1

    assert provider.list_memberships(username="ana") == []
