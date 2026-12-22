"""Gaps closed between the Auth0 and Keycloak providers: logout ends the IdP
session, the platform issuer gets the API audience, directory rejections are
the caller's (not a 500), search text is literal, a switch works without the
Management API, and the session view says whether the user is super-admin.
No network."""
from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import pytest

from m8flow_backend.integrations.auth.auth0.directory import _lucene_escape
from m8flow_backend.integrations.auth.auth0.provider import Auth0Provider
from m8flow_backend.integrations.auth.auth0.settings import Auth0Settings
from m8flow_backend.integrations.auth.base.errors import DirectoryRequestRejected
from m8flow_backend.integrations.auth.base.models import IssuerRef, TenantRef, TrustDomain, VerifiedClaims
from m8flow_backend.integrations.auth.core import AuthService
from m8flow_backend.integrations.auth.oidc.settings import OidcSettings
from m8flow_backend.integrations.auth.testing.fake_auth0_management import FakeAuth0Management, _Response
from m8flow_backend.integrations.auth.testing.fake_oidc_issuer import FakeOidcIssuer

from tests.unit.m8flow_backend.integrations.auth.test_auth0_provider import ISSUER, PLATFORM_ISSUER, _env


@pytest.fixture
def fake(monkeypatch):
    issuer = FakeOidcIssuer(ISSUER, shape="auth0")
    monkeypatch.setattr("requests.get", issuer.get)
    monkeypatch.setattr("requests.post", issuer.post)
    return issuer


@pytest.fixture
def mgmt(monkeypatch):
    management = FakeAuth0Management("acme-mgmt.auth0.example")
    management.install(monkeypatch)
    monkeypatch.setattr("time.sleep", lambda _seconds: None)
    return management


# --- logout ----------------------------------------------------------------------


def test_auth0_logout_ends_the_auth0_session_without_discovery_advertising_it(fake, mgmt):
    fake.end_session = False
    provider = Auth0Provider(Auth0Settings.from_env(_env(fake, mgmt)))

    url = provider.build_logout_url(issuer=provider.default_issuer(), redirect_uri="http://localhost:6841/")

    parsed = urlparse(url)
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == f"{ISSUER}oidc/logout"
    query = parse_qs(parsed.query)
    assert query["client_id"] == [fake.client_id]
    assert query["post_logout_redirect_uri"] == ["http://localhost:6841/"]


def test_a_discovered_end_session_endpoint_wins_over_the_default(fake, mgmt):
    provider = Auth0Provider(Auth0Settings.from_env(_env(fake, mgmt)))

    url = provider.build_logout_url(issuer=provider.default_issuer(), redirect_uri=None)

    assert url.startswith(fake.url("logout"))


def test_generic_oidc_end_session_endpoint_is_configurable_and_off_by_default(fake):
    fake.end_session = False
    plain = OidcSettings.from_env(_env(fake, None))
    configured = OidcSettings.from_env(_env(fake, None, M8FLOW_OIDC_END_SESSION_ENDPOINT="https://idp.example/bye"))

    assert plain.default_issuer.end_session_endpoint is None
    assert configured.default_issuer.end_session_endpoint == "https://idp.example/bye"


# --- platform issuer --------------------------------------------------------------


def test_the_platform_issuer_asks_for_the_m8flow_api_audience(fake, mgmt):
    settings = Auth0Settings.from_env(_env(fake, mgmt, M8FLOW_OIDC_PLATFORM_ISSUER=PLATFORM_ISSUER))

    platform = next(c for c in settings.oidc.issuers if c.trust_domain is TrustDomain.PLATFORM)
    assert dict(platform.authorize_params) == {"audience": fake.audience}
    assert platform.end_session_endpoint == f"{PLATFORM_ISSUER}oidc/logout"


def test_an_explicit_platform_audience_is_kept(fake, mgmt):
    settings = Auth0Settings.from_env(_env(
        fake, mgmt, M8FLOW_OIDC_PLATFORM_ISSUER=PLATFORM_ISSUER, M8FLOW_OIDC_PLATFORM_AUTHORIZE_PARAMS="audience=x",
    ))

    platform = next(c for c in settings.oidc.issuers if c.trust_domain is TrustDomain.PLATFORM)
    assert dict(platform.authorize_params) == {"audience": "x"}


