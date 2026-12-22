"""``auth0/bootstrap.py`` creates the API, app, connection and Action on an
empty tenant, and on a second run only updates them (keeping other Action
bindings)."""
from __future__ import annotations

import pytest

from m8flow_backend.integrations.auth.auth0.bootstrap import (
    ACTION_NAME,
    SUPER_ADMIN_ROLE_NAME,
    USERNAME_MAX_LENGTH,
    bootstrap,
    bootstrap_platform,
)


class _Recorder:
    """A tiny Management API double that keeps what was created."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.servers: list[dict] = []
        self.clients: list[dict] = []
        self.connections: list[dict] = []
        self.connection_clients: dict[str, set[str]] = {}
        self.actions: list[dict] = []
        self.bindings: list[dict] = [{"action": {"id": "other"}, "display_name": "keep-me"}]
        self.roles: list[dict] = []
        self.role_permissions: dict[str, list[dict]] = {}
        self.users: list[dict] = []
        self.user_roles: dict[str, list[str]] = {}

    @staticmethod
    def segment(value):
        return value

    def paginate(self, path, *, key, params=None):
        return {"resource-servers": self.servers, "clients": self.clients}[path]

    def get(self, path, params=None, allow_404=False):
        if path == "connections":
            return [c for c in self.connections if c["name"] == params["name"]]
        if path == "actions/actions":
            return {"actions": [a for a in self.actions if a["name"] == params["actionName"]]}
        if path == "actions/triggers/post-login/bindings":
            return {"bindings": self.bindings}
        if path == "roles":
            return [r for r in self.roles if params["name_filter"] in r["name"]]
        if path == "users-by-email":
            return [u for u in self.users if u["email"] == params["email"]]
        raise AssertionError(path)

    def post(self, path, json=None):
        self.calls.append(("POST", path))
        if path == "resource-servers":
            self.servers.append({"id": "rs1", **json})
            return self.servers[-1]
        if path == "clients":
            self.clients.append({"client_id": "cid", "client_secret": "csecret", **json})
            return self.clients[-1]
        if path == "connections":
            assert "enabled_clients" not in json, "Auth0 rejects enabled_clients on connections"
            self.connections.append({"id": "con1", **json})
            return self.connections[-1]
        if path == "actions/actions":
            self.actions.append({"id": "act1", **json})
            return self.actions[-1]
        if path == "roles":
            self.roles.append({"id": f"rol{len(self.roles) + 1}", **json})
            return self.roles[-1]
        if path.startswith("roles/") and path.endswith("/permissions"):
            self.role_permissions.setdefault(path.split("/")[1], []).extend(json["permissions"])
            return {}
        if path == "users":
            user = {"user_id": f"auth0|{len(self.users) + 1}", "identities": [{"connection": json["connection"]}],
                    **json}
            self.users.append(user)
            return user
        if path.startswith("users/") and path.endswith("/roles"):
            self.user_roles.setdefault(path.split("/")[1], []).extend(json["roles"])
            return {}
        return {}

    def patch(self, path, json):
        self.calls.append(("PATCH", path))
        if path == "actions/triggers/post-login/bindings":
            self.bindings = [{"action": {"id": b["ref"]["value"]}, "display_name": b["display_name"]}
                             for b in json["bindings"]]
            return {}
        if path.startswith("connections/") and path.endswith("/clients"):
            enabled = self.connection_clients.setdefault(path.split("/")[1], set())
            enabled |= {c["client_id"] for c in json if c["status"]}
            return None
        assert "enabled_clients" not in json, "Auth0 rejects enabled_clients on connections"
        for collection, key in ((self.servers, "id"), (self.clients, "client_id"), (self.connections, "id"),
                                (self.actions, "id")):
            for item in collection:
                if path.endswith("/" + item[key]):
                    item.update(json)
                    return item
        raise AssertionError(path)


def _run(api):
    return bootstrap(api, domain="acme.auth0.example", api_identifier="https://api.m8flow.local", app_name="m8flow",
                     backend_url="http://localhost:6840", designer_url="http://localhost:6853",
                     connection="Username-Password-Authentication", log=lambda _msg: None)


def test_bootstrap_creates_everything_on_an_empty_tenant():
    api = _Recorder()

    env = _run(api)

    [server] = api.servers
    assert server["enforce_policies"] and server["token_dialect"] == "access_token_authz"
    assert {s["value"] for s in server["scopes"]} >= {"m8flow:editor", "m8flow:super-admin"}
    [app] = api.clients
    assert app["callbacks"] == ["http://localhost:6840/v1.0/login_return"]
    assert app["organization_usage"] == "allow"
    assert app["skip_non_verifiable_callback_uri_confirmation_prompt"] is True  # localhost backend
    assert api.connections[0]["options"]["requires_username"] is True
    assert api.connection_clients == {"con1": {"cid"}}
    assert api.actions[0]["name"] == ACTION_NAME
    assert ("POST", "actions/actions/act1/deploy") in api.calls
    assert [b["action"]["id"] for b in api.bindings] == ["other", "act1"]
    assert env["M8FLOW_OIDC_CLIENT_ID"] == "cid"
    assert env["M8FLOW_OIDC_ISSUER"] == "https://acme.auth0.example/"


def test_a_second_run_updates_in_place():
    api = _Recorder()
    _run(api)
    created = len([c for c in api.calls if c[0] == "POST" and not c[1].endswith("/deploy")])

    _run(api)

    assert len([c for c in api.calls if c[0] == "POST" and not c[1].endswith("/deploy")]) == created
    assert len(api.servers) == len(api.clients) == len(api.connections) == len(api.actions) == 1
    assert [b["action"]["id"] for b in api.bindings] == ["other", "act1"]


def test_hidden_connection_options_are_left_alone():
    api = _Recorder()
    api.connections.append({"id": "con1", "name": "Username-Password-Authentication"})
    logs: list[str] = []

    bootstrap(api, domain="acme.auth0.example", api_identifier="https://api.m8flow.local", app_name="m8flow",
              backend_url="http://localhost:6840", designer_url="http://localhost:6853",
              connection="Username-Password-Authentication", log=logs.append)

    assert ("PATCH", "connections/con1") not in api.calls
    assert api.connection_clients == {"con1": {"cid"}}
    assert any("read:connections_options" in line for line in logs)


def test_a_real_domain_keeps_the_callback_confirmation():
    api = _Recorder()

    bootstrap(api, domain="acme.auth0.example", api_identifier="https://api.m8flow.local", app_name="m8flow",
              backend_url="https://m8flow.example.com", designer_url="https://m8flow.example.com",
              connection="Username-Password-Authentication", log=lambda _msg: None)

    assert api.clients[0]["skip_non_verifiable_callback_uri_confirmation_prompt"] is False


def test_access_tokens_live_as_long_as_keycloaks_by_default():
    api = _Recorder()

    _run(api)

    [server] = api.servers
    assert server["token_lifetime"] == server["token_lifetime_for_web"] == 1800


def test_usernames_can_hold_an_email_address():
    api = _Recorder()

    _run(api)

    assert api.connections[0]["options"]["validation"]["username"]["max"] == USERNAME_MAX_LENGTH


def test_a_short_username_limit_on_an_existing_connection_is_raised():
    api = _Recorder()
    api.connections.append({"id": "con1", "name": "Username-Password-Authentication",
                            "options": {"requires_username": True, "brute_force_protection": True}})

    _run(api)

    assert ("PATCH", "connections/con1") in api.calls
    options = api.connections[0]["options"]
    assert options["validation"]["username"]["max"] == USERNAME_MAX_LENGTH
    assert options["brute_force_protection"] is True


def _run_platform(api, **kwargs):
    return bootstrap_platform(api, domain="ops.auth0.example", api_identifier="https://api.m8flow.local",
                              app_name="m8flow", backend_url="http://localhost:6840",
                              designer_url="http://localhost:6853", connection="Username-Password-Authentication",
                              log=lambda _msg: None, **kwargs)


def test_the_platform_tenant_gets_a_super_admin_role_and_prints_platform_variables():
    api = _Recorder()

    env = _run_platform(api)

    [role] = api.roles
    assert role["name"] == SUPER_ADMIN_ROLE_NAME
    assert api.role_permissions[role["id"]] == [
        {"resource_server_identifier": "https://api.m8flow.local", "permission_name": "m8flow:super-admin"}
    ]
    assert api.users == []
    assert env == {
        "M8FLOW_OIDC_PLATFORM_ISSUER": "https://ops.auth0.example/",
        "M8FLOW_OIDC_PLATFORM_CLIENT_ID": "cid",
        "M8FLOW_OIDC_PLATFORM_CLIENT_SECRET": "csecret",
    }


def test_the_platform_super_admin_user_is_created_once_and_holds_the_role():
    api = _Recorder()

    _run_platform(api, super_admin_username="root", super_admin_email="ops@example.com", super_admin_password="pw")
    _run_platform(api, super_admin_username="root", super_admin_email="ops@example.com")

    [user] = api.users
    assert user["username"] == "root" and user["email_verified"] is True
    assert len(api.roles) == 1
    assert api.user_roles[user["user_id"]] == ["rol1", "rol1"]


def test_a_new_super_admin_user_needs_a_password():
    with pytest.raises(ValueError, match="M8FLOW_AUTH0_SUPER_ADMIN_PASSWORD"):
        _run_platform(_Recorder(), super_admin_username="root", super_admin_email="ops@example.com")


def test_the_application_signs_id_tokens_with_rs256():
    api = _Recorder()
    api.clients.append({"client_id": "cid", "name": "m8flow", "jwt_configuration": {"alg": "HS256", "lifetime_in_seconds": 36000,
                                                                      "secret_encoded": False}})

    _run(api)

    assert api.clients[0]["jwt_configuration"] == {"alg": "RS256", "lifetime_in_seconds": 36000}


# --- platform administrators through an organization of the same tenant ------


class _OrgRecorder(_Recorder):
    def __init__(self, *, template_status: int | None = None) -> None:
        super().__init__()
        self.orgs: list[dict] = []
        self.org_connections: dict[str, list[dict]] = {}
        self.org_members: dict[str, set[str]] = {}
        self.org_member_roles: dict[tuple[str, str], list[str]] = {}
        self.template: str | None = None
        self.template_status = template_status

    def get(self, path, params=None, allow_404=False):
        if path.startswith("organizations/name/"):
            return next((o for o in self.orgs if o["name"] == path.split("/")[-1]), None)
        return super().get(path, params=params, allow_404=allow_404)

    def post(self, path, json=None):
        if path == "organizations":
            self.calls.append(("POST", path))
            self.orgs.append({"id": f"org_{len(self.orgs) + 1}", **json})
            return self.orgs[-1]
        parts = path.split("/")
        if parts[0] == "organizations" and parts[2] == "enabled_connections":
            from m8flow_backend.integrations.auth.auth0.management import ManagementApiError

            enabled = self.org_connections.setdefault(parts[1], [])
            if any(c["connection_id"] == json["connection_id"] for c in enabled):
                raise ManagementApiError("conflict", status=409, detail="already enabled")
            enabled.append(json)
            return {}
        if parts[0] == "organizations" and parts[2] == "members" and len(parts) == 3:
            self.org_members.setdefault(parts[1], set()).update(json["members"])
            return {}
        if parts[0] == "organizations" and parts[2] == "members" and parts[-1] == "roles":
            self.org_member_roles.setdefault((parts[1], parts[3]), []).extend(json["roles"])
            return {}
        return super().post(path, json)

    def put(self, path, json):
        from m8flow_backend.integrations.auth.auth0.management import ManagementApiError

        assert path == "branding/templates/universal-login"
        if self.template_status is not None:
            raise ManagementApiError("refused", status=self.template_status, detail="custom domain required")
        self.template = json["template"]


def _run_platform_org(api, **kwargs):
    from m8flow_backend.integrations.auth.auth0.bootstrap import bootstrap_platform_organization

    api.connections.append({"id": "con1", "name": "Username-Password-Authentication"})
    return bootstrap_platform_organization(
        api, api_identifier="https://api.m8flow.local", connection="Username-Password-Authentication",
        log=lambda _msg: None, **kwargs,
    )


def test_platform_organization_holds_the_super_admin_as_an_organization_role():
    api = _OrgRecorder()

    env = _run_platform_org(api, super_admin_username="super-admin", super_admin_email="ops@x.example",
                            super_admin_password="s3cret")

    [org] = api.orgs
    assert env == {"M8FLOW_AUTH0_PLATFORM_ORGANIZATION": org["id"]}
    assert "metadata" not in org  # never an m8flow tenant
    assert api.org_connections[org["id"]] == [{"connection_id": "con1", "assign_membership_on_login": False}]
    [user] = api.users
    [role] = api.roles
    assert api.org_members[org["id"]] == {user["user_id"]}
    assert api.org_member_roles[(org["id"], user["user_id"])] == [role["id"]]
    # Not a tenant-wide role: that would put m8flow:super-admin in tokens for every organization.
    assert api.user_roles == {}


def test_platform_organization_set_up_is_idempotent():
    api = _OrgRecorder()
    _run_platform_org(api)

    env = _run_platform_org(api)

    assert len(api.orgs) == 1 and len(api.org_connections[api.orgs[0]["id"]]) == 1
    assert env["M8FLOW_AUTH0_PLATFORM_ORGANIZATION"] == api.orgs[0]["id"]


def test_login_page_template_links_the_platform_sign_in():
    api = _OrgRecorder()

    env = _run_platform_org(api, login_page_link=True, backend_url="https://m8flow.example/api",
                            designer_url="https://m8flow.example")

    assert env["M8FLOW_AUTH0_LOGIN_PAGE_PLATFORM_LINK"] == "true"
    org_id = api.orgs[0]["id"]
    assert "{%- auth0:widget -%}" in api.template and "{%- auth0:head -%}" in api.template
    assert ("https://m8flow.example/api/v1.0/login?authentication_identifier=master&amp;prompt=login"
            "&amp;redirect_url=https://m8flow.example/") in api.template
    # Hidden on the platform sign-in itself.
    assert f'{{% unless organization.id == "{org_id}" %}}' in api.template


def test_login_page_template_refused_without_a_custom_domain_is_skipped():
    api = _OrgRecorder(template_status=403)

    env = _run_platform_org(api, login_page_link=True)

    assert "M8FLOW_AUTH0_LOGIN_PAGE_PLATFORM_LINK" not in env
    assert env["M8FLOW_AUTH0_PLATFORM_ORGANIZATION"] == api.orgs[0]["id"]


def test_cli_refuses_both_platform_modes(capsys):
    from m8flow_backend.integrations.auth.auth0.bootstrap import main

    with pytest.raises(SystemExit):
        main(["--platform", "--platform-organization"])
    with pytest.raises(SystemExit):
        main(["--login-page-platform-link"])
