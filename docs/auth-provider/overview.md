# Auth provider overview

The auth provider is the one seam between m8flow and your identity provider
(IdP). m8flow never authenticates users itself: it hands sign-in to an OpenID
Connect (OIDC) IdP, and the provider translates that IdP's tokens and APIs into
neutral types the rest of the backend understands. To support a new IdP, you
configure or write a provider; you never change host code.

This page covers what the provider is, what it exposes, what your IdP must
offer, and how to connect your own IdP. Each section links to the page with the
full detail.

## What the auth provider is

The auth code has three layers, and each calls only the layer beneath it:

- **The host** owns cookies, the database, row-level security, and HTTP
  responses. It calls `get_auth_provider()` and `AuthService`, and never
  imports a vendor package.
- **`AuthService`** (`integrations/auth/core/service.py`) owns every multi-step
  flow, such as login finalization, tenant switching, and logout cleanup. It is
  written once against the provider interface.
- **The provider** knows one IdP: its URLs, its token shape, and its admin API.
  It states facts about the IdP and never decides the active tenant, sets
  cookies, or writes the database.

Paths on this page are relative to `m8flow-backend/src/m8flow_backend/`.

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
on first use. The required methods are the following:

| Group | Methods | Purpose |
|---|---|---|
| Session | `build_login_url`, `exchange_code`, `refresh`, `build_logout_url` | Browser sign-in, token grants, and sign-out. |
| Verification | `verify_token` | Check the signature, issuer, audience, and expiry, then return `VerifiedClaims`. |
| Directory reads | `get_user`, `search_users`, `list_memberships` | Look up users and the full list of a user's tenants and roles. |
| Self-description | `default_issuer`, `default_tenant_ref`, `authorization_endpoint_url`, `default_issuer_claim` | The sign-in entry point and the default tenant. |

The following members are optional and have safe defaults:

| Member | Default | Purpose |
|---|---|---|
| `switch_mode` | `REMINT` | How a token comes to carry a different tenant: `REMINT`, `COOKIE_ONLY`, `REAUTHORIZE`, or `REAUTHENTICATE`. |
| `trust_domain(claims)` | The value set at verification, otherwise `SHARED` | Whether the issuer serves platform admins, many tenants, or one tenant. The one trust fact a provider declares. |
| `is_master_issuer(claims)` | Derived from `trust_domain` | Whether a token came from the platform-admin issuer. Override `trust_domain` instead. |
| `platform_issuer()` | `None` | The issuer the designer offers for platform-admin sign-in. |
| `known_issuers()` | `default_issuer()` only | Issuers a client-supplied identifier may name. |
| `set_active_tenant`, `clear_active_tenant` | Not supported | Store the active tenant at the IdP. Required for `REMINT` providers, which switch tenant by re-issuing the token. |
| `build_tenant_login_url(...)` | Not supported | An authorize URL scoped to one tenant. Required for `REAUTHORIZE` providers. |
| `membership_cache_scope(issuer)` | The issuer | Keeps the optional membership cache separate for each directory. |
| `directory_admin`, `provisioning` | Raise `CapabilityNotSupported` | Admin features at the IdP. The tenant administration pages use them. |
| `user_admin`, `tenant_admin`, `group_admin`, `role_admin` | `directory_admin` | Narrow admin features. A provider with a full directory overrides only `directory_admin`. |

`OidcAuthProvider` (`integrations/auth/base/oidc.py`) already implements the
session and verification methods, and `authorization_endpoint_url`, for any
spec-compliant IdP: discovery, signing key caching, signature checks, and the
authorization-code and refresh grants.
Most providers extend it, or extend the built-in `oidc` provider, instead of
starting from `AuthProvider`.

### Neutral types

A provider accepts and returns only the types in
`integrations/auth/base/models.py`. The most important ones are the following:

- `VerifiedClaims`: the user's subject, issuer, username, email, top-level
  roles, tenant memberships, the tenant the token was issued for, and the trust
  domain.
- `Membership`: one tenant, the user's neutral roles there, and their directory
  groups, which m8flow uses as Business Process Model and Notation (BPMN)
  lanes.
- `TenantRef`: a tenant's id, alias, and display name.

