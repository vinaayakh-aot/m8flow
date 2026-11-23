"""``auth0/bootstrap.py`` creates the API, app, connection and Action on an
empty tenant, and on a second run only updates them (keeping other Action
bindings)."""
from __future__ import annotations

from m8flow_backend.integrations.auth.auth0.bootstrap import ACTION_NAME, bootstrap


class _Recorder:
    """A tiny Management API double that keeps what was created."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.servers: list[dict] = []
        self.clients: list[dict] = []
        self.connections: list[dict] = []
        self.actions: list[dict] = []
        self.bindings: list[dict] = [{"action": {"id": "other"}, "display_name": "keep-me"}]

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
            self.connections.append({"id": "con1", **json})
            return self.connections[-1]
        if path == "actions/actions":
            self.actions.append({"id": "act1", **json})
            return self.actions[-1]
        return {}

    def patch(self, path, json):
        self.calls.append(("PATCH", path))
        if path == "actions/triggers/post-login/bindings":
            self.bindings = [{"action": {"id": b["ref"]["value"]}, "display_name": b["display_name"]}
                             for b in json["bindings"]]
            return {}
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
    assert api.connections[0]["options"]["requires_username"] is True
    assert api.connections[0]["enabled_clients"] == ["cid"]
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
