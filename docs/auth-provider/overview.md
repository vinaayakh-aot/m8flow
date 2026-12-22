# Auth provider overview

The auth provider is the one seam between m8flow and your identity provider
(IdP). m8flow never authenticates users itself: it hands sign-in to an OpenID
Connect (OIDC) IdP, and the provider translates that IdP's tokens and APIs into
neutral types the rest of the backend understands. To support a new IdP, you
configure or write a provider; you never change host code.

This page covers what the provider exposes, what your IdP must offer, and the
four ways to connect your own IdP, each with an example. Each section links to
the page with the full detail.

Paths on this page are relative to `m8flow-backend/src/m8flow_backend/`.

## The seam at a glance

A provider answers a small set of questions about your IdP, and m8flow does the
rest:

| The host asks | The provider answers with | Example method |
|---|---|---|
| Where does a user sign in and out? | URLs and token grants | `build_login_url`, `exchange_code`, `refresh`, `build_logout_url` |
| Who is this token for? | A `VerifiedClaims` object | `verify_token` |
| Which tenants and roles does this user have? | A list of `Membership` objects | `list_memberships` |
| How does your IdP behave? | Facts, such as the trust domain and switch mode | `trust_domain`, `switch_mode` |
| What can m8flow manage at your IdP? | Optional admin objects | `directory_admin`, `provisioning` |

The provider never decides the active tenant, sets cookies, writes the
database, or checks permissions. The host and `AuthService` do that, the same
way for every IdP.

The auth code has three layers, and each calls only the layer beneath it:

- **The host** owns cookies, the database, row-level security, and HTTP
  responses. It calls `get_auth_provider()` and `AuthService`, and never
  imports a vendor package.
- **`AuthService`** (`integrations/auth/core/service.py`) owns every multi-step
  flow, such as login finalization, tenant switching, and logout cleanup. It is
  written once against the provider interface.
- **The provider** knows one IdP: its URLs, its token shape, and its admin API.

m8flow ships three providers. You pick one with `M8FLOW_AUTH_PROVIDER`:

| Name | Use it for |
|---|---|
| `keycloak` (default) | Keycloak with Organizations as tenants. The Docker setup configures it for you. |
| `oidc` | Any standard OIDC server (Okta, Microsoft Entra ID, and others), configured by environment variables only. |
| `auth0` | Auth0 with Organizations as tenants, including the designer's tenant administration pages. |

For the request lifecycle, login, and tenant switching in detail, see
[How the auth provider works](./how-it-works.md).

## What the auth provider exposes

The provider exposes a Python contract to the backend, and the backend exposes
a fixed set of HTTP endpoints to the browser. Your provider implements the
first; the second stays the same whichever provider is active.

### The provider contract

`AuthProvider` (`integrations/auth/base/provider.py`) is an abstract class. A
provider that leaves a required method out fails when it is constructed, not
on first use.

The real methods take keyword-only arguments and carry full docstrings. The
following outline, which isn't runnable code, condenses the whole contract
into one view:

```python
class AuthProvider(ABC):
    # --- Required: session ----------------------------------------------
    def build_login_url(self, *, redirect_uri, state, issuer, nonce=None,
                        prompt=None, code_challenge=None) -> str: ...
    def exchange_code(self, *, code, redirect_uri, issuer, code_verifier=None,
                      nonce=None, callback_issuer=None) -> TokenSet: ...
    def refresh(self, *, refresh_token, issuer) -> TokenSet: ...
    def build_logout_url(self, *, issuer, redirect_uri=None,
                         id_token_hint=None) -> str: ...

    # --- Required: verification -----------------------------------------
    def verify_token(self, token) -> VerifiedClaims: ...

    # --- Required: directory reads (may return [] without a directory) --
    def get_user(self, *, username, issuer) -> User: ...
    def search_users(self, *, query, issuer, limit=50, offset=0) -> list[User]: ...
    def list_memberships(self, *, username) -> list[Membership]: ...

    # --- Required: self-description -------------------------------------
    def default_issuer(self) -> IssuerRef: ...
    def default_tenant_ref(self) -> TenantRef: ...
    def authorization_endpoint_url(self, issuer) -> str: ...
    def default_issuer_claim(self) -> str: ...

    # --- Optional facts, with safe defaults ------------------------------
    switch_mode: SwitchMode                      # default REMINT
    def trust_domain(self, claims) -> TrustDomain: ...
    def platform_issuer(self) -> IssuerRef | None: ...
    def known_issuers(self) -> tuple[IssuerRef, ...]: ...
    login_hardening: bool                        # PKCE, nonce, ID-token checks

    # --- Optional, per switch mode --------------------------------------
    def set_active_tenant(self, *, username, tenant_id) -> None: ...   # REMINT
    def clear_active_tenant(self, *, username) -> None: ...            # REMINT
    def build_tenant_login_url(self, *, redirect_uri, state, issuer,
                               tenant_ref, nonce=None,
                               code_challenge=None) -> str: ...        # REAUTHORIZE

    # --- Optional admin capabilities -------------------------------------
    directory_admin: SupportsDirectoryAdmin      # users, tenants, groups, roles
    provisioning: SupportsProvisioning           # create tenant realms
```

