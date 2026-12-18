"""``identity/seed.py`` seeds any provider with directory administration
through the provider interface. Exercised with the real ``Auth0Provider`` over
``FakeAuth0Management`` (no network), and with the fake provider, which has
no directory administration."""
from __future__ import annotations

import pytest

from m8flow_backend.identity.seed import DEFAULT_USER_ROLES, SeedNotSupported, main, seed
from m8flow_backend.integrations.auth.auth0.provider import Auth0Provider
from m8flow_backend.integrations.auth.auth0.settings import Auth0Settings
from m8flow_backend.integrations.auth.base.errors import UserNotFound
from m8flow_backend.integrations.auth.testing.fake import InMemoryAuthProvider
from m8flow_backend.integrations.auth.testing.fake_auth0_management import FakeAuth0Management

USERNAMES = {name for name, _role in DEFAULT_USER_ROLES}


@pytest.fixture
def mgmt(monkeypatch):
    management = FakeAuth0Management("acme-mgmt.auth0.example")
    monkeypatch.setattr("requests.request", management.request)
    monkeypatch.setattr("time.sleep", lambda _seconds: None)
    return management


@pytest.fixture
def provider(mgmt):
    return Auth0Provider(Auth0Settings.from_env({
        "M8FLOW_OIDC_ISSUER": "https://acme.auth0.example/",
        "M8FLOW_OIDC_CLIENT_ID": "web-client",
        "M8FLOW_OIDC_AUDIENCES": mgmt.api_identifier,
        "M8FLOW_AUTH0_DOMAIN": mgmt.domain,
        "M8FLOW_AUTH0_MGMT_CLIENT_ID": mgmt.client_id,
        "M8FLOW_AUTH0_MGMT_CLIENT_SECRET": mgmt.client_secret,
    }))


def _quiet(_msg: str) -> None:
    pass


def _role_names(mgmt: FakeAuth0Management, org_id: str, user_id: str) -> set[str]:
    return {mgmt.roles[r]["name"] for r in mgmt.member_roles.get((org_id, user_id), set())}


def _record_passwords(provider, monkeypatch) -> dict[str, str]:
    passwords: dict[str, str] = {}
    user_admin = provider.user_admin
    real_create_user = user_admin.create_user

    def create_user(*, username, password=None, **kwargs):
        passwords[username] = password
        return real_create_user(username=username, password=password, **kwargs)

    monkeypatch.setattr(user_admin, "create_user", create_user)
    return passwords


def test_seed_creates_the_default_tenant_users_and_groups(provider, mgmt):
    result = seed(provider, log=_quiet)

    assert result.tenant_created and set(result.users_created) == USERNAMES
    [org] = mgmt.orgs.values()
    assert org["name"] == "m8flow"
    by_name = {u["username"]: u for u in mgmt.users.values()}
    assert set(by_name) == USERNAMES and by_name["editor"]["email"] == "editor@example.com"
    assert mgmt.members[org["id"]] == {u["user_id"] for u in by_name.values()}
    assert _role_names(mgmt, org["id"], by_name["admin"]["user_id"]) == {"m8flow/Administrators"}
    assert _role_names(mgmt, org["id"], by_name["integrator"]["user_id"]) == {"m8flow/Support"}


def test_new_users_get_their_user_name_as_password_like_keycloak(provider, monkeypatch):
    passwords = _record_passwords(provider, monkeypatch)

    seed(provider, log=_quiet)

    assert passwords == {name: name for name in USERNAMES}


def test_a_seed_password_overrides_the_default(provider, monkeypatch):
    passwords = _record_passwords(provider, monkeypatch)

    seed(provider, password="Seed-Pass-1", log=_quiet)

    assert set(passwords.values()) == {"Seed-Pass-1"}


def test_a_second_run_changes_nothing(provider, mgmt):
    seed(provider, log=_quiet)
    before = (dict(mgmt.users), dict(mgmt.orgs), dict(mgmt.roles), dict(mgmt.member_roles))

    result = seed(provider, password="Other-Pass-2", log=_quiet)

    assert not result.tenant_created and not result.users_created
    assert (mgmt.users, mgmt.orgs, mgmt.roles, mgmt.member_roles) == before


def test_a_new_user_is_awaited_until_the_provider_finds_it(provider, mgmt, monkeypatch):
    real_get_user = provider.get_user
    misses = {"editor": 2}

    def lagging_get_user(*, username, issuer):
        created = username in {u["username"] for u in mgmt.users.values()}
        if created and misses.get(username):
            misses[username] -= 1
            raise UserNotFound(username)
        return real_get_user(username=username, issuer=issuer)

    monkeypatch.setattr(provider, "get_user", lagging_get_user)

    result = seed(provider, log=_quiet)

    assert "editor" in result.users_created and misses["editor"] == 0


def test_a_provider_without_directory_administration_is_refused():
    with pytest.raises(SeedNotSupported, match="no directory administration"):
        seed(InMemoryAuthProvider(), log=_quiet)


def test_main_reports_an_unsupported_provider(monkeypatch, capsys):
    monkeypatch.setattr("m8flow_backend.identity.seed.get_auth_provider", InMemoryAuthProvider)

    assert main([], env={}) == 2
    assert "no directory administration" in capsys.readouterr().err