# --- directory ------------------------------------------------------------------------


def test_created_users_have_a_verified_email_as_on_keycloak(fake, mgmt):
    provider = Auth0Provider(Auth0Settings.from_env(_env(fake, mgmt)))

    provider.directory_admin.create_user(
        username="ana@acme.example", authentication_identifier="default", email="ana@acme.example", password="pw",
    )

    [user] = [u for u in mgmt.users.values() if u["email"] == "ana@acme.example"]
    assert user["email_verified"] is True


def test_an_existing_user_is_a_rejected_request_not_an_outage(fake, mgmt):
    mgmt.add_user("ana", email="ana@acme.example")
    provider = Auth0Provider(Auth0Settings.from_env(_env(fake, mgmt)))

    with pytest.raises(DirectoryRequestRejected, match="already exists"):
        provider.directory_admin.create_user(
            username="ana", authentication_identifier="default", email="ana@acme.example", password="pw",
        )


def test_a_password_auth0_refuses_is_a_rejected_request(fake, mgmt, monkeypatch):
    route = mgmt._users

    def weak_password(method, rest, params, body):
        if not rest and method == "POST":
            return _Response(400, {"message": "PasswordStrengthError: Password is too weak"})
        return route(method, rest, params, body)

    monkeypatch.setattr(mgmt, "_users", weak_password)
    provider = Auth0Provider(Auth0Settings.from_env(_env(fake, mgmt)))

    with pytest.raises(DirectoryRequestRejected) as error:
        provider.directory_admin.create_user(
            username="ana@acme.example", authentication_identifier="default", email="ana@acme.example", password="x",
        )
    assert str(error.value) == "PasswordStrengthError: Password is too weak"


def test_search_text_is_literal_in_the_auth0_query():
    assert _lucene_escape("ana") == "ana"
    assert _lucene_escape("a) OR email:*") == r"a\)\ OR\ email\:\*"


# --- tenant switch without the Management API ---------------------------------------


def test_switching_without_the_management_api_uses_an_organization_id(fake):
    provider = Auth0Provider(Auth0Settings.from_env(_env(fake, None)))

    assert provider.tenant_authorize_params(TenantRef(id="org_9", alias="acme")) == {"organization": "org_9"}


# --- session view -------------------------------------------------------------------------


def _claims(*roles: str) -> VerifiedClaims:
    return VerifiedClaims(subject="s", issuer=ISSUER, username="ana", roles=list(roles))


def test_the_session_view_says_whether_the_token_grants_super_admin(fake, mgmt):
    service = AuthService(Auth0Provider(Auth0Settings.from_env(_env(fake, mgmt))))

    assert service.session_view(_claims("editor"), selected_tenant=None)["is_super_admin"] is False
    assert service.session_view(_claims("super-admin"), selected_tenant=None)["is_super_admin"] is True


def test_the_platform_super_admin_is_recognised_end_to_end(fake, mgmt, monkeypatch):
    ops = FakeOidcIssuer(PLATFORM_ISSUER, shape="auth0")

    def get(url, **kwargs):
        return (ops if url.startswith(PLATFORM_ISSUER) else fake).get(url, **kwargs)

    monkeypatch.setattr("requests.get", get)
    provider = Auth0Provider(Auth0Settings.from_env(_env(
        fake, mgmt, M8FLOW_OIDC_PLATFORM_ISSUER=PLATFORM_ISSUER, M8FLOW_OIDC_PLATFORM_CLIENT_ID=ops.client_id,
    )))
    platform = provider.verify_token(ops.access_token("root", aud=[fake.audience], permissions=["m8flow:super-admin"]))
    shared = provider.verify_token(fake.access_token("ana", permissions=["m8flow:super-admin"]))

    view = AuthService(provider).session_view(platform, selected_tenant=None)
    assert view["is_super_admin"] is True and view["is_platform_session"] is True
    assert AuthService(provider).session_view(shared, selected_tenant=None)["is_super_admin"] is False
    assert provider.platform_issuer() == IssuerRef(value="master")


# --- invitation-shaped users (email as the m8flow username) ----------------------------


