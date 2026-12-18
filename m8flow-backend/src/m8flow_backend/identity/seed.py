"""Seed the identity provider with m8flow's default tenant and users.

It works with any auth provider that supports directory administration
(``tenant_admin``, ``group_admin``, ``user_admin``), through
``get_auth_provider()`` only, so a new provider needs no seed of its own.
It makes sure that:

1. the default tenant (``provider.default_tenant_ref()``, ``m8flow``) exists,
   with the default groups (``Administrators`` ... ``Viewers``);
2. the default users exist: ``admin``, ``editor``, ``integrator``,
   ``reviewer``, ``submitter`` and ``viewer``;
3. each user is a member of the default tenant and in the default group of
   their role (``admin`` in ``Administrators``, ``editor`` in ``Designers``...).

Every step checks before it writes, so it is safe to run again, and on a
Keycloak stack, whose realm import already creates all of this, it changes
nothing. The m8flow database needs no seeding: its migrations create the
default tenant row, and requests match the token's tenant to it by slug.

A new user's password is their user name (``editor``/``editor``), as in the
Keycloak realm import; the IdP's password policy must allow that. Set
``M8FLOW_SEED_PASSWORD`` to give every new user that password instead.
Existing users keep their password. Use the seed on local and test setups only.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from m8flow_backend.integrations.auth import get_auth_provider
from m8flow_backend.integrations.auth.base.errors import CapabilityNotSupported, TenantNotFound, UserNotFound
from m8flow_backend.integrations.auth.base.models import Group, TenantRef
from m8flow_backend.integrations.auth.base.provider import AuthProvider
from m8flow_backend.integrations.auth.base.roles import DEFAULT_GROUP_FOR_TENANT_ROLE

#: The default users and their tenant role. Groups follow from the role.
DEFAULT_USER_ROLES: tuple[tuple[str, str], ...] = (
    ("admin", "tenant-admin"),
    ("editor", "editor"),
    ("integrator", "integrator"),
    ("reviewer", "reviewer"),
    ("submitter", "submitter"),
    ("viewer", "viewer"),
)
DEFAULT_EMAIL_DOMAIN = "example.com"
PASSWORD_ENV = "M8FLOW_SEED_PASSWORD"
#: Some IdPs (Auth0) find a new user by search only after a few seconds.
SEARCH_WAIT_SECONDS = 60


class SeedNotSupported(RuntimeError):
    """The active provider has no directory administration to seed through."""


@dataclass(frozen=True)
class SeedResult:
    tenant: TenantRef
    tenant_created: bool
    users_created: tuple[str, ...]
    users_existing: tuple[str, ...]


def seed(
    provider: AuthProvider | None = None,
    *,
    password: str | None = None,
    users: tuple[tuple[str, str], ...] = DEFAULT_USER_ROLES,
    email_domain: str = DEFAULT_EMAIL_DOMAIN,
    log: Callable[[str], None] = print,
) -> SeedResult:
    provider = provider or get_auth_provider()
    try:
        tenants, groups, user_admin = provider.tenant_admin, provider.group_admin, provider.user_admin
    except CapabilityNotSupported as error:
        raise SeedNotSupported(
            f"The {type(provider).__name__} auth provider has no directory administration; "
            "create the default tenant and users in the identity provider itself"
        ) from error
    issuer = provider.default_issuer()
    wanted = provider.default_tenant_ref()

    try:
        tenant = tenants.get_tenant(wanted).ref
        groups.ensure_default_groups(tenant)
        log(f"tenant {tenant.alias} exists; default groups ensured")
        tenant_created = False
    except TenantNotFound:
        tenant = tenants.create_tenant(alias=wanted.alias or "", name=wanted.name).ref
        groups.ensure_default_groups(tenant)
        log(f"created tenant {tenant.alias} with the default groups")
        tenant_created = True

    created: list[str] = []
    existing: list[str] = []
    for username, role in users:
        group_name = DEFAULT_GROUP_FOR_TENANT_ROLE[role]
        try:
            provider.get_user(username=username, issuer=issuer)
            existing.append(username)
        except UserNotFound:
            user_admin.create_user(username=username, authentication_identifier=issuer.value,
                                   email=f"{username}@{email_domain}", password=password or username)
            created.append(username)
            _wait_until_found(provider, username)
        tenants.add_member(username=username, tenant_ref=tenant)
        groups.add_group_member(Group(identifier=group_name, tenant_ref=tenant), username=username)
        log(f"{username}: {'created' if username in created else 'exists'}; member of {tenant.alias}, in {group_name}")
    return SeedResult(tenant=tenant, tenant_created=tenant_created, users_created=tuple(created),
                      users_existing=tuple(existing))


def _wait_until_found(provider: AuthProvider, username: str) -> None:
    deadline = time.monotonic() + SEARCH_WAIT_SECONDS
    while True:
        try:
            provider.get_user(username=username, issuer=provider.default_issuer())
            return
        except UserNotFound:
            if time.monotonic() >= deadline:
                raise
            time.sleep(2)


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    env = os.environ if env is None else env
    parser = argparse.ArgumentParser(description="Seed the identity provider with m8flow's default tenant and users.")
    parser.add_argument("--email-domain", default=DEFAULT_EMAIL_DOMAIN)
    args = parser.parse_args(argv)
    try:
        seed(password=(env.get(PASSWORD_ENV) or "").strip() or None, email_domain=args.email_domain)
    except SeedNotSupported as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
