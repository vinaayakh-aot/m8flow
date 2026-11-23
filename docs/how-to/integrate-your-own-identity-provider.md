# Integrate your own identity provider with a custom auth provider

Connect m8flow to an OpenID Connect (OIDC) identity provider (IdP) whose tokens
need logic that configuration can't express, by writing a small auth provider
in your own Python package. Your provider extends the built-in `oidc` provider,
so sign-in, token checks, refresh, and logout keep working unchanged; you write
only the part that's specific to your IdP.

The worked example is an IdP called Acme. Its tokens put tenant membership in
group paths such as `/tenants/acme-sales/designers`. The `oidc` provider's claim
mapping can read a group claim, but it can't split a path into a tenant and a
role, so Acme needs a few lines of code.

## Prerequisites

You need the following:

- A working setup with the built-in `oidc` provider. Follow
  [Configure an OpenID Connect identity provider](./configure-an-oidc-identity-provider.md)
  first; your provider reuses all of those `M8FLOW_OIDC_*` variables.
- A checkout of m8flow with the backend's Python environment installed (see
  [Develop and test](./develop-and-test.md)).
- Python 3.12 or later, as the backend requires.

## Decide whether you need code

Write a provider only when configuration can't describe your IdP. The
`oidc` provider already handles these cases with environment variables:

- Endpoints, signing keys, and client authentication read from the IdP's
  discovery document.
- Roles, groups, and a tenant taken from any claim, including nested and
  namespaced claims, with an IdP-to-m8flow role map.
- Opaque access tokens checked by introspection.
- Several issuers, including a platform-admin issuer.

Write a provider when your IdP needs any of the following:

- Claims that must be parsed or combined, such as a tenant and a role packed
  into one string.
- Memberships looked up from an IdP API at sign-in.
- A different way to switch tenants than the `m8flow_selected_tenant` cookie.

For admin features (managing users, tenants, and groups at the IdP) or a
fully custom provider, see [Write an auth provider](../auth-provider/writing-a-provider.md).

## Create the provider package

Your provider lives in its own package, so you can version and deploy it
without changing m8flow. m8flow finds it through the `m8flow.auth_providers`
Python entry point.

To create the package, follow these steps:

1. Create this layout:

   ```text
   acme-m8flow/
     pyproject.toml
     acme_m8flow/
       __init__.py
       provider.py
     tests/
       test_acme_provider.py
   ```

2. In `pyproject.toml`, register a factory under the `m8flow.auth_providers`
   entry point:

   ```toml
   [project]
   name = "acme-m8flow"
   version = "0.1.0"
   requires-python = ">=3.12"

   [project.entry-points."m8flow.auth_providers"]
   acme = "acme_m8flow.provider:build"

   [build-system]
   requires = ["setuptools>=61"]
   build-backend = "setuptools.build_meta"
   ```

   The entry point name (`acme`) is the value you give `M8FLOW_AUTH_PROVIDER`.
   A plug-in can't replace a built-in name (`keycloak` or `oidc`).

3. In `acme_m8flow/provider.py`, subclass `OidcProvider` and override
   `map_claims`:

   ```python
   """Acme's m8flow auth provider: the built-in OIDC provider, plus Acme's
   ``/tenants/<tenant>/<group>`` group paths."""
   from __future__ import annotations

   from dataclasses import replace
   from typing import Any

   from m8flow_backend.integrations.auth.base.models import Membership, TenantRef, VerifiedClaims
   from m8flow_backend.integrations.auth.base.roles import SUPER_ADMIN_ROLE
   from m8flow_backend.integrations.auth.oidc.provider import OidcProvider
   from m8flow_backend.integrations.auth.oidc.settings import OidcSettings
   from m8flow_backend.integrations.auth.settings import AuthSettings

   # Acme group names -> m8flow tenant roles.
   ROLE_BY_GROUP = {
       "admins": "tenant-admin",
       "designers": "editor",
       "approvers": "reviewer",
       "staff": "submitter",
   }


   class AcmeProvider(OidcProvider):
       def map_claims(self, payload: dict[str, Any]) -> VerifiedClaims:
           claims = super().map_claims(payload)
           roles_by_tenant: dict[str, list[str]] = {}
           for path in payload.get("groups") or []:
               parts = str(path).strip("/").split("/")
               if len(parts) == 3 and parts[0] == "tenants" and parts[2] in ROLE_BY_GROUP:
                   roles_by_tenant.setdefault(parts[1], []).append(ROLE_BY_GROUP[parts[2]])
           memberships = [
               Membership(tenant_ref=TenantRef(id=tenant, alias=tenant), roles=roles, roles_complete=True)
               for tenant, roles in sorted(roles_by_tenant.items())
           ]
           platform_roles = [role for role in claims.roles if role == SUPER_ADMIN_ROLE]
           return replace(
               claims,
               roles=platform_roles + [role for m in memberships for role in m.roles],
               memberships=memberships,
               active_tenant_ref=memberships[0].tenant_ref if len(memberships) == 1 else None,
               memberships_complete=True,
           )


   def build(settings: AuthSettings) -> AcmeProvider:
       return AcmeProvider(OidcSettings.from_env(settings.raw))
   ```