def test_an_email_username_is_stored_under_a_derived_auth0_username(fake, mgmt):
    provider = Auth0Provider(Auth0Settings.from_env(_env(fake, mgmt)))

    user = provider.directory_admin.create_user(
        username="ana@acme.example", authentication_identifier="default", email="ana@acme.example", password="pw",
    )

    [raw] = [u for u in mgmt.users.values() if u["email"] == "ana@acme.example"]
    assert "@" not in raw["username"] and len(raw["username"]) <= 15
    assert raw["app_metadata"] == {"m8flow_username": "ana@acme.example"}
    assert user.username == "ana@acme.example"


def test_a_valid_username_is_used_as_is(fake, mgmt):
    provider = Auth0Provider(Auth0Settings.from_env(_env(fake, mgmt)))

    provider.directory_admin.create_user(
        username="editor", authentication_identifier="default", email="editor@acme.example", password="pw",
    )

    [raw] = [u for u in mgmt.users.values() if u["email"] == "editor@acme.example"]
    assert raw["username"] == "editor" and "app_metadata" not in raw


def test_an_invited_user_is_found_by_email_right_after_creation(fake, mgmt, monkeypatch):
    provider = Auth0Provider(Auth0Settings.from_env(_env(fake, mgmt)))
    provider.directory_admin.create_user(
        username="ana@acme.example", authentication_identifier="default", email="ana@acme.example", password="pw",
    )
    org = mgmt.add_org("acme", tenant_id="t-1")
    # Auth0's search index lags writes: search finds nothing yet.
    monkeypatch.setattr(mgmt, "_search", lambda q: [])

    assert provider.get_user(username="ana@acme.example", issuer=provider.default_issuer()).username == (
        "ana@acme.example"
    )
    provider.directory_admin.add_member(username="ana@acme.example", tenant_ref=TenantRef(id="t-1"))
    assert [m.tenant_ref.alias for m in provider.list_memberships(username="ana@acme.example")] == [org["name"]]


# --- tenant switch latency ----------------------------------------------------------------


def _member_of(mgmt, *aliases):
    from m8flow_backend.integrations.auth.auth0.directory import role_name_for_group

    user = mgmt.add_user("ana")
    orgs = [mgmt.add_org(alias, tenant_id=f"t-{alias}") for alias in aliases]
    for org in orgs:
        mgmt.add_role(role_name_for_group(org["name"], "Designers"))
        mgmt.add_member(org, user, role_name_for_group(org["name"], "Designers"))
    return orgs


def test_a_known_tenant_switch_needs_no_organization_lookup(fake, mgmt):
    provider = Auth0Provider(Auth0Settings.from_env(_env(fake, mgmt)))
    [org] = _member_of(mgmt, "acme")
    provider.list_memberships(username="ana")  # the switch menu has seen the tenant
    mgmt.calls.clear()

    assert provider.tenant_authorize_params(TenantRef(id="t-acme", alias="acme")) == {"organization": org["id"]}
    assert [path for _, path in mgmt.calls if "/organizations" in path] == []


def test_an_unknown_tenant_is_still_looked_up(fake, mgmt):
    provider = Auth0Provider(Auth0Settings.from_env(_env(fake, mgmt)))
    [org] = _member_of(mgmt, "acme")

    assert provider.tenant_authorize_params(TenantRef(alias="acme")) == {"organization": org["id"]}


def test_memberships_of_several_tenants_are_read_concurrently_in_order(fake, mgmt, monkeypatch):
    import threading

    provider = Auth0Provider(Auth0Settings.from_env(_env(fake, mgmt)))
    _member_of(mgmt, "acme", "globex", "initech")
    directory = provider.directory_admin
    original = type(directory)._member_roles
    # Every lookup waits for the other two: this only finishes if they overlap.
    barrier = threading.Barrier(3, timeout=5)

    def member_roles(self, org_id, user_id):
        barrier.wait()
        return original(self, org_id, user_id)

    monkeypatch.setattr(type(directory), "_member_roles", member_roles)

    memberships = provider.list_memberships(username="ana")

    assert [m.tenant_ref.alias for m in memberships] == ["acme", "globex", "initech"]
    assert all(m.groups == ["Designers"] and m.roles_complete for m in memberships)