Neutral tenant roles are `tenant-admin`, `editor`, `integrator`, `reviewer`,
`submitter`, and `viewer`. The platform role is `super-admin`. A provider maps
its IdP's role and group names to these before returning.

A provider raises only the errors in `integrations/auth/base/errors.py`:
`TokenInvalid`, `UserNotFound`, `TenantNotFound`, `ProviderUnavailable`, and
`CapabilityNotSupported`.

For every claim m8flow reads, with example tokens, see
[JWT token shape](./jwt-token-shape.md).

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
- Signed JSON Web Token (JWT) access tokens, or an RFC 7662 introspection endpoint for opaque
  tokens. Encrypted access tokens are rejected.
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

Pick the lightest option that describes your IdP:

| Option | Choose it when | Guide |
|---|---|---|
| Configure the `oidc` provider | Your IdP speaks standard OIDC, and roles, groups, and tenants sit in claims that a claim path can reach. | [Configure an OpenID Connect identity provider](../how-to/configure-an-oidc-identity-provider.md) |
| Extend the `oidc` provider | Claims need parsing or combining, such as a tenant and a role packed into one group path. | [Integrate your own identity provider](../how-to/integrate-your-own-identity-provider.md) |
| Write a full provider | You need the tenant administration pages, a tenant switch that re-issues tokens, or a token format the claim mapping can't read. | [Write an auth provider](./writing-a-provider.md) |

If your IdP can emit the versioned m8flow claim with complete, neutral tenant
roles, set `M8FLOW_AUTH_CONTRACT_CLAIMS=true` and skip most of the claim
mapping. See [The shortcut: emit the contract claim](./writing-a-provider.md#the-shortcut-emit-the-contract-claim).

### Steps to add a provider

To add your own provider, follow these steps:

1. Answer four questions about your IdP: which issuers you trust and what kind
   each is, how a token names its tenant and roles, how a token comes to carry
   a different tenant, and where the full list of a user's tenants lives. Each
   answer settles one part of the design.
2. Create a Python package for the provider, outside the m8flow repository.
3. Subclass `OidcProvider` (`integrations/auth/oidc/provider.py`) and override
   `extend_claims` to add your IdP's tenants and roles to the standard claims.
   Or subclass `OidcAuthProvider` and override `map_claims` to build
   `VerifiedClaims` yourself. Keep either free of network calls, because
   m8flow calls it on every request.
4. Add a factory function that takes an `AuthSettings` object and returns your
   provider. Read configuration once, into a settings object on the instance.
5. In your package's `pyproject.toml`, register the factory under the
   `m8flow.auth_providers` entry point:

   ```toml
   [project.entry-points."m8flow.auth_providers"]
   <provider-name> = "<package>.provider:build"
   ```

   Replace the following:

   - `<provider-name>`: the value you give `M8FLOW_AUTH_PROVIDER`. It can't be
     a built-in name (`keycloak`, `oidc`, or `auth0`).
   - `<package>`: your provider package's import name.

6. Subclass `OidcIssuerConformance`
   (`integrations/auth/testing/conformance.py`) in your tests. It runs the
   conformance suite against `FakeOidcIssuer`
   (`integrations/auth/testing/fake_oidc_issuer.py`) in place of a real IdP,
   so you supply only your provider and where its tokens put tenants.
7. Install the package into the backend's Python environment.
8. Set `M8FLOW_AUTH_PROVIDER=<provider-name>`.
9. Restart the backend, the Celery worker, and Celery beat.
10. Sign in to the designer as a non-admin user, such as `editor`.
11. Check that `GET /v1.0/m8flow/session` shows the expected tenant, and that
    `GET /v1.0/onboarding` and `GET /v1.0/tasks` succeed. Repeat the check
    after the user joins a second tenant and switches to it.

If m8flow can't find the provider name, the backend fails at startup with
`Unknown auth provider '<provider-name>'` and lists the providers it found.

[Integrate your own identity provider](../how-to/integrate-your-own-identity-provider.md)
walks through these steps with complete code for an example IdP.

## Rules every provider follows

Every provider, built-in or your own, follows these rules:

- Trust an explicit list of issuers, and check the issuer before fetching any
  signing key.
- Return only neutral role names from `map_claims`.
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
