"""Set up an Auth0 tenant for m8flow, idempotently, through the Management API.

It creates or updates:

1. the m8flow API (resource server), with RBAC, "Add Permissions in the
   Access Token", offline access, and one ``m8flow:<role>`` permission per
   m8flow role (``tenant-admin`` ... ``viewer``, plus ``super-admin``);
2. the m8flow Regular Web Application, with the backend callback, the
   designer logout URL, the authorization-code and refresh-token grants,
   ``client_secret_post``, and Organizations allowed ("Both");
3. the database connection, with *Requires Username*, enabled for the app;
4. the post-login Action (``action/post-login.js``), deployed and bound to the
   post-login trigger (other bindings are kept).

Access tokens for the m8flow API live ``--access-token-lifetime`` seconds
(default 1800, as Keycloak's default access-token lifespan), so a removed
member or a revoked role stops working within that time.

With ``--platform`` it sets up a *platform* tenant instead: a second Auth0
tenant whose users are m8flow platform administrators (the role Keycloak's
``master`` realm plays). One Auth0 tenant cannot be both, because m8flow tells
issuers apart by their ``iss``. On top of 1-4 it creates the role
``m8flow super-admin`` with the ``m8flow:super-admin`` permission and, with
``--super-admin-username`` and ``--super-admin-email`` (password from
``M8FLOW_AUTH0_SUPER_ADMIN_PASSWORD``), a user holding it. It then prints the
``M8FLOW_OIDC_PLATFORM_*`` variables to add next to the main tenant's.

With ``--platform-organization [NAME]`` it sets up platform administrators in
*this* tenant instead, without a second one: an organization (default
``m8flow-platform``) that is never an m8flow tenant, the ``m8flow
super-admin`` role, and, with ``--super-admin-username``/``--super-admin-email``,
a member of the organization holding that role there. It prints
``M8FLOW_AUTH0_PLATFORM_ORGANIZATION``. Run it after the main set-up.

With ``--login-page-platform-link`` (and ``--platform-organization``) it also
sets Auth0's login page template so the page links to the platform-admin
sign-in, as the Keycloak theme does, and prints
``M8FLOW_AUTH0_LOGIN_PAGE_PLATFORM_LINK=true``. Auth0 only allows page
templates on a tenant with a custom domain, and only shows them on that
domain; without one this step is skipped with a warning.

It then prints the backend variables. The Management API application it runs
as (``M8FLOW_AUTH0_MGMT_CLIENT_ID``/``_SECRET``) needs these scopes:
``read:resource_servers create:resource_servers update:resource_servers
read:clients create:clients update:clients read:client_keys
read:connections create:connections update:connections
read:connections_options update:connections_options read:actions
create:actions update:actions read:organizations create:organizations
update:organizations delete:organizations create:organization_members
read:organization_members delete:organization_members
create:organization_member_roles read:organization_member_roles
delete:organization_member_roles create:organization_connections
read:roles create:roles update:roles delete:roles read:users create:users
update:users delete:users``, plus ``update:branding`` for
``--login-page-platform-link``.

Run from ``m8flow-backend``::

    python bin/auth0_bootstrap.py --backend-url http://localhost:6840 --designer-url http://localhost:6853

and, for the platform tenant (its own Management API credentials)::

    M8FLOW_AUTH0_MGMT_CLIENT_ID=... M8FLOW_AUTH0_MGMT_CLIENT_SECRET=... \\
    M8FLOW_AUTH0_SUPER_ADMIN_PASSWORD=... \\
    python bin/auth0_bootstrap.py --platform --domain ops-tenant.us.auth0.com \\
        --super-admin-username super-admin --super-admin-email ops@example.com

or, for platform administrators in the same tenant::

    M8FLOW_AUTH0_SUPER_ADMIN_PASSWORD=... \\
    python bin/auth0_bootstrap.py --platform-organization \\
        --super-admin-username super-admin --super-admin-email ops@example.com
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from urllib.parse import urlparse
from typing import Any

from m8flow_backend.integrations.auth.auth0.management import Auth0ManagementClient, ManagementApiError
from m8flow_backend.integrations.auth.auth0.settings import DEFAULT_CONNECTION, PERMISSION_PREFIX
from m8flow_backend.integrations.auth.base.roles import SUPER_ADMIN_ROLE, VALID_TENANT_ROLE_NAMES

ACTION_NAME = "m8flow-post-login"
ACTION_SOURCE = Path(__file__).with_name("action") / "post-login.js"
ACTION_RUNTIME = "node22"
#: Seconds an access token for the m8flow API is valid (Keycloak's default).
DEFAULT_ACCESS_TOKEN_LIFETIME = 1800
#: Auth0's username length limit is 15 by default; allow longer m8flow
#: usernames as they are. (Email addresses are never valid Auth0 usernames;
#: the directory stores those under a generated one, see directory.py.)
USERNAME_MAX_LENGTH = 128
SUPER_ADMIN_ROLE_NAME = "m8flow super-admin"
DEFAULT_PLATFORM_ORGANIZATION = "m8flow-platform"
#: The application ``jwt_configuration`` keys the Management API accepts back.
_JWT_CONFIGURATION_KEYS = ("lifetime_in_seconds", "scopes")


def permission_scopes() -> list[dict[str, str]]:
    roles = sorted(VALID_TENANT_ROLE_NAMES) + [SUPER_ADMIN_ROLE]
    return [{"value": f"{PERMISSION_PREFIX}{role}", "description": f"m8flow role {role}"} for role in roles]


def ensure_api(
    api: Auth0ManagementClient,
    *,
    identifier: str,
    log,
    access_token_lifetime: int = DEFAULT_ACCESS_TOKEN_LIFETIME,
) -> dict[str, Any]:
    wanted = {
        "token_lifetime": access_token_lifetime,
        "token_lifetime_for_web": access_token_lifetime,
        "enforce_policies": True,
        "token_dialect": "access_token_authz",
        "allow_offline_access": True,
        "skip_consent_for_verifiable_first_party_clients": True,
    }
    existing = next(
        (r for r in api.paginate("resource-servers", key="resource_servers") if r.get("identifier") == identifier),
        None,
    )
    if existing is None:
        log(f"create API {identifier}")
        return api.post("resource-servers", {"name": "m8flow", "identifier": identifier, "signing_alg": "RS256",
                                             "scopes": permission_scopes(), **wanted})
    scopes = {s["value"]: s for s in existing.get("scopes") or []}
    scopes.update({s["value"]: s for s in permission_scopes()})
    log(f"update API {identifier}")
    return api.patch(f"resource-servers/{api.segment(existing['id'])}", {"scopes": list(scopes.values()), **wanted})


def ensure_web_app(api: Auth0ManagementClient, *, name: str, backend_url: str, designer_url: str, log) -> dict[str, Any]:
    settings = {
        "app_type": "regular_web",
        "callbacks": [f"{backend_url.rstrip('/')}/v1.0/login_return"],
        "allowed_logout_urls": [designer_url.rstrip("/") + "/"],
        "grant_types": ["authorization_code", "refresh_token"],
        "token_endpoint_auth_method": "client_secret_post",
        "oidc_conformant": True,
        "organization_usage": "allow",
        "organization_require_behavior": "no_prompt",
        # Auth0 asks the user to confirm the app on every sign-in when the
        # callback is a loopback URL; skip that only for local development.
        "skip_non_verifiable_callback_uri_confirmation_prompt": _is_loopback(backend_url),
        "refresh_token": {"rotation_type": "rotating", "expiration_type": "expiring", "leeway": 0,
                          "token_lifetime": 2592000, "infinite_token_lifetime": False,
                          "idle_token_lifetime": 1296000, "infinite_idle_token_lifetime": False},
    }
    clients = api.paginate("clients", key="clients", params={"app_type": "regular_web", "is_global": "false"})
    existing = next((c for c in clients if c.get("name") == name), None)
    # ID tokens signed with RS256 (Auth0 can also sign them with HS256, the
    # client secret, which m8flow refuses: it only accepts public-key keys).
    # Only writable keys go back: Auth0 rejects read-only ones like ``secret_encoded``.
    current = (existing or {}).get("jwt_configuration") or {}
    jwt_configuration = {key: current[key] for key in _JWT_CONFIGURATION_KEYS if key in current} | {"alg": "RS256"}
    if existing is None:
        log(f"create application {name}")
        return api.post("clients", {"name": name, **settings, "jwt_configuration": jwt_configuration})
    log(f"update application {name}")
    return api.patch(f"clients/{api.segment(existing['client_id'])}", {**settings, "jwt_configuration": jwt_configuration})


def _is_loopback(url: str) -> bool:
    return (urlparse(url).hostname or "") in {"localhost", "127.0.0.1", "::1"}


def ensure_connection(api: Auth0ManagementClient, *, name: str, client_id: str, log) -> dict[str, Any]:
    connections = api.get("connections", params={"name": name}) or []
    existing = next((c for c in connections if c.get("name") == name), None)
    if existing is None:
        log(f"create database connection {name}")
        connection = api.post("connections", {"name": name, "strategy": "auth0",
                                              "options": _connection_options({})})
    elif not existing.get("options"):
        # Auth0 hides options without read:connections_options, and a PATCH
        # replaces them all, so writing them back would wipe the connection.
        log(f"WARNING: cannot read the options of {name}; require usernames (up to {USERNAME_MAX_LENGTH} "
            "characters) on it in the dashboard, or grant read:connections_options and "
            "update:connections_options and rerun")
        connection = existing
    elif _connection_options(existing["options"]) == existing["options"]:
        connection = existing
    else:
        log(f"update database connection {name}")
        connection = api.patch(f"connections/{api.segment(existing['id'])}",
                               {"options": _connection_options(existing["options"])})
    # Auth0 no longer accepts ``enabled_clients`` on the connection itself.
    api.patch(f"connections/{api.segment(connection['id'])}/clients", [{"client_id": client_id, "status": True}])
    return connection


def _connection_options(options: dict[str, Any]) -> dict[str, Any]:
    """``options`` with usernames required and allowed up to
    ``USERNAME_MAX_LENGTH`` characters; other options are kept."""
    validation = dict(options.get("validation") or {})
    username = dict(validation.get("username") or {})
    if int(username.get("max") or 15) < USERNAME_MAX_LENGTH:
        username["max"] = USERNAME_MAX_LENGTH
        username.setdefault("min", 1)
    validation["username"] = username
    return {**options, "requires_username": True, "validation": validation}


def ensure_super_admin_role(api: Auth0ManagementClient, *, api_identifier: str, log) -> dict[str, Any]:
    """The platform tenant's role granting ``m8flow:super-admin``."""
    roles = api.get("roles", params={"name_filter": SUPER_ADMIN_ROLE_NAME}) or []
    role = next((r for r in roles if r.get("name") == SUPER_ADMIN_ROLE_NAME), None)
    if role is None:
        log(f"create role {SUPER_ADMIN_ROLE_NAME}")
        role = api.post("roles", {"name": SUPER_ADMIN_ROLE_NAME, "description": "m8flow platform administrator"})
    log(f"grant {PERMISSION_PREFIX}{SUPER_ADMIN_ROLE} to role {SUPER_ADMIN_ROLE_NAME}")
    api.post(
        f"roles/{api.segment(role['id'])}/permissions",
        {"permissions": [{"resource_server_identifier": api_identifier,
                          "permission_name": f"{PERMISSION_PREFIX}{SUPER_ADMIN_ROLE}"}]},
    )
    return role


