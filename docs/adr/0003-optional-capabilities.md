# 0003: Admin and directory capabilities are optional

- Status: Accepted

## Context

m8flow's tenant administration (members, groups, roles, invitations, and
tenant creation) needs write access to the identity provider's directory.
Keycloak has an Admin API that supports all of it. Many identity providers
don't, or m8flow's client isn't allowed to use it.

If the `AuthProvider` interface required these operations, a sign-in-only
provider would have to implement them with stubs that fail at run time, and
callers couldn't tell in advance what works.

## Decision

The required `AuthProvider` interface covers sign-in, token verification,
directory reads, and self-description. Administration is split into optional
capability interfaces in `base/capabilities.py`: `SupportsUserAdmin`,
`SupportsTenantAdmin`, `SupportsGroupAdmin`, `SupportsRoleAdmin`,
`SupportsDirectoryAdmin` (the four combined), and `SupportsProvisioning`.

A provider exposes each one through an accessor property (`user_admin`,
`tenant_admin`, `group_admin`, `role_admin`, `directory_admin`,
`provisioning`). By default each accessor raises `CapabilityNotSupported`.
A provider that supports a capability returns an object implementing the
interface. Callers use the accessors and never check for methods with
`hasattr`.

`AuthService.capabilities()` reports which capabilities the provider
supports, and `GET /v1.0/m8flow/session` returns that map in its
`capabilities` field. It says what the identity provider can do, never what
the user may do; that remains the job of RBAC and `POST
/v1.0/permissions-check`.

The conformance suite checks that each accessor matches what the provider
declares, and that `AuthService.capabilities()` reports the same.

## Consequences

- A provider can implement sign-in only. The generic `oidc` provider declines
  every admin capability.
- With such a provider, the admin routes that need a capability don't work,
  and administrators manage users and tenants at their identity provider.
- The designer can read `capabilities` to hide administration it can't
  offer, alongside the permission checks it already makes.
- Adding an admin operation means adding it to a capability interface, not
  to the required contract, so existing providers keep working.