def test_a_failed_concurrent_membership_lookup_still_fails_the_lookup(fake, mgmt, monkeypatch):
    from m8flow_backend.integrations.auth.auth0.management import ManagementApiError

    provider = Auth0Provider(Auth0Settings.from_env(_env(fake, mgmt)))
    orgs = _member_of(mgmt, "acme", "globex")
    directory = provider.directory_admin
    original = type(directory)._member_roles

    def member_roles(self, org_id, user_id):
        if org_id == orgs[1]["id"]:
            raise ManagementApiError("boom", status=500, detail="boom")
        return original(self, org_id, user_id)

    monkeypatch.setattr(type(directory), "_member_roles", member_roles)

    with pytest.raises(ManagementApiError):
        provider.list_memberships(username="ana")


def test_management_calls_share_one_pooled_session(fake, mgmt, monkeypatch):
    from m8flow_backend.integrations.auth.auth0 import management as management_module

    sessions = []

    def send(session, method, url, **kwargs):
        sessions.append(session)
        return mgmt.request(method, url, **kwargs)

    monkeypatch.setattr(management_module, "_send", send)
    provider = Auth0Provider(Auth0Settings.from_env(_env(fake, mgmt)))
    _member_of(mgmt, "acme", "globex")

    provider.list_memberships(username="ana")

    assert len(sessions) >= 4  # token, user search, organizations, roles per tenant
    assert len({id(s) for s in sessions}) == 1


# --- platform organization in the same tenant --------------------------------


def test_platform_organization_settings_are_validated(fake, mgmt):
    from m8flow_backend.integrations.auth.oidc.settings import OidcConfigurationError

    env = _env(fake, mgmt)
    with pytest.raises(OidcConfigurationError, match="org_"):
        Auth0Settings.from_env({**env, "M8FLOW_AUTH0_PLATFORM_ORGANIZATION": "m8flow-platform"})
    with pytest.raises(OidcConfigurationError, match="not both"):
        Auth0Settings.from_env({**env, "M8FLOW_AUTH0_PLATFORM_ORGANIZATION": "org_p",
                                "M8FLOW_OIDC_PLATFORM_ISSUER": "https://ops.auth0.example/",
                                "M8FLOW_OIDC_PLATFORM_CLIENT_ID": "x"})
    settings = Auth0Settings.from_env({**env, "M8FLOW_AUTH0_PLATFORM_ORGANIZATION": "org_p"})
    assert settings.platform_organization == "org_p" and settings.platform_key == "master"


def test_no_tenant_operation_reaches_the_platform_organization(fake, mgmt):
    from m8flow_backend.integrations.auth.base.errors import TenantNotFound

    org = mgmt.add_org("m8flow-platform")
    provider = Auth0Provider(Auth0Settings.from_env({**_env(fake, mgmt), "M8FLOW_AUTH0_PLATFORM_ORGANIZATION": org["id"]}))
    ref = TenantRef(id=org["id"], alias="m8flow-platform")

    for operation in (
        lambda: provider.tenant_admin.get_tenant(ref),
        lambda: provider.tenant_admin.get_tenant(TenantRef(alias="m8flow-platform")),
        lambda: provider.tenant_authorize_params(ref),
        lambda: provider.directory_admin.list_groups(ref),
    ):
        with pytest.raises(TenantNotFound):
            operation()


def test_platform_alias_routes_every_auth0_request_to_the_shared_tenant(fake, mgmt):
    org = mgmt.add_org("m8flow-platform")
    provider = Auth0Provider(Auth0Settings.from_env({**_env(fake, mgmt), "M8FLOW_AUTH0_PLATFORM_ORGANIZATION": org["id"]}))
    master = IssuerRef(value="master")

    assert provider.platform_issuer() == master and master in provider.known_issuers()
    assert provider.authorization_endpoint_url(master) == provider.authorization_endpoint_url(provider.default_issuer())
    url = provider.build_login_url(redirect_uri="http://b/cb", state="s", issuer=master, nonce="n", code_challenge="c")
    assert parse_qs(urlparse(url).query)["organization"] == [org["id"]]
    ordinary = provider.build_login_url(redirect_uri="http://b/cb", state="s", issuer=provider.default_issuer())
    assert "organization" not in parse_qs(urlparse(ordinary).query)
