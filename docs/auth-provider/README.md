# Auth provider

m8flow does not authenticate users itself. It delegates sign-in to an external
OpenID Connect identity provider (IdP) and talks to it only through one
pluggable seam, the **auth provider**. The provider turns your IdP's tokens and
APIs into neutral types, so connecting a new IdP never changes host code.

m8flow ships three providers:

- `keycloak`, the default, with Keycloak Organizations as tenants.
- `oidc`, which connects any standard OpenID Connect IdP by configuration only.
- `auth0`, with Auth0 Organizations as tenants and tenant administration.

New to the seam? Start with the [Auth provider overview](./overview.md). It
shows what the provider exposes and the four ways to connect your own IdP,
each with an example.

Each page covers one part of the seam:

| Document | Read it when you want to... |
|---|---|
| [Auth provider overview](./overview.md) | get the whole picture on one page: what the provider exposes, what your IdP needs, and the four ways to connect your own, with examples |
| [How it works](./how-it-works.md) | understand the architecture, the request lifecycle, login, tenant switching and logout |
| [Identity provider prerequisites](./prerequisites.md) | know what an IdP must provide, and how Keycloak must be configured |
| [JWT token shape](./jwt-token-shape.md) | see exactly which token claims m8flow reads, with examples |
| [Configure an OpenID Connect identity provider](../how-to/configure-an-oidc-identity-provider.md) | connect Okta, Auth0, Microsoft Entra ID, or another OIDC server with the built-in `oidc` provider, without writing code |
| [Integrate your own identity provider](../how-to/integrate-your-own-identity-provider.md) | add IdP-specific logic, such as parsing tenants out of a claim, with a small provider in your own package |
| [Sign in with Auth0](../how-to/use-auth0.md) | use Auth0 Organizations as tenants, with the designer's tenant administration pages |
| [Write an auth provider](./writing-a-provider.md) | implement your own provider, using multi-tenant Keycloak as the worked example |

## In one paragraph

The browser logs in at the IdP and gets an access token. On every request the
backend verifies that token through the provider (`verify_token`), which turns
the vendor's claims into a neutral `VerifiedClaims` object: who the user is,
which tenants they belong to, and which roles they hold there. The host then
picks the active tenant (the `m8flow_selected_tenant` cookie is authoritative),
syncs the user's tenant-scoped groups into the database, and applies RBAC.
Flows that span several steps (login finalization, tenant switch, logout
cleanup) are owned by `AuthService`, so a provider only states facts about its
IdP and never re-implements a flow.

## Where the code lives

All paths are relative to `m8flow-backend/src/m8flow_backend/`.

| Path | What it is |
|---|---|
| `integrations/auth/base/` | The contract: `AuthProvider`, neutral models (`VerifiedClaims`, `Membership`, `TenantRef`, `TrustDomain`, ...), capability interfaces, errors, role names, and the generic OIDC engine (`base/oidc.py`). |
| `integrations/auth/core/` | Provider-agnostic flows: `AuthService`, switch modes, the membership-authority rule, the opt-in membership cache, and the m8flow claim contract. |
| `integrations/auth/keycloak/` | The Keycloak provider. Only code inside `integrations/auth/` may import it (enforced by ruff `TID251`). |
| `integrations/auth/oidc/` | The generic OpenID Connect provider (`M8FLOW_AUTH_PROVIDER=oidc`), configured by environment variables only. |
| `integrations/auth/auth0/` | The Auth0 provider (`M8FLOW_AUTH_PROVIDER=auth0`), built on the `oidc` provider, plus its post-login Action. |
| `integrations/auth/testing/` | The provider conformance suite and an in-memory reference provider. |
| `integrations/auth/factory.py` | Picks the active provider from `M8FLOW_AUTH_PROVIDER`. |
| `auth/` | Host side: token decoding, request authentication middleware, tenant binding (`bind.py`), active-tenant selection (`resolve.py`). |
| `keycloak-extensions/realm-info-mapper/` (repo root) | The Keycloak protocol mappers that put tenant information into tokens. |

## Rules that always hold

- Host code never imports a vendor package. It calls `get_auth_provider()` and
  `AuthService`.
- The `m8flow_selected_tenant` cookie decides the active tenant. A token's
  tenant claim is a hint, and frontend `localStorage` is never authoritative.
- A token that lists organizations is **not** proof of the user's roles in a
  tenant. Unless the provider marks a membership `roles_complete`, the host
  enriches it from the provider's directory.
- Backend route authorization (`allow_uri` and the dispatcher) is the final
  enforcement layer. Provider capabilities say what the IdP *can* do, never
  what a user *may* do.

## Related pages

- [About multi-tenancy and access control](../explanation/multi-tenancy-and-access.md)
- [Configuration](../reference/configuration.md#keycloak-and-sign-in)