def ensure_super_admin_user(
    api: Auth0ManagementClient,
    *,
    role_id: str,
    connection: str,
    username: str,
    email: str,
    password: str | None,
    log,
    organization_id: str | None = None,
) -> dict[str, Any]:
    """A platform administrator holding the super-admin role: as a tenant
    role (platform tenant), or as a member of ``organization_id`` holding the
    role there (platform organization; never a tenant-wide role, which Auth0
    would put in tokens for every organization). An existing user (matched by
    email) keeps its password."""
    found = api.get("users-by-email", params={"email": email}) or []
    user = next((u for u in found if any(i.get("connection") == connection for i in u.get("identities") or [])), None)
    if user is None:
        if not password:
            raise ValueError("set M8FLOW_AUTH0_SUPER_ADMIN_PASSWORD to create the super-admin user")
        log(f"create user {username}")
        user = api.post("users", {"connection": connection, "username": username, "email": email,
                                  "password": password, "email_verified": True})
    if organization_id:
        org = api.segment(organization_id)
        log(f"add {username} to the platform organization with role {SUPER_ADMIN_ROLE_NAME}")
        api.post(f"organizations/{org}/members", {"members": [user["user_id"]]})
        api.post(f"organizations/{org}/members/{api.segment(user['user_id'])}/roles", {"roles": [role_id]})
        return user
    log(f"assign role {SUPER_ADMIN_ROLE_NAME} to {username}")
    api.post(f"users/{api.segment(user['user_id'])}/roles", {"roles": [role_id]})
    return user


