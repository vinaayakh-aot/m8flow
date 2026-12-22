"""Auth0 directory: m8flow's tenants, groups and members on the Management API.

The mapping (the cross-IdP contract, see ``docs/how-to/use-auth0.md``):

- tenant  -> Auth0 organization. ``name`` is the tenant alias, ``display_name``
  the tenant name, ``metadata.m8flow_tenant_id`` the m8flow tenant id.
- group   -> Auth0 role named ``<tenant-alias>/<group>``, assigned to org
  members. Auth0 roles are global, so the prefix scopes them to one tenant.
- group's m8flow roles -> the role's permissions ``m8flow:<role>`` on the
  m8flow API. A default group without permissions falls back to the default
  table (``Designers`` -> ``editor``), as Keycloak does.
- member  -> organization member.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from m8flow_backend.integrations.auth.auth0.management import Auth0ManagementClient, ManagementApiError
from m8flow_backend.integrations.auth.auth0.settings import (
    GROUP_SEPARATOR,
    PERMISSION_PREFIX,
    TENANT_ID_METADATA_KEY,
    Auth0Settings,
)
from m8flow_backend.integrations.auth.base.capabilities import SupportsDirectoryAdmin
from m8flow_backend.integrations.auth.base.errors import DirectoryRequestRejected, TenantNotFound, UserNotFound
from m8flow_backend.integrations.auth.base.models import Group, Membership, Tenant, TenantRef, User
from m8flow_backend.integrations.auth.base.roles import (
    DEFAULT_GROUP_FOR_TENANT_ROLE,
    DEFAULT_TENANT_ROLE_FOR_GROUP,
    normalize_tenant_role_names,
)

logger = logging.getLogger(__name__)

_USER_BATCH = 40


def tenant_ref_for_organization(org: dict[str, Any]) -> TenantRef:
    metadata = org.get("metadata") if isinstance(org.get("metadata"), dict) else {}
    tenant_id = str(metadata.get(TENANT_ID_METADATA_KEY) or org.get("id") or "").strip() or None
    alias = str(org.get("name") or "").strip() or None
    name = str(org.get("display_name") or "").strip() or alias
    return TenantRef(id=tenant_id, alias=alias, name=name)


def role_name_for_group(alias: str, group_name: str) -> str:
    return f"{alias}{GROUP_SEPARATOR}{group_name}"


def group_name_from_role(alias: str, role_name: str) -> str | None:
    prefix = f"{alias}{GROUP_SEPARATOR}"
    if isinstance(role_name, str) and role_name.startswith(prefix) and len(role_name) > len(prefix):
        return role_name[len(prefix):]
    return None


def _lucene_quote(value: str) -> str:
    return json.dumps(str(value))


#: ``app_metadata`` key holding the m8flow username of a user whose Auth0
#: username had to differ from it (see ``_auth0_username``).
USERNAME_METADATA_KEY = "m8flow_username"
_METADATA_USERNAME_FIELD = f"app_metadata.{USERNAME_METADATA_KEY}"
#: What an Auth0 database connection accepts as a username by default: up to
#: 15 characters, and never an email address.
#: Concurrent per-organization role lookups in ``list_memberships``; kept
#: low so one user's lookup stays well inside Auth0's Management API rate limit.
_MEMBERSHIP_LOOKUP_WORKERS = 4
_AUTH0_USERNAME = re.compile(r"^[A-Za-z0-9_+\-.!#$'^`~]{1,15}$")


def _auth0_username(username: str) -> str:
    """``username`` when Auth0 accepts it as is, otherwise a stable short
    name derived from it. m8flow usernames are often email addresses
    (invitations use the invitee's), which Auth0 refuses as usernames."""
    if _AUTH0_USERNAME.match(username):
        return username
    return "u" + hashlib.sha256(username.lower().encode()).hexdigest()[:14]


def _best_match(users: list[dict[str, Any]], username: str) -> dict[str, Any] | None:
    """The user whose m8flow username is ``username``, else whose Auth0
    username is, else whose email is."""
    exact = [u for u in users if m8flow_username(u) == username] or [
        u for u in users if u.get("username") == username
    ] or [
        u for u in users if str(u.get("email") or "").lower() == username.lower()
    ]
    return exact[0] if exact else None


def m8flow_username(raw: dict[str, Any]) -> str | None:
    """The m8flow username of an Auth0 user: the one m8flow created it with,
    else its Auth0 username, else its email."""
    metadata = raw.get("app_metadata") if isinstance(raw.get("app_metadata"), dict) else {}
    return metadata.get(USERNAME_METADATA_KEY) or raw.get("username") or raw.get("email")


#: Characters with a meaning in Auth0's Lucene user-search syntax.
_LUCENE_SPECIAL = set('+-&|!(){}[]^"~*?:\\/ ')


def _lucene_escape(value: str) -> str:
    """``value`` as literal search text (for a prefix query: the ``*`` is
    added after escaping)."""
    return "".join(f"\\{ch}" if ch in _LUCENE_SPECIAL else ch for ch in value)


class Auth0Directory(SupportsDirectoryAdmin):
    def __init__(self, settings: Auth0Settings, client: Auth0ManagementClient | None = None) -> None:
        self._settings = settings
        self._api = client or Auth0ManagementClient(
            base_url=settings.management_base_url,
            token_url=settings.token_url,
            audience=settings.management_audience,
            client_id=settings.mgmt_client_id,
            client_secret=settings.mgmt_client_secret,
        )
        self._lock = threading.Lock()
        self._org_id_by_ref: dict[str, str] = {}
        self._role_permissions: dict[str, tuple[str, ...]] = {}
        self._connection_id: str | None = None

    @property
    def api(self) -> Auth0ManagementClient:
        return self._api

    # --- organizations -----------------------------------------------------

    def _is_platform_organization(self, org: dict[str, Any]) -> bool:
        return bool(self._settings.platform_organization) and org.get("id") == self._settings.platform_organization

    def _organization(self, tenant_ref: TenantRef) -> dict[str, Any]:
        """The organization of an m8flow tenant. Never the platform
        organization: it is not a tenant, so no tenant operation (members,
        groups, roles, rename, delete, switch) can reach it."""
        org = self._find_organization(tenant_ref)
        if self._is_platform_organization(org):
            raise TenantNotFound("The platform organization is not an m8flow tenant")
        return org

    def _find_organization(self, tenant_ref: TenantRef) -> dict[str, Any]:
        seg = self._api.segment
        for value in (tenant_ref.id, tenant_ref.alias):
            if not value:
                continue
            with self._lock:
                cached = self._org_id_by_ref.get(value)
            org_id = cached or (value if value.startswith("org_") else None)
            if org_id:
                org = self._api.get(f"organizations/{seg(org_id)}", allow_404=True)
                if org:
                    return self._remember(org)
        if tenant_ref.alias:
            org = self._api.get(f"organizations/name/{seg(tenant_ref.alias)}", allow_404=True)
            if org:
                return self._remember(org)
        wanted = {v for v in (tenant_ref.id, tenant_ref.alias) if v}
        if wanted:
            for org in self._api.paginate("organizations", key="organizations"):
                ref = tenant_ref_for_organization(org)
                if wanted & {ref.id, ref.alias, org.get("id")}:
                    return self._remember(org)
        raise TenantNotFound(f"No Auth0 organization for tenant {tenant_ref.id or tenant_ref.alias!r}")

    def _remember(self, org: dict[str, Any]) -> dict[str, Any]:
        if self._is_platform_organization(org):
            return org
        ref = tenant_ref_for_organization(org)
        with self._lock:
            for key in (ref.id, ref.alias, org.get("id")):
                if key:
                    self._org_id_by_ref[key] = org["id"]
        return org

    def _forget(self, org_id: str) -> None:
        with self._lock:
            for key in [k for k, v in self._org_id_by_ref.items() if v == org_id]:
                del self._org_id_by_ref[key]

    def organization_id(self, tenant_ref: TenantRef) -> str:
        """The Auth0 ``org_…`` id for a tenant (used for ``organization=`` on authorize).

        A tenant seen before is answered from the id cache, without asking
        Auth0 again: a tenant switch only needs the id, and a stale one (the
        organization was deleted by another process) fails at Auth0's
        authorize endpoint."""
        for value in (tenant_ref.id, tenant_ref.alias):
            if value:
                with self._lock:
                    cached = self._org_id_by_ref.get(value)
                if cached:
                    return cached
        return self._organization(tenant_ref)["id"]

    def get_tenant(self, tenant_ref: TenantRef) -> Tenant:
        org = self._organization(tenant_ref)
        ref = tenant_ref_for_organization(org)
        return Tenant(ref=ref, display_name=ref.name)

    def create_tenant(self, *, alias: str, name: str | None = None, tenant_id: str | None = None) -> Tenant:
        alias = alias.strip()
        org = self._api.post(
            "organizations",
            {
                "name": alias,
                "display_name": (name or alias).strip(),
                "metadata": {TENANT_ID_METADATA_KEY: tenant_id or str(uuid.uuid4())},
            },
        )
        self._remember(org)
        connection_id = self._connection()
        if connection_id:
            self._api.post(
                f"organizations/{self._api.segment(org['id'])}/enabled_connections",
                {"connection_id": connection_id, "assign_membership_on_login": False},
            )
        ref = tenant_ref_for_organization(org)
        self.ensure_default_groups(ref)
        return Tenant(ref=ref, display_name=ref.name)

    def update_tenant(self, tenant_ref: TenantRef, *, name: str) -> Tenant:
        org = self._organization(tenant_ref)
        updated = self._api.patch(f"organizations/{self._api.segment(org['id'])}", {"display_name": name.strip()})
        ref = tenant_ref_for_organization(updated or {**org, "display_name": name.strip()})
        return Tenant(ref=ref, display_name=ref.name)

    def delete_tenant(self, tenant_ref: TenantRef) -> None:
        org = self._organization(tenant_ref)
        alias = org.get("name") or ""
        for role in self._tenant_roles(alias):
            self._api.delete(f"roles/{self._api.segment(role['id'])}", allow_404=True)
        self._api.delete(f"organizations/{self._api.segment(org['id'])}", allow_404=True)
        self._forget(org["id"])

    def _connection(self) -> str | None:
        if self._connection_id:
            return self._connection_id
        connections = self._api.get("connections", params={"name": self._settings.connection}) or []
        match = next((c for c in connections if c.get("name") == self._settings.connection), None)
        if match is None:
            logger.warning("Auth0 connection %r not found; organizations will have no enabled connection",
                           self._settings.connection)
            return None
        self._connection_id = match["id"]
        return self._connection_id

    # --- users -------------------------------------------------------------

    def _user_by_username(self, username: str) -> dict[str, Any]:
        username = username.strip()
        if not username:
            raise UserNotFound(username)
        if "@" in username:
            # An email-shaped m8flow username is the user's Auth0 email (Auth0
            # refuses emails as usernames). Look it up by email only: Auth0's
            # search index lags writes by seconds, so search would miss a user
            # created a moment ago (accepting an invitation) and still return
            # one deleted a moment ago; the email lookup is immediate.
            found = _best_match(self._api.get("users-by-email", params={"email": username}) or [], username)
            if found is None:
                raise UserNotFound(username)
            return found
        quoted = _lucene_quote(username)
        query = f"{_METADATA_USERNAME_FIELD}:{quoted} OR username:{quoted} OR email:{quoted}"
        found = _best_match(self._api.get("users", params={"q": query, "search_engine": "v3"}) or [], username)
        if found is None:
            raise UserNotFound(username)
        return found

    def _users_by_ids(self, user_ids: list[str]) -> dict[str, dict[str, Any]]:
        found: dict[str, dict[str, Any]] = {}
        for start in range(0, len(user_ids), _USER_BATCH):
            batch = user_ids[start:start + _USER_BATCH]
            query = "user_id:(" + " OR ".join(_lucene_quote(uid) for uid in batch) + ")"
            for user in self._api.get("users", params={"q": query, "search_engine": "v3"}) or []:
                found[user.get("user_id")] = user
        return found

    @staticmethod
    def _user(raw: dict[str, Any]) -> User:
        username = m8flow_username(raw) or raw.get("user_id")
        return User(
            subject=str(raw.get("user_id")),
            username=username,
            email=raw.get("email"),
            display_name=raw.get("name") or username,
        )

    def get_user(self, *, username: str) -> User:
        return self._user(self._user_by_username(username))

    def search_users(self, *, query: str, limit: int = 50, offset: int = 0) -> list[User]:
        text = _lucene_escape(query.strip())
        q = f"username:{text}* OR email:{text}* OR name:{text}*" if text else "*:*"
        users = self._api.get(
            "users",
            params={"q": q, "search_engine": "v3", "per_page": min(max(limit, 1), 100), "page": offset // max(limit, 1)},
        ) or []
        return [self._user(u) for u in users]

    def create_user(
        self,
        *,
        username: str,
        authentication_identifier: str,
        email: str | None = None,
        password: str | None = None,
    ) -> User:
        del authentication_identifier  # one Auth0 tenant: the connection decides
        if not email:
            raise ValueError("Auth0 database users need an email address")
        username = username.strip()
        auth0_username = _auth0_username(username)
        body = {
            "connection": self._settings.connection,
            "username": auth0_username,
            "email": email.strip(),
            "password": password or secrets.token_urlsafe(24) + "aA1!",
            # As Keycloak does: users are created by an admin or by accepting
            # an invitation sent to this address, so the address is verified.
            "email_verified": True,
        }
        if auth0_username != username:
            # The post-login Action and this directory read it back, so the
            # user keeps ``username`` in m8flow.
            body["app_metadata"] = {USERNAME_METADATA_KEY: username}
        try:
            created = self._api.post("users", body)
        except ManagementApiError as error:
            # 400: Auth0 refused the input (password policy, username rules);
            # 409: the user already exists. Both are the caller's to fix.
            if error.status in (400, 409):
                raise DirectoryRequestRejected(error.detail or "Auth0 rejected the new user") from error
            raise
        return self._user(created)

    def delete_user(self, *, username: str, authentication_identifier: str) -> None:
        del authentication_identifier
        user = self._user_by_username(username)
        self._api.delete(f"users/{self._api.segment(user['user_id'])}", allow_404=True)

    # --- members -----------------------------------------------------------

    def _members(self, org_id: str) -> list[dict[str, Any]]:
        return self._api.paginate(
            f"organizations/{self._api.segment(org_id)}/members",
            key="members",
            params={"fields": "user_id,email,name,roles", "include_fields": "true"},
        )

    def _is_member(self, org_id: str, user_id: str) -> bool:
        orgs = self._api.paginate(f"users/{self._api.segment(user_id)}/organizations", key="organizations")
        return any(o.get("id") == org_id for o in orgs)

    def add_member(self, *, username: str, tenant_ref: TenantRef) -> Membership:
        org = self._organization(tenant_ref)
        user = self._user_by_username(username)
        self._api.post(f"organizations/{self._api.segment(org['id'])}/members", {"members": [user["user_id"]]})
        return Membership(tenant_ref=tenant_ref_for_organization(org))

    def remove_member(self, *, username: str, tenant_ref: TenantRef) -> None:
        org = self._organization(tenant_ref)
        user = self._user_by_username(username)
        self._api.delete(f"organizations/{self._api.segment(org['id'])}/members", {"members": [user["user_id"]]})

    def get_member(self, *, username: str, tenant_ref: TenantRef) -> User:
        org = self._organization(tenant_ref)
        user = self._user_by_username(username)
        if not self._is_member(org["id"], user["user_id"]):
            raise UserNotFound(f"{username!r} is not a member of {org.get('name')!r}")
        return self._user(user)

    def list_members(self, *, tenant_ref: TenantRef, query: str = "", limit: int = 50, offset: int = 0) -> list[User]:
        org = self._organization(tenant_ref)
        members = self._members(org["id"])
        users = self._users_by_ids([m["user_id"] for m in members if m.get("user_id")])
        result = [self._user(users.get(m["user_id"]) or m) for m in members if m.get("user_id")]
        text = query.strip().lower()
        if text:
            result = [
                u for u in result
                if any(text in str(v or "").lower() for v in (u.username, u.email, u.display_name))
            ]
        result.sort(key=lambda u: (u.username or "").lower())
        return result[offset:offset + limit]

    # --- groups (Auth0 roles named <alias>/<group>) ----------------------------

    def _tenant_roles(self, alias: str) -> list[dict[str, Any]]:
        prefix = f"{alias}{GROUP_SEPARATOR}"
        roles = self._api.paginate("roles", key="roles", params={"name_filter": prefix})
        return [r for r in roles if str(r.get("name") or "").startswith(prefix)]

    def _role(self, group: Group) -> tuple[dict[str, Any], dict[str, Any]]:
        if group.tenant_ref is None:
            raise ValueError("group tenant_ref is required")
        org = self._organization(group.tenant_ref)
        name = role_name_for_group(org["name"], group.identifier.strip())
        match = next((r for r in self._tenant_roles(org["name"]) if r.get("name") == name), None)
        if match is None:
            raise ValueError(f"Group '{group.identifier}' could not be found in tenant '{org['name']}'.")
        return org, match

    def _group(self, org: dict[str, Any], role: dict[str, Any]) -> Group:
        name = group_name_from_role(org["name"], role.get("name") or "") or ""
        return Group(identifier=name, tenant_ref=tenant_ref_for_organization(org), path=role.get("name"))

    def list_groups(self, tenant_ref: TenantRef) -> list[Group]:
        org = self._organization(tenant_ref)
        groups = [self._group(org, role) for role in self._tenant_roles(org["name"])]
        return sorted(groups, key=lambda g: g.identifier.lower())

    def create_group(self, tenant_ref: TenantRef, *, identifier: str) -> Group:
        org = self._organization(tenant_ref)
        name = role_name_for_group(org["name"], identifier.strip())
        role = self._api.post("roles", {"name": name, "description": f"m8flow group {identifier.strip()!r}"})
        return self._group(org, role)

    def delete_group(self, group: Group) -> None:
        _, role = self._role(group)
        self._api.delete(f"roles/{self._api.segment(role['id'])}", allow_404=True)
        self._forget_role(role["id"])

    def rename_group(self, group: Group, *, identifier: str, roles: list[str] | None = None) -> Group:
        org, role = self._role(group)
        name = role_name_for_group(org["name"], identifier.strip())
        updated = self._api.patch(f"roles/{self._api.segment(role['id'])}", {"name": name}) or {**role, "name": name}
        renamed = self._group(org, updated)
        if roles is not None:
            renamed = self.set_group_roles(renamed, roles=roles)
        return renamed

    def add_group_member(self, group: Group, *, username: str) -> None:
        org, role = self._role(group)
        user = self._user_by_username(username)
        self._api.post(
            f"organizations/{self._api.segment(org['id'])}/members/{self._api.segment(user['user_id'])}/roles",
            {"roles": [role["id"]]},
        )

    def remove_group_member(self, group: Group, *, username: str) -> None:
        org, role = self._role(group)
        user = self._user_by_username(username)
        self._api.delete(
            f"organizations/{self._api.segment(org['id'])}/members/{self._api.segment(user['user_id'])}/roles",
            {"roles": [role["id"]]},
        )

    def list_group_members(self, group: Group) -> list[User]:
        org, role = self._role(group)
        members = [
            m for m in self._members(org["id"])
            if any(r.get("id") == role["id"] for r in (m.get("roles") or []))
        ]
        users = self._users_by_ids([m["user_id"] for m in members])
        return [self._user(users.get(m["user_id"]) or m) for m in members]

    def _member_roles(self, org_id: str, user_id: str) -> list[dict[str, Any]]:
        return self._api.paginate(
            f"organizations/{self._api.segment(org_id)}/members/{self._api.segment(user_id)}/roles", key="roles"
        )

    def list_member_groups(self, *, username: str, tenant_ref: TenantRef) -> list[Group]:
        org = self._organization(tenant_ref)
        user = self._user_by_username(username)
        return [
            self._group(org, role)
            for role in self._member_roles(org["id"], user["user_id"])
            if group_name_from_role(org["name"], role.get("name") or "")
        ]

    # --- group -> m8flow roles (role permissions) ------------------------------

    def _permissions(self, role_id: str) -> tuple[str, ...]:
        with self._lock:
            cached = self._role_permissions.get(role_id)
        if cached is not None:
            return cached
        permissions = self._api.paginate(f"roles/{self._api.segment(role_id)}/permissions", key="permissions")
        names = tuple(
            p["permission_name"][len(PERMISSION_PREFIX):]
            for p in permissions
            if p.get("resource_server_identifier") == self._settings.api_identifier
            and str(p.get("permission_name") or "").startswith(PERMISSION_PREFIX)
        )
        with self._lock:
            self._role_permissions[role_id] = names
        return names

    def _forget_role(self, role_id: str) -> None:
        with self._lock:
            self._role_permissions.pop(role_id, None)

    def _neutral_roles(self, group_name: str, role_id: str) -> list[str]:
        roles = list(normalize_tenant_role_names(self._permissions(role_id)))
        if not roles and group_name in DEFAULT_TENANT_ROLE_FOR_GROUP:
            roles = [DEFAULT_TENANT_ROLE_FOR_GROUP[group_name]]
        return roles

    def roles_for_group(self, group: Group) -> list[str]:
        _, role = self._role(group)
        return self._neutral_roles(group.identifier.strip(), role["id"])

    def set_group_roles(self, group: Group, *, roles: list[str]) -> Group:
        org, role = self._role(group)
        wanted = set(normalize_tenant_role_names(roles))
        current = set(self._permissions(role["id"]))
        path = f"roles/{self._api.segment(role['id'])}/permissions"

        def body(names: set[str]) -> dict[str, Any]:
            return {
                "permissions": [
                    {"resource_server_identifier": self._settings.api_identifier,
                     "permission_name": f"{PERMISSION_PREFIX}{name}"}
                    for name in sorted(names)
                ]
            }

        if current - wanted:
            self._api.delete(path, body(current - wanted))
        if wanted - current:
            self._api.post(path, body(wanted - current))
        self._forget_role(role["id"])
        return self._group(org, role)

    def ensure_default_groups(self, tenant_ref: TenantRef) -> list[Group]:
        org = self._organization(tenant_ref)
        existing = {g.identifier: g for g in self.list_groups(tenant_ref)}
        groups: list[Group] = []
        for role_name, group_name in DEFAULT_GROUP_FOR_TENANT_ROLE.items():
            group = existing.get(group_name) or self.create_group(tenant_ref, identifier=group_name)
            # Only a group with no m8flow permissions gets the default; an
            # admin's own mapping for a default group is kept.
            if not self._permissions(self._role(group)[1]["id"]):
                group = self.set_group_roles(group, roles=[role_name])
            groups.append(Group(identifier=group.identifier, tenant_ref=tenant_ref_for_organization(org), path=group.path))
        return groups

    # --- direct role assignment = default group membership ---------------------

    def assign_roles(self, *, username: str, tenant_ref: TenantRef, roles: list[str]) -> Membership:
        org = self._organization(tenant_ref)
        ref = tenant_ref_for_organization(org)
        for role_name in normalize_tenant_role_names(roles):
            self.add_group_member(Group(identifier=DEFAULT_GROUP_FOR_TENANT_ROLE[role_name], tenant_ref=ref),
                                  username=username)
        return Membership(tenant_ref=ref, roles=list(normalize_tenant_role_names(roles)))

    def remove_roles(self, *, username: str, tenant_ref: TenantRef, roles: list[str]) -> None:
        org = self._organization(tenant_ref)
        ref = tenant_ref_for_organization(org)
        for role_name in normalize_tenant_role_names(roles):
            self.remove_group_member(Group(identifier=DEFAULT_GROUP_FOR_TENANT_ROLE[role_name], tenant_ref=ref),
                                     username=username)

    # --- memberships (the switcher / enrichment source) ------------------------

    def list_memberships(self, *, username: str) -> list[Membership]:
        try:
            user = self._user_by_username(username)
        except UserNotFound:
            return []
        orgs = [
            org
            for org in self._api.paginate(f"users/{self._api.segment(user['user_id'])}/organizations", key="organizations")
            if not self._is_platform_organization(org)
        ]
        for org in orgs:
            self._remember(org)

        def membership(org: dict[str, Any]) -> Membership:
            groups: list[str] = []
            roles: list[str] = []
            for role in self._member_roles(org["id"], user["user_id"]):
                group_name = group_name_from_role(org.get("name") or "", role.get("name") or "")
                if group_name is None:
                    continue
                groups.append(group_name)
                roles.extend(self._neutral_roles(group_name, role["id"]))
            return Membership(
                tenant_ref=tenant_ref_for_organization(org),
                roles=list(dict.fromkeys(roles)),
                groups=list(dict.fromkeys(groups)),
                roles_complete=True,
            )

        if len(orgs) <= 1:
            return [membership(org) for org in orgs]
        # One Management API round trip per organization: run them at the same
        # time so a user in N tenants waits about one round trip, not N.
        # (``map`` keeps the organizations' order and re-raises any failure.)
        with ThreadPoolExecutor(max_workers=min(len(orgs), _MEMBERSHIP_LOOKUP_WORKERS)) as pool:
            return list(pool.map(membership, orgs))
