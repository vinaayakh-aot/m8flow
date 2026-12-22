"""An in-memory Auth0 Management API v2, for tests of the ``auth0`` provider.

Install it over the Management API client's only HTTP entry point
(``management._send``); ``FakeOidcIssuer`` keeps ``requests.get``/``requests.post``
for the sign-in side::

    mgmt = FakeAuth0Management("tenant.auth0.example")
    mgmt.install(monkeypatch)

It implements the endpoints ``auth0/directory.py`` calls, with Auth0's paging
shape (``include_totals``) and a small Lucene subset for ``GET /users``.
"""
from __future__ import annotations

import itertools
import json as jsonlib
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote, urlparse


class _Response:
    def __init__(self, status_code: int, payload: Any = None, headers: dict[str, str] | None = None) -> None:
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}
        self.content = b"" if payload is None else jsonlib.dumps(payload).encode()
        self.text = self.content.decode()

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("no body")
        return self._payload


@dataclass
class FakeAuth0Management:
    domain: str
    client_id: str = "mgmt-client"
    client_secret: str = "mgmt-secret"
    api_identifier: str = "https://api.m8flow.example"
    connection: str = "Username-Password-Authentication"
    #: Set to make every Management call fail with 503.
    down: bool = False
    #: Number of upcoming calls answered with 429 first.
    rate_limit_next: int = 0
    users: dict[str, dict[str, Any]] = field(default_factory=dict)
    orgs: dict[str, dict[str, Any]] = field(default_factory=dict)
    members: dict[str, set[str]] = field(default_factory=dict)
    member_roles: dict[tuple[str, str], set[str]] = field(default_factory=dict)
    roles: dict[str, dict[str, Any]] = field(default_factory=dict)
    role_permissions: dict[str, set[tuple[str, str]]] = field(default_factory=dict)
    enabled_connections: dict[str, set[str]] = field(default_factory=dict)
    calls: list[tuple[str, str]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._ids = itertools.count(1)
        self.connection_id = "con_1"

    # --- seeding helpers -------------------------------------------------

    def _id(self, prefix: str) -> str:
        return f"{prefix}{next(self._ids)}"

    def add_user(self, username: str, *, email: str | None = None, name: str | None = None) -> dict[str, Any]:
        user_id = f"auth0|{self._id('u')}"
        user = {"user_id": user_id, "username": username, "email": email or f"{username}@example.test",
                "name": name or username, "email_verified": True}
        self.users[user_id] = user
        return user

    def add_org(self, name: str, *, display_name: str | None = None, tenant_id: str | None = None) -> dict[str, Any]:
        org_id = self._id("org_")
        org = {"id": org_id, "name": name, "display_name": display_name or name,
               "metadata": {"m8flow_tenant_id": tenant_id} if tenant_id else {}}
        self.orgs[org_id] = org
        self.members[org_id] = set()
        return org

    def add_role(self, name: str, *, permissions: tuple[str, ...] = ()) -> dict[str, Any]:
        role = {"id": self._id("rol_"), "name": name, "description": ""}
        self.roles[role["id"]] = role
        self.role_permissions[role["id"]] = {(self.api_identifier, p) for p in permissions}
        return role

    def add_member(self, org: dict[str, Any], user: dict[str, Any], *role_names: str) -> None:
        self.members[org["id"]].add(user["user_id"])
        for role_name in role_names:
            role = next(r for r in self.roles.values() if r["name"] == role_name)
            self.member_roles.setdefault((org["id"], user["user_id"]), set()).add(role["id"])

    # --- HTTP ------------------------------------------------------------

    def install(self, monkeypatch: Any) -> None:
        """Serve every Auth0 Management API client's HTTP calls from this fake."""
        monkeypatch.setattr(
            "m8flow_backend.integrations.auth.auth0.management._send",
            lambda _session, method, url, **kwargs: self.request(method, url, **kwargs),
        )

    def request(self, method: str, url: str, params: Any = None, json: Any = None, headers: Any = None,
                timeout: Any = None, **kwargs: Any) -> _Response:
        method = method.upper()
        parsed = urlparse(url)
        self.calls.append((method, parsed.path))
        if parsed.netloc != self.domain:
            return _Response(404, {"message": "unknown host"})
        if self.down:
            return _Response(503, {"message": "down"})
        if self.rate_limit_next > 0:
            self.rate_limit_next -= 1
            return _Response(429, {"message": "Too Many Requests"}, {"Retry-After": "0"})
        if parsed.path == "/oauth/token":
            ok = (json or {}).get("client_id") == self.client_id and (json or {}).get("client_secret") == self.client_secret
            return _Response(200, {"access_token": "mgmt-token", "expires_in": 86400}) if ok else _Response(
                401, {"error": "access_denied"})
        if not str((headers or {}).get("Authorization") or "").endswith("mgmt-token"):
            return _Response(401, {"message": "Unauthorized"})
        segments = [unquote(s) for s in parsed.path.removeprefix("/api/v2/").split("/") if s]
        return self._route(method, segments, dict(params or {}), json)

    def _route(self, method: str, seg: list[str], params: dict[str, Any], body: Any) -> _Response:
        handler = {
            "users": self._users,
            "organizations": self._organizations,
            "roles": self._roles,
            "connections": self._connections,
            "users-by-email": self._users_by_email,
        }.get(seg[0])
        if handler is None:
            return _Response(404, {"message": "not found"})
        return handler(method, seg[1:], params, body)

    @staticmethod
    def _page(items: list[Any], params: dict[str, Any], key: str) -> _Response:
        page, per_page = int(params.get("page", 0)), int(params.get("per_page", 50))
        chunk = items[page * per_page:(page + 1) * per_page]
        if str(params.get("include_totals")).lower() == "true":
            return _Response(200, {key: chunk, "total": len(items), "start": page * per_page, "limit": per_page})
        return _Response(200, chunk)

    # users
    def _users_by_email(self, method: str, rest: list[str], params: dict[str, Any], body: Any) -> _Response:
        email = str(params.get("email") or "").lower()
        return _Response(200, [u for u in self.users.values() if str(u.get("email") or "").lower() == email])

    def _users(self, method: str, rest: list[str], params: dict[str, Any], body: Any) -> _Response:
        if not rest and method == "GET":
            return self._page(sorted(self._search(str(params.get("q") or "")), key=lambda u: u["user_id"]),
                              params, "users")
        if not rest and method == "POST":
            if any(u["username"] == body.get("username") for u in self.users.values()):
                return _Response(409, {"message": "The user already exists."})
            user = self.add_user(body["username"], email=body.get("email"))
            user["email_verified"] = bool(body.get("email_verified"))
            if body.get("app_metadata"):
                user["app_metadata"] = dict(body["app_metadata"])
            return _Response(201, user)
        user = self.users.get(rest[0])
        if user is None:
            return _Response(404, {"message": "user not found"})
        if len(rest) == 1 and method == "DELETE":
            del self.users[rest[0]]
            for org_members in self.members.values():
                org_members.discard(rest[0])
            return _Response(204)
        if len(rest) == 1 and method == "GET":
            return _Response(200, user)
        if rest[1:] == ["organizations"] and method == "GET":
            orgs = [o for oid, o in sorted(self.orgs.items()) if rest[0] in self.members.get(oid, set())]
            return self._page(orgs, params, "organizations")
        return _Response(404, {"message": "not found"})

    def _search(self, q: str) -> list[dict[str, Any]]:
        if q in ("", "*:*"):
            return list(self.users.values())
        ids = re.match(r'^user_id:\((.*)\)$', q)
        if ids:
            wanted = {jsonlib.loads(part.strip()) for part in ids.group(1).split(" OR ")}
            return [u for uid, u in self.users.items() if uid in wanted]
        found: list[dict[str, Any]] = []
        for clause in q.split(" OR "):
            field_name, _, value = clause.partition(":")
            for user in self.users.values():
                current: Any = user
                for part in field_name.split("."):
                    current = current.get(part) if isinstance(current, dict) else None
                current = str(current or "")
                if value.endswith("*"):
                    hit = current.lower().startswith(value[:-1].lower())
                else:
                    hit = current.lower() == str(jsonlib.loads(value)).lower()
                if hit and user not in found:
                    found.append(user)
        return found

    # organizations
    def _org_by_ref(self, value: str) -> dict[str, Any] | None:
        return self.orgs.get(value)

    def _organizations(self, method: str, rest: list[str], params: dict[str, Any], body: Any) -> _Response:
        if not rest:
            if method == "GET":
                return self._page([o for _, o in sorted(self.orgs.items())], params, "organizations")
            if method == "POST":
                if any(o["name"] == body["name"] for o in self.orgs.values()):
                    return _Response(409, {"message": "An organization with this name already exists."})
                org = self.add_org(body["name"], display_name=body.get("display_name"))
                org["metadata"] = dict(body.get("metadata") or {})
                return _Response(201, org)
        if rest[0] == "name" and len(rest) == 2 and method == "GET":
            org = next((o for o in self.orgs.values() if o["name"] == rest[1]), None)
            return _Response(200, org) if org else _Response(404, {"message": "No organization found by that name"})
        org = self._org_by_ref(rest[0])
        if org is None:
            return _Response(404, {"message": "No organization found by that id"})
        org_id = org["id"]
        if len(rest) == 1:
            if method == "GET":
                return _Response(200, org)
            if method == "PATCH":
                org.update({k: v for k, v in body.items() if k in ("display_name", "metadata")})
                return _Response(200, org)
            if method == "DELETE":
                del self.orgs[org_id]
                self.members.pop(org_id, None)
                return _Response(204)
        if rest[1:] == ["enabled_connections"] and method == "POST":
            self.enabled_connections.setdefault(org_id, set()).add(body["connection_id"])
            return _Response(201, body)
        if rest[1:] == ["members"]:
            if method == "GET":
                include_roles = "roles" in str(params.get("fields") or "")
                items = []
                for uid in sorted(self.members[org_id]):
                    user = self.users[uid]
                    item = {"user_id": uid, "email": user["email"], "name": user["name"]}
                    if include_roles:
                        item["roles"] = [{"id": rid, "name": self.roles[rid]["name"]}
                                         for rid in sorted(self.member_roles.get((org_id, uid), set()))
                                         if rid in self.roles]
                    items.append(item)
                return self._page(items, params, "members")
            if method == "POST":
                self.members[org_id].update(body["members"])
                return _Response(204)
            if method == "DELETE":
                for uid in body["members"]:
                    self.members[org_id].discard(uid)
                    self.member_roles.pop((org_id, uid), None)
                return _Response(204)
        if len(rest) == 4 and rest[1] == "members" and rest[3] == "roles":
            uid = rest[2]
            if uid not in self.members[org_id]:
                return _Response(404, {"message": "member not found"})
            assigned = self.member_roles.setdefault((org_id, uid), set())
            if method == "GET":
                return self._page([self.roles[r] for r in sorted(assigned) if r in self.roles], params, "roles")
            if method == "POST":
                assigned.update(body["roles"])
                return _Response(204)
            if method == "DELETE":
                assigned.difference_update(body["roles"])
                return _Response(204)
        return _Response(404, {"message": "not found"})

    # roles
    def _roles(self, method: str, rest: list[str], params: dict[str, Any], body: Any) -> _Response:
        if not rest:
            if method == "GET":
                needle = str(params.get("name_filter") or "").lower()
                items = [r for _, r in sorted(self.roles.items()) if needle in r["name"].lower()]
                return self._page(items, params, "roles")
            if method == "POST":
                if any(r["name"] == body["name"] for r in self.roles.values()):
                    return _Response(409, {"message": "Role already exists"})
                return _Response(200, self.add_role(body["name"]))
        role = self.roles.get(rest[0])
        if role is None:
            return _Response(404, {"message": "role not found"})
        if len(rest) == 1:
            if method == "PATCH":
                role.update({k: v for k, v in body.items() if k in ("name", "description")})
                return _Response(200, role)
            if method == "DELETE":
                del self.roles[rest[0]]
                for assigned in self.member_roles.values():
                    assigned.discard(rest[0])
                return _Response(204)
        if rest[1:] == ["permissions"]:
            perms = self.role_permissions.setdefault(rest[0], set())
            pairs = {(p["resource_server_identifier"], p["permission_name"]) for p in (body or {}).get("permissions", [])}
            if method == "GET":
                items = [{"resource_server_identifier": rs, "permission_name": name} for rs, name in sorted(perms)]
                return self._page(items, params, "permissions")
            if method == "POST":
                perms.update(pairs)
                return _Response(201)
            if method == "DELETE":
                perms.difference_update(pairs)
                return _Response(204)
        return _Response(404, {"message": "not found"})

    def _connections(self, method: str, rest: list[str], params: dict[str, Any], body: Any) -> _Response:
        if method == "GET" and not rest:
            items = [{"id": self.connection_id, "name": self.connection}]
            return _Response(200, [c for c in items if not params.get("name") or c["name"] == params["name"]])
        return _Response(404, {"message": "not found"})