def ensure_platform_organization(api: Auth0ManagementClient, *, name: str, connection: str, log) -> dict[str, Any]:
    """The organization platform administrators sign in through. It has no
    ``m8flow_tenant_id``: it is not an m8flow tenant."""
    org = api.get(f"organizations/name/{api.segment(name)}", allow_404=True)
    if org is None:
        log(f"create platform organization {name}")
        org = api.post("organizations", {"name": name, "display_name": "m8flow platform administrators"})
    connections = api.get("connections", params={"name": connection}) or []
    found = next((c for c in connections if c.get("name") == connection), None)
    if found is None:
        raise ValueError(f"database connection {connection} not found; run the main set-up first")
    # POST only (as the directory does for tenants): reading enabled
    # connections needs read:organization_connections, which the documented
    # scope list doesn't include. Auth0 answers 409 when it is enabled already.
    try:
        api.post(f"organizations/{api.segment(org['id'])}/enabled_connections",
                 {"connection_id": found["id"], "assign_membership_on_login": False})
        log(f"enable connection {connection} on {name}")
    except ManagementApiError as error:
        if error.status != 409:
            raise
    return org


def login_page_template(*, backend_url: str, designer_url: str, platform_key: str, platform_organization: str) -> str:
    """Auth0's Universal Login page with a "Platform admin sign in" link under
    the sign-in form, except on the platform sign-in itself (Liquid)."""
    link = (f"{backend_url.rstrip('/')}/v1.0/login?authentication_identifier={platform_key}"
            f"&amp;prompt=login&amp;redirect_url={designer_url.rstrip('/')}/")
    return (
        "<!DOCTYPE html>\n<html lang=\"{{locale}}\">\n<head>{%- auth0:head -%}</head>\n"
        "<body class=\"_widget-auto-layout\">\n{%- auth0:widget -%}\n"
        "{% if prompt.name == \"login\" or prompt.name == \"login-id\" %}"
        f"{{% unless organization.id == \"{platform_organization}\" %}}"
        "<div style=\"text-align:center;margin:16px 0;font-family:sans-serif;font-size:14px\">"
        f"<a href=\"{link}\">Platform admin sign in</a></div>"
        "{% endunless %}{% endif %}\n</body>\n</html>\n"
    )