The code does the following:

- `super().map_claims(payload)` keeps everything the `oidc` provider already
  maps: subject, issuer, username, email, and the issuer's trust domain.
- Each `/tenants/<tenant>/<group>` path becomes a membership in `<tenant>` with
  the m8flow role from `ROLE_BY_GROUP`. Role names must be m8flow's tenant roles:
  `tenant-admin`, `editor`, `integrator`, `reviewer`, `submitter`, or `viewer`.
- `roles_complete=True` and `memberships_complete=True` tell m8flow that the
  token is the full source of memberships, so it never looks them up elsewhere.
- `super-admin` is kept only if the base mapping produced it. m8flow drops it
  anyway unless the token comes from a platform issuer.
- `build` reads the same `M8FLOW_OIDC_*` variables as the `oidc` provider.

Keep `map_claims` free of network calls: m8flow calls it on every request.

## Test the provider

m8flow ships the same conformance suite its own providers pass, and a fake
OIDC issuer that serves discovery, signing keys, and token endpoints in
process. Run both against your provider before you deploy it.

To test the provider, follow these steps:

1. Add `tests/test_acme_provider.py`:

   ```python
   import time

   import pytest
   from cryptography.hazmat.primitives.asymmetric import rsa

   from acme_m8flow.provider import build
   from m8flow_backend.integrations.auth.base.models import IssuerRef
   from m8flow_backend.integrations.auth.settings import AuthSettings
   from m8flow_backend.integrations.auth.testing.conformance import ALL_CAPABILITIES, AuthProviderConformance
   from m8flow_backend.integrations.auth.testing.fake_oidc_issuer import FakeOidcIssuer

   ISSUER = "https://login.acme.example/"
   ENV = {
       "M8FLOW_OIDC_ISSUER": ISSUER,
       "M8FLOW_OIDC_CLIENT_ID": "m8flow-client",
       "M8FLOW_OIDC_CLIENT_SECRET": "m8flow-secret",
       "M8FLOW_OIDC_AUDIENCES": "https://api.m8flow.example",
   }


   class TestAcmeConformance(AuthProviderConformance):
       declined_capabilities = frozenset(ALL_CAPABILITIES)

       @pytest.fixture(autouse=True)
       def _idp(self, monkeypatch):
           self.fake = FakeOidcIssuer(ISSUER, shape="okta")
           monkeypatch.setattr("requests.get", self.fake.get)
           monkeypatch.setattr("requests.post", self.fake.post)
           self.provider = build(AuthSettings(provider="acme", raw=ENV))

       def build_provider(self):
           return self.provider

       def issuer(self):
           return IssuerRef(value="default")

       def issue_authorization_code(self, *, username):
           return self.fake.issue_code(username)

       def tampered_access_token(self, *, username):
           other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
           claims = {"iss": ISSUER, "sub": "x", "aud": self.fake.audience, "exp": int(time.time()) + 60}
           return self.fake.sign(claims, key=other_key)

       def expired_access_token(self, *, username):
           return self.fake.access_token(username, exp=int(time.time()) - 600)

       def wrong_issuer_access_token(self, *, username):
           return self.fake.access_token(username, iss="https://evil.example/")

       def access_token_with_multiple_memberships(self, *, username, tenant_refs):
           return self.fake.access_token(username, groups=[f"/tenants/{ref.alias}/staff" for ref in tenant_refs])


   def test_group_paths_become_tenant_roles(monkeypatch):
       fake = FakeOidcIssuer(ISSUER, shape="okta")
       monkeypatch.setattr("requests.get", fake.get)
       provider = build(AuthSettings(provider="acme", raw=ENV))

       token = fake.access_token("ana", groups=["/tenants/acme-sales/designers", "/tenants/acme-sales/approvers"])
       claims = provider.verify_token(token)

       assert claims.active_tenant_ref.alias == "acme-sales"
       assert claims.memberships[0].roles == ["editor", "reviewer"]
   ```

   `declined_capabilities` lists every admin capability, because the `oidc`
   provider has no admin API.