The required methods fall into four groups:

| Group | Methods | Purpose |
|---|---|---|
| Session | `build_login_url`, `exchange_code`, `refresh`, `build_logout_url` | Browser sign-in, token grants, and sign-out. Each takes an `IssuerRef`, an opaque value only the provider reads (Keycloak: a realm name). |
| Verification | `verify_token` | Check the signature, issuer, audience, and expiry, then return `VerifiedClaims`. |
| Directory reads | `get_user`, `search_users`, `list_memberships` | Look up users and the full list of a user's tenants and roles. A provider without a directory returns `[]`. |
| Self-description | `default_issuer`, `default_tenant_ref`, `authorization_endpoint_url`, `default_issuer_claim` | The sign-in entry point and the default tenant. |

The following members are optional and have safe defaults:

| Member | Default | Purpose |
|---|---|---|
| `switch_mode` | `REMINT` | How a token comes to carry a different tenant. See [Switch modes](#switch-modes). |
| `trust_domain(claims)` | The value set at verification, otherwise `SHARED` | Whether the issuer serves platform admins, many tenants, or one tenant. The one trust fact a provider declares. |
| `is_master_issuer(claims)` | Derived from `trust_domain` | Whether a token came from the platform-admin issuer. Override `trust_domain` instead. |
| `platform_issuer()` | `None` | The issuer the designer offers for platform-admin sign-in. |
| `known_issuers()` | `default_issuer()` only | Issuers a client-supplied identifier may name. |
| `login_hardening` | `False` | Sign in with PKCE, a nonce, ID-token validation, and the RFC 9207 `iss` check. |
| `revoke_refresh_token(...)` | Unsupported | Revoke the refresh token at logout (RFC 7009). |
| `may_provision_tenant(...)` | `False` | Whether m8flow may create a local tenant row the first time a token names it. |
| `set_active_tenant`, `clear_active_tenant` | Not supported | Store the active tenant at the IdP. Required for `REMINT` providers, which switch tenant by re-issuing the token. |
| `build_tenant_login_url(...)` | Not supported | An authorize URL scoped to one tenant. Required for `REAUTHORIZE` providers. |
| `membership_cache_scope(issuer)` | The issuer | Keeps the optional membership cache separate for each directory. |
| `directory_admin`, `provisioning` | Raise `CapabilityNotSupported` | Admin features at the IdP. The tenant administration pages use them. |
| `user_admin`, `tenant_admin`, `group_admin`, `role_admin` | `directory_admin` | Narrow admin features. A provider with a full directory overrides only `directory_admin`. |

You rarely start from `AuthProvider`. Two base classes already implement most
of it:

- `OidcAuthProvider` (`integrations/auth/base/oidc.py`) implements the session
  and verification methods, and `authorization_endpoint_url`, for any
  spec-compliant IdP: discovery, signing key caching, signature checks, and
  the authorization-code and refresh grants. A subclass supplies an
  `OidcClient` and implements `map_claims(payload)`.
- `OidcProvider` (`integrations/auth/oidc/provider.py`), the built-in `oidc`
  provider, adds environment-variable settings, a declarative claim mapping,
  multiple issuers, and opaque-token introspection. A subclass overrides only
  `extend_claims` to add what the claim mapping can't express. The `auth0`
  provider is built this way.

### Switch modes

`switch_mode` tells `AuthService` how a token comes to carry a different tenant
when the user switches:

| Mode | What happens | Used by |
|---|---|---|
| `REMINT` | `set_active_tenant` stores the tenant at the IdP, then `refresh` issues a token for it. | `keycloak` |
| `REAUTHORIZE` | The browser starts a new authorize request scoped to the tenant (`build_tenant_login_url`), silent while the IdP session is alive. | `auth0` |
| `REAUTHENTICATE` | The user signs in at the tenant's own issuer. Declared, but the host treats it as `COOKIE_ONLY` for now. | Realm per tenant |
| `COOKIE_ONLY` | Tokens aren't tied to a tenant, so only the `m8flow_selected_tenant` cookie changes. | `oidc` |

### Neutral types

A provider accepts and returns only the types in
`integrations/auth/base/models.py`. The most important ones are the following:

- `VerifiedClaims`: the user's subject, issuer, username, email, top-level
  roles, tenant memberships, the tenant the token was issued for, and the trust
  domain.
- `Membership`: one tenant, the user's neutral roles there, and their directory
  groups, which m8flow uses as Business Process Model and Notation (BPMN)
  lanes. `roles_complete=True` says the token lists every role for that
  tenant, so the host skips the directory lookup.
- `TenantRef`: a tenant's id, alias, and display name, as the IdP names it.
  The host maps it to the local tenant row.
- `TrustDomain`: `PLATFORM` (platform administrators), `SHARED` (one issuer
  for many tenants), or `TENANT` (one issuer per tenant).

Neutral tenant roles are `tenant-admin`, `editor`, `integrator`, `reviewer`,
`submitter`, and `viewer`. The platform role is `super-admin`. A provider maps
its IdP's role and group names to these before returning.

A provider raises only the errors in `integrations/auth/base/errors.py`:
`TokenInvalid`, `UserNotFound`, `TenantNotFound`, `ProviderUnavailable`, and
`CapabilityNotSupported`.

### Example: what a token becomes

With the `oidc` provider configured with `M8FLOW_OIDC_TENANT_CLAIM=tenant` and
`M8FLOW_OIDC_ROLE_MAP=workflow-author=editor`, a verified access token with
this payload:

```json
{
  "iss": "https://sso.example.com/realms/apps",
  "sub": "u-42",
  "preferred_username": "maria",
  "email": "maria@example.com",
  "tenant": "acme",
  "roles": ["workflow-author"]
}
```

becomes this `VerifiedClaims` object:

```python
VerifiedClaims(
    subject="u-42",
    issuer="https://sso.example.com/realms/apps",
    username="maria",
    email="maria@example.com",
    roles=["editor"],
    memberships=[
        Membership(
            tenant_ref=TenantRef(id="acme", alias="acme"),
            roles=["editor"],
            roles_complete=True,
        )
    ],
    active_tenant_ref=TenantRef(id="acme", alias="acme"),
    issuer_key="default",
    trust_domain=TrustDomain.SHARED,
    memberships_complete=True,
)
```

From here on, nothing in m8flow reads the vendor claims. The host syncs
`maria` into the `editor` group of tenant `acme` and applies RBAC. For every
claim the built-in providers read, see [JWT token shape](./jwt-token-shape.md).

### HTTP endpoints

The backend serves the following endpoints on top of the provider. Their paths
and responses don't depend on which provider is active:

| Endpoint | What it does |
|---|---|
| `GET /v1.0/login` | Redirects to the IdP's sign-in page. With `tenant_finalization=1`, finalizes or switches the active tenant. |
| `GET /v1.0/login_return` | Receives the authorization code, exchanges it, and sets the session cookies. |
| `POST /v1.0/refresh` | Refreshes the session from the `refresh_token` cookie. |
| `GET /v1.0/logout` | Clears the session cookies and redirects to the IdP's sign-out. |
| `GET /v1.0/m8flow/session` | Returns the session in neutral terms: user, trust domain, selected tenant, switch mode, and the provider's capabilities. |
| `GET /v1.0/m8flow/organization-memberships` | Lists the tenants the user can switch to. |

## Prerequisites

Your IdP must offer the following:

- OpenID Connect with a discovery document and a `jwks_uri`.
- The authorization-code flow with a confidential client.
- Refresh tokens.
- Signed JSON Web Token (JWT) access tokens, or an RFC 7662 introspection
  endpoint for opaque tokens. Encrypted access tokens are rejected.
- The `sub`, `iss`, and `exp` claims, and an `aud` or `azp` claim that names
  the m8flow client.
- Relying-party-initiated logout (an `end_session_endpoint`).
- A username claim, such as `preferred_username`.
- A way to express tenants, either in the token or through a directory API that
  lists a user's tenants.

A directory or admin API is optional. You need one only for the tenant
administration features: inviting users, assigning roles, and creating tenants.

To write your own provider, you also need the following:

- A checkout of m8flow with the backend's Python environment installed. See
  [Develop and test](../how-to/develop-and-test.md).
- Python 3.12 or later.

For the exact Keycloak setup and every related environment variable, see
[Identity provider prerequisites](./prerequisites.md).

## Connect your own identity provider

There are four ways to connect an IdP, from no code to a full provider. Pick
the first one that fits:

| Option | Code | Choose it when | You get |
|---|---|---|---|
| [1. Configure the `oidc` provider](#option-1-configure-the-oidc-provider) | None | Roles, groups, and tenants sit in claims that a claim path can reach. | Sign-in, sign-out, tenants and roles from the token, a cookie-only tenant switch. |
| [2. Emit the contract claim](#option-2-emit-the-contract-claim) | A token hook at your IdP | Your IdP can run code when it issues a token. | Option 1, plus several tenants with their roles and lane groups in one claim. |
| [3. Extend the `oidc` provider](#option-3-extend-the-oidc-provider) | About 40 lines of Python | Claims need parsing or combining, such as a tenant and a role packed into one group path. | Option 1, with your own claim parsing. |
| [4. Write a full provider](#option-4-write-a-full-provider) | A Python package | You need the tenant administration pages, a tenant switch that re-issues tokens, or a directory lookup. | Everything the seam offers. |

### Option 1: configure the `oidc` provider

Set environment variables on the backend, the Celery worker, and Celery beat.
For a generic OIDC server:

```bash
M8FLOW_AUTH_PROVIDER=oidc
M8FLOW_OIDC_ISSUER=https://sso.example.com/realms/apps
M8FLOW_OIDC_CLIENT_ID=m8flow
M8FLOW_OIDC_CLIENT_SECRET=<client-secret>
M8FLOW_OIDC_AUDIENCES=m8flow-api
M8FLOW_OIDC_CLAIM_PRESET=generic
M8FLOW_OIDC_TENANT_CLAIM=tenant
M8FLOW_OIDC_ROLE_MAP=workflow-admin=tenant-admin,workflow-author=editor
```

Replace `<client-secret>` with the client secret your IdP issued for the m8flow
client.

The variables do the following:

- `M8FLOW_OIDC_CLAIM_PRESET` sets where the username, roles, and groups are
  read from. Presets exist for `generic`, `keycloak`, `auth0`, `entra`, `okta`,
  and `google`.
- `M8FLOW_OIDC_TENANT_CLAIM` names the claim that holds the user's tenant.
  Without it, every user works in the default tenant.
- `M8FLOW_OIDC_ROLE_MAP` translates your IdP's role names into m8flow's
  neutral role names.

[Example: what a token becomes](#example-what-a-token-becomes) shows the result
for one token. For Okta, Microsoft Entra ID, Auth0, a platform-admin issuer,
several issuers, and opaque tokens, see
[Configure an OpenID Connect identity provider](../how-to/configure-an-oidc-identity-provider.md).

### Option 2: emit the contract claim

If your IdP can run code when it issues a token (a Keycloak protocol mapper, an
Auth0 post-login Action, an Okta inline hook), have it add one claim in
m8flow's own versioned shape. m8flow then needs no IdP-specific parsing. Turn
it on next to the option 1 variables:

```bash
M8FLOW_AUTH_CONTRACT_CLAIMS=true
```

For example, an Auth0 post-login Action that grants the user the `editor` role
in the organization they signed in through:

```javascript
exports.onExecutePostLogin = async (event, api) => {
  const org = event.organization;
  if (!org) return;
  const tenant = { id: org.id, alias: org.name, name: org.display_name };
  api.accessToken.setCustomClaim('https://m8flow.io/claims', {
    v: 1,
    active_tenant: tenant,
    tenants: [{ tenant, roles: ['editor'], groups: ['Designers'], roles_complete: true }],
    tenants_complete: false,
  });
};
```

The claim says the following:

- `active_tenant` is the tenant this token was issued for.
- Each `tenants[]` entry lists one tenant, the user's neutral roles there, and
  their lane groups. `roles_complete: true` lets m8flow skip the directory
  lookup for that tenant.
- `tenants_complete: false` says the user may belong to other tenants too.

m8flow validates the claim against a JSON schema and fails closed: a malformed
claim, an unknown version, or a trust domain that disagrees with the issuer's
configuration rejects the token. `super-admin` in `platform_roles` counts only
from a platform issuer. For every field and rule, see
[The m8flow claim contract v1](./jwt-token-shape.md#the-m8flow-claim-contract-v1).
The built-in `auth0` provider ships a complete Action in
`integrations/auth/auth0/action/post-login.js`.

### Option 3: extend the `oidc` provider

Subclass `OidcProvider` and override `extend_claims`. It runs after the claim
mapping, so `claims` already holds the subject, issuer, username, email, and
trust domain. You add tenants and roles.

For example, an IdP that puts tenant and role together in group paths such as
`/tenants/acme/designers`:

```python
from dataclasses import replace

from m8flow_backend.integrations.auth.base.models import Membership, TenantRef
from m8flow_backend.integrations.auth.oidc.provider import OidcProvider
from m8flow_backend.integrations.auth.oidc.settings import OidcSettings

ROLE_BY_GROUP = {"admins": "tenant-admin", "designers": "editor", "approvers": "reviewer"}


class AcmeProvider(OidcProvider):
    def extend_claims(self, claims, payload, config):
        roles_by_tenant: dict[str, list[str]] = {}
        for path in payload.get("groups") or []:
            parts = str(path).strip("/").split("/")
            if len(parts) == 3 and parts[0] == "tenants" and parts[2] in ROLE_BY_GROUP:
                roles_by_tenant.setdefault(parts[1], []).append(ROLE_BY_GROUP[parts[2]])
        memberships = [
            Membership(tenant_ref=TenantRef(id=t, alias=t), roles=r, roles_complete=True)
            for t, r in sorted(roles_by_tenant.items())
        ]
        platform_roles = [role for role in claims.roles if role == "super-admin"]
        return replace(
            claims,
            roles=platform_roles + [role for m in memberships for role in m.roles],
            memberships=memberships,
            active_tenant_ref=memberships[0].tenant_ref if len(memberships) == 1 else None,
            memberships_complete=True,
        )


def build(settings):
    return AcmeProvider(OidcSettings.from_env(settings.raw))
```

Each `/tenants/<tenant>/<group>` path becomes a membership with the m8flow role
from `ROLE_BY_GROUP`. Only `super-admin` survives from the mapped top-level
roles, and m8flow drops even that unless the token comes from a platform
issuer.

Keep `extend_claims` free of network calls, because m8flow calls it on every
request. The provider reads the same `M8FLOW_OIDC_*` variables as option 1.
Register `build` as described in [Register, test, and check a provider](#register-test-and-check-a-provider).
[Integrate your own identity provider](../how-to/integrate-your-own-identity-provider.md)
walks through this example end to end, with tests.

### Option 4: write a full provider

A full provider adds what a token can't carry: a directory lookup, a tenant
switch that re-issues tokens, and admin capabilities. The quickest route is
still to extend `OidcProvider` and override only what your IdP adds. The
`auth0` provider follows this outline:

```python
from m8flow_backend.integrations.auth.base.models import SwitchMode
from m8flow_backend.integrations.auth.oidc.provider import OidcProvider


class AcmeProvider(OidcProvider):
    def __init__(self, settings, directory):
        super().__init__(settings)
        self._directory = directory  # your client for the IdP's admin API

    # Tenant switch: ask the IdP for a token bound to the target tenant.
    @property
    def switch_mode(self):
        return SwitchMode.REAUTHORIZE

    def tenant_authorize_params(self, tenant_ref):
        return None if tenant_ref is None else {"organization": tenant_ref.id}

    # Directory reads: the full list of a user's tenants and roles.
    def get_user(self, *, username, issuer):
        return self._directory.get_user(username=username)

    def search_users(self, *, query, issuer, limit=50, offset=0):
        return self._directory.search_users(query=query, limit=limit, offset=offset)

    def list_memberships(self, *, username):
        return self._directory.list_memberships(username=username)

    # Admin capabilities: turns on the tenant administration pages.
    @property
    def directory_admin(self):
        return self._directory  # implements SupportsDirectoryAdmin
```

The outline does the following:

- With `REAUTHORIZE`, `OidcAuthProvider.build_tenant_login_url` adds the
  parameters from `tenant_authorize_params` to a new authorize request when
  the user switches tenant.
- `list_memberships` is the source of truth whenever a token's memberships are
  incomplete. It returns `[]` for an unknown user and raises
  `ProviderUnavailable` when the IdP can't be reached.
- `directory_admin` returns an object that implements
  `SupportsDirectoryAdmin` from `integrations/auth/base/capabilities.py`.
  Leave out what your IdP can't do: each capability you skip reports `false`
  in `GET /v1.0/m8flow/session`, and the designer withdraws the matching
  tenant and group administration actions.

For an IdP that doesn't fit `OidcProvider`, subclass `OidcAuthProvider` and
implement `map_claims` and the remaining required methods yourself.
[Write an auth provider](./writing-a-provider.md) builds such a provider step
by step, using multi-tenant Keycloak as the example.

### Register, test, and check a provider

Options 3 and 4 need your provider registered with m8flow. To register, test,
and check it, follow these steps:

1. Put the provider in its own Python package, outside the m8flow repository.
2. In the package's `pyproject.toml`, register the factory under the
   `m8flow.auth_providers` entry point:

   ```toml
   [project.entry-points."m8flow.auth_providers"]
   <provider-name> = "<package>.provider:build"
   ```

   Replace the following:

   - `<provider-name>`: the value you give `M8FLOW_AUTH_PROVIDER`. It can't be
     a built-in name (`keycloak`, `oidc`, or `auth0`).
   - `<package>`: your provider package's import name.

   The factory takes an `AuthSettings` object and returns your provider. Read
   configuration once, into a settings object on the instance.

3. In your tests, subclass `OidcIssuerConformance`
   (`integrations/auth/testing/conformance.py`). It runs the conformance suite
   against `FakeOidcIssuer` (`integrations/auth/testing/fake_oidc_issuer.py`)
   in place of a real IdP, so you supply only your provider and where its
   tokens put tenants.
4. Install the package into the backend's Python environment.
5. Set `M8FLOW_AUTH_PROVIDER=<provider-name>`.
6. Restart the backend, the Celery worker, and Celery beat.
7. Sign in to the designer as a non-admin user, such as `editor`.
8. Check that `GET /v1.0/m8flow/session` shows the expected tenant, and that
   `GET /v1.0/onboarding` and `GET /v1.0/tasks` succeed.
9. Add the user to a second tenant, switch to it, and repeat step 8.

If m8flow can't find the provider name, the backend fails at startup with
`Unknown auth provider '<provider-name>'` and lists the providers it found.

## Rules every provider follows

Every provider, built-in or your own, follows these rules:

- Trust an explicit list of issuers, and check the issuer before fetching any
  signing key.
- Return only neutral role names from `map_claims` and `extend_claims`.
- Set `roles_complete` and `memberships_complete` to `True` only when the token
  really lists every role and tenant. Otherwise the host looks the user up
  through `list_memberships`.
- Make `list_memberships` return `[]` for an unknown user, and raise when the
  IdP is unavailable, never return an empty list.
- Treat capabilities as what the IdP can do, never as what a user may do.
  Backend route authorization stays the final check.
- Don't import another provider's package. Only code inside
  `integrations/auth/` may import a provider.

## Related pages

- [Auth provider](./README.md)
- [How the auth provider works](./how-it-works.md)
- [Identity provider prerequisites](./prerequisites.md)
- [JWT token shape](./jwt-token-shape.md)
- [Write an auth provider](./writing-a-provider.md)
- [About multi-tenancy and access control](../explanation/multi-tenancy-and-access.md)