def ensure_login_page_link(api: Auth0ManagementClient, *, template: str, log) -> bool:
    """Set the Universal Login page template. ``False`` (and a warning) when
    Auth0 refuses, typically because the tenant has no custom domain."""
    try:
        api.put("branding/templates/universal-login", {"template": template})
    except ManagementApiError as error:
        log(f"WARNING: Auth0 refused the login page template ({error.status}: {error.detail}). Page templates "
            "need a custom domain on the tenant and the update:branding scope; the designer keeps offering "
            "its own platform-admin sign-in.")
        return False
    log("set the login page template with the platform-admin link")
    return True


def ensure_action(api: Auth0ManagementClient, *, log) -> dict[str, Any]:
    code = ACTION_SOURCE.read_text()
    found = api.get("actions/actions", params={"actionName": ACTION_NAME}) or {}
    existing = next((a for a in found.get("actions", []) if a.get("name") == ACTION_NAME), None)
    if existing is None:
        log(f"create Action {ACTION_NAME}")
        action = api.post("actions/actions", {
            "name": ACTION_NAME, "code": code, "runtime": ACTION_RUNTIME,
            "supported_triggers": [{"id": "post-login", "version": "v3"}],
        })
    else:
        log(f"update Action {ACTION_NAME}")
        action = api.patch(f"actions/actions/{api.segment(existing['id'])}", {"code": code, "runtime": ACTION_RUNTIME})
    api.post(f"actions/actions/{api.segment(action['id'])}/deploy")
    bindings = (api.get("actions/triggers/post-login/bindings") or {}).get("bindings", [])
    refs = [{"ref": {"type": "action_id", "value": b["action"]["id"]}, "display_name": b.get("display_name")}
            for b in bindings if b.get("action", {}).get("id")]
    if not any(r["ref"]["value"] == action["id"] for r in refs):
        log(f"bind Action {ACTION_NAME} to post-login")
        refs.append({"ref": {"type": "action_id", "value": action["id"]}, "display_name": ACTION_NAME})
        api.patch("actions/triggers/post-login/bindings", {"bindings": refs})
    return action