2. From `m8flow-backend`, install your package into the backend's environment:

   ```bash
   uv pip install --python .venv/bin/python -e <path-to>/acme-m8flow
   ```

   Replace `<path-to>` with the directory that holds your `acme-m8flow`
   package. `uv sync` removes packages that aren't in m8flow's lock file, so
   run the install again after each `uv sync`.

3. From `m8flow-backend`, run your package's tests:

   ```bash
   M8FLOW_BACKEND_ENV=unit_testing .venv/bin/python -m pytest -q \
       <path-to>/acme-m8flow/tests
   ```

The tests pass, and the suite skips five clauses. Three cover switching
tenants by re-issuing tokens, which the cookie-only `oidc` provider doesn't do.
The other two test optional hooks this example doesn't implement.

## Select your provider

To switch m8flow to your provider, follow these steps:

1. Install your package into the Python environment that runs the backend. For
   a container deployment, build a backend image that also installs your
   package.
2. Set `M8FLOW_AUTH_PROVIDER` to your entry point name, next to the
   `M8FLOW_OIDC_*` variables from the `oidc` setup:

   ```bash
   M8FLOW_AUTH_PROVIDER=acme
   M8FLOW_OIDC_ISSUER=https://login.acme.example/
   M8FLOW_OIDC_CLIENT_ID=<client-id>
   M8FLOW_OIDC_CLIENT_SECRET=<client-secret>
   M8FLOW_OIDC_AUDIENCES=<api-audience>
   ```

   Replace the following:

   - `<client-id>` and `<client-secret>`: the m8flow client registered at your IdP.
   - `<api-audience>`: the `aud` value of the access tokens your IdP issues for
     m8flow.

3. Restart the backend, the Celery worker, and Celery beat.

If m8flow can't find the name, it fails at startup with
`Unknown auth provider 'acme'` and lists the providers it found. Check that the
package is installed in the backend's environment and that the entry point
group is spelled `m8flow.auth_providers`.

## Check a sign-in

To check the provider with a real user, follow these steps:

1. Sign in to the designer as a user in one of your tenants.
2. Open `<backend-url>/v1.0/m8flow/session` in the same browser, where
   `<backend-url>` is the backend's address, for example
   `http://localhost:6840`.

The response shows the user and the tenant your provider mapped. It is similar
to the following, shortened to the fields this check needs:

```json
{
  "username": "ana",
  "trust_domain": "shared",
  "is_platform_session": false,
  "switch_mode": "cookie_only",
  "token_active_tenant": {"id": "acme-sales", "alias": "acme-sales", "name": null}
}
```

If `token_active_tenant` is `null`, the user's groups produced no membership:
compare their group paths with `ROLE_BY_GROUP`.

## Related pages

- [Configure an OpenID Connect identity provider](./configure-an-oidc-identity-provider.md)
- [Write an auth provider](../auth-provider/writing-a-provider.md)
- [How the auth provider works](../auth-provider/how-it-works.md)
- [JWT token shape](../auth-provider/jwt-token-shape.md)
- [About multi-tenancy and access control](../explanation/multi-tenancy-and-access.md)