def bootstrap(api: Auth0ManagementClient, *, domain: str, api_identifier: str, app_name: str, backend_url: str,
              designer_url: str, connection: str, log=print,
              access_token_lifetime: int = DEFAULT_ACCESS_TOKEN_LIFETIME) -> dict[str, str]:
    ensure_api(api, identifier=api_identifier, log=log, access_token_lifetime=access_token_lifetime)
    app = ensure_web_app(api, name=app_name, backend_url=backend_url, designer_url=designer_url, log=log)
    ensure_connection(api, name=connection, client_id=app["client_id"], log=log)
    ensure_action(api, log=log)
    return {
        "M8FLOW_AUTH_PROVIDER": "auth0",
        "M8FLOW_OIDC_ISSUER": f"https://{domain}/",
        "M8FLOW_OIDC_CLIENT_ID": app["client_id"],
        "M8FLOW_OIDC_CLIENT_SECRET": app.get("client_secret") or "<copy from the Auth0 dashboard>",
        "M8FLOW_OIDC_AUDIENCES": api_identifier,
        "M8FLOW_OIDC_AUTHORIZE_PARAMS": f"audience={api_identifier}",
        "M8FLOW_OIDC_SCOPES": "openid email profile offline_access",
        "M8FLOW_AUTH0_DOMAIN": domain,
        "M8FLOW_AUTH0_CONNECTION": connection,
        "M8FLOW_AUTH_MEMBERSHIP_CACHE_TTL_SECONDS": "30",
    }


def bootstrap_platform(
    api: Auth0ManagementClient,
    *,
    domain: str,
    api_identifier: str,
    app_name: str,
    backend_url: str,
    designer_url: str,
    connection: str,
    super_admin_username: str | None = None,
    super_admin_email: str | None = None,
    super_admin_password: str | None = None,
    log=print,
    access_token_lifetime: int = DEFAULT_ACCESS_TOKEN_LIFETIME,
) -> dict[str, str]:
    """Set up the platform tenant. ``api_identifier`` must equal the main
    tenant's, so platform tokens carry an audience the backend accepts."""
    ensure_api(api, identifier=api_identifier, log=log, access_token_lifetime=access_token_lifetime)
    app = ensure_web_app(api, name=app_name, backend_url=backend_url, designer_url=designer_url, log=log)
    ensure_connection(api, name=connection, client_id=app["client_id"], log=log)
    ensure_action(api, log=log)
    role = ensure_super_admin_role(api, api_identifier=api_identifier, log=log)
    if super_admin_username or super_admin_email:
        if not (super_admin_username and super_admin_email):
            raise ValueError("give both --super-admin-username and --super-admin-email")
        ensure_super_admin_user(api, role_id=role["id"], connection=connection, username=super_admin_username,
                                email=super_admin_email, password=super_admin_password, log=log)
    return {
        "M8FLOW_OIDC_PLATFORM_ISSUER": f"https://{domain}/",
        "M8FLOW_OIDC_PLATFORM_CLIENT_ID": app["client_id"],
        "M8FLOW_OIDC_PLATFORM_CLIENT_SECRET": app.get("client_secret") or "<copy from the Auth0 dashboard>",
    }


def bootstrap_platform_organization(
    api: Auth0ManagementClient,
    *,
    api_identifier: str,
    connection: str,
    organization_name: str = DEFAULT_PLATFORM_ORGANIZATION,
    super_admin_username: str | None = None,
    super_admin_email: str | None = None,
    super_admin_password: str | None = None,
    login_page_link: bool = False,
    backend_url: str = "http://localhost:6840",
    designer_url: str = "http://localhost:6853",
    platform_key: str = "master",
    log=print,
) -> dict[str, str]:
    """Platform administrators in this tenant, through an organization."""
    if login_page_link and not platform_key:
        raise ValueError("platform_key is required")
    role = ensure_super_admin_role(api, api_identifier=api_identifier, log=log)
    org = ensure_platform_organization(api, name=organization_name, connection=connection, log=log)
    if super_admin_username or super_admin_email:
        if not (super_admin_username and super_admin_email):
            raise ValueError("give both --super-admin-username and --super-admin-email")
        ensure_super_admin_user(api, role_id=role["id"], connection=connection, username=super_admin_username,
                                email=super_admin_email, password=super_admin_password, log=log,
                                organization_id=org["id"])
    env = {"M8FLOW_AUTH0_PLATFORM_ORGANIZATION": org["id"]}
    if login_page_link:
        template = login_page_template(backend_url=backend_url, designer_url=designer_url,
                                       platform_key=platform_key, platform_organization=org["id"])
        if ensure_login_page_link(api, template=template, log=log):
            env["M8FLOW_AUTH0_LOGIN_PAGE_PLATFORM_LINK"] = "true"
    return env


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Set up an Auth0 tenant for m8flow.")
    parser.add_argument("--domain", default=os.environ.get("M8FLOW_AUTH0_DOMAIN"), help="Auth0 tenant domain")
    parser.add_argument("--api-identifier", default=os.environ.get("M8FLOW_AUTH0_API_IDENTIFIER") or "https://api.m8flow.local")
    parser.add_argument("--app-name", default="m8flow")
    parser.add_argument("--backend-url", default="http://localhost:6840")
    parser.add_argument("--designer-url", default="http://localhost:6853")
    parser.add_argument("--connection", default=os.environ.get("M8FLOW_AUTH0_CONNECTION") or DEFAULT_CONNECTION)
    parser.add_argument("--access-token-lifetime", type=int, default=DEFAULT_ACCESS_TOKEN_LIFETIME,
                        help="seconds an m8flow API access token is valid (default %(default)s)")
    parser.add_argument("--platform", action="store_true",
                        help="set up the platform-administrator tenant (a second Auth0 tenant)")
    parser.add_argument("--platform-organization", nargs="?", const=DEFAULT_PLATFORM_ORGANIZATION, default=None,
                        metavar="NAME",
                        help="set up platform administrators in this tenant, through an organization "
                             f"(default name {DEFAULT_PLATFORM_ORGANIZATION})")
    parser.add_argument("--login-page-platform-link", action="store_true",
                        help="with --platform-organization: link the platform sign-in from Auth0's login page "
                             "(needs a custom domain)")
    parser.add_argument("--super-admin-username",
                        help="with --platform or --platform-organization: create this platform administrator")
    parser.add_argument("--super-admin-email", help="the platform administrator's email")
    args = parser.parse_args(argv)
    if args.platform and args.platform_organization:
        parser.error("use --platform or --platform-organization, not both")
    if args.login_page_platform_link and not args.platform_organization:
        parser.error("--login-page-platform-link needs --platform-organization")
    client_id = os.environ.get("M8FLOW_AUTH0_MGMT_CLIENT_ID")
    client_secret = os.environ.get("M8FLOW_AUTH0_MGMT_CLIENT_SECRET")
    if not (args.domain and client_id and client_secret):
        parser.error("set --domain (or M8FLOW_AUTH0_DOMAIN), M8FLOW_AUTH0_MGMT_CLIENT_ID and M8FLOW_AUTH0_MGMT_CLIENT_SECRET")
    api = Auth0ManagementClient(
        base_url=f"https://{args.domain}/api/v2", token_url=f"https://{args.domain}/oauth/token",
        audience=f"https://{args.domain}/api/v2/", client_id=client_id, client_secret=client_secret,
    )
    if args.platform_organization:
        env = bootstrap_platform_organization(
            api, api_identifier=args.api_identifier, connection=args.connection,
            organization_name=args.platform_organization,
            super_admin_username=args.super_admin_username, super_admin_email=args.super_admin_email,
            super_admin_password=os.environ.get("M8FLOW_AUTH0_SUPER_ADMIN_PASSWORD"),
            login_page_link=args.login_page_platform_link, backend_url=args.backend_url,
            designer_url=args.designer_url,
            platform_key=os.environ.get("M8FLOW_OIDC_PLATFORM_ISSUER_KEY") or "master",
        )
        print("\n# Add these to the backend variables:")
        for key, value in env.items():
            print(f"{key}={value}")
        return 0
    if args.platform:
        env = bootstrap_platform(
            api, domain=args.domain, api_identifier=args.api_identifier, app_name=args.app_name,
            backend_url=args.backend_url, designer_url=args.designer_url, connection=args.connection,
            super_admin_username=args.super_admin_username, super_admin_email=args.super_admin_email,
            super_admin_password=os.environ.get("M8FLOW_AUTH0_SUPER_ADMIN_PASSWORD"),
            access_token_lifetime=args.access_token_lifetime,
        )
        print("\n# Add these next to the main tenant's variables (not its M8FLOW_AUTH0_MGMT_* values):")
        for key, value in env.items():
            print(f"{key}={value}")
        return 0
    env = bootstrap(api, domain=args.domain, api_identifier=args.api_identifier, app_name=args.app_name,
                    backend_url=args.backend_url, designer_url=args.designer_url, connection=args.connection,
                    access_token_lifetime=args.access_token_lifetime)
    print("\n# Backend variables (keep the M8FLOW_AUTH0_MGMT_* values you ran this with):")
    for key, value in env.items():
        print(f"{key}={value}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
