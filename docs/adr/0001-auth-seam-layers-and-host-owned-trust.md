# 0001: Auth seam layers and host-owned trust

- Status: Accepted

## Context

m8flow delegates sign-in to an external identity provider (IdP) through one
seam, the auth provider, in
`m8flow-backend/src/m8flow_backend/integrations/auth/`. Several kinds of code
live behind that seam: the neutral contract the host calls, flows that span
several requests (login finalization, tenant switch, logout), and the
vendor-specific code for each IdP.

If these mix, two things go wrong. Vendor vocabulary (realms, organizations,
group paths) leaks into host code, and every provider re-implements security
rules such as "who may be a platform administrator". A provider that gets
that rule wrong can mint a `super-admin` from an ordinary tenant issuer.

## Decision

The seam has three layers, and imports only point inward:

- **`base/`** holds the port: the `AuthProvider` interface
  (`base/provider.py`), the neutral models (`VerifiedClaims`, `Membership`,
  `TenantRef`, `TrustDomain`, `SwitchMode`, in `base/models.py`), errors,
  role names, capability interfaces, the OIDC engine (`base/oidc.py`), and
  the trust policy (`base/trust.py`).
- **`core/`** holds the flows: `AuthService` (tenant switch, logout cleanup,
  membership authority, the session view), the optional membership cache,
  and the m8flow claim contract.
- **Adapters** (`keycloak/`, `oidc/`) implement the port for one kind of IdP.

`base` imports neither `core` nor any adapter. `core` imports no adapter.
Adapters never import each other. Host code reaches the seam only through
`get_auth_provider()` and `AuthService`.

A provider states facts about its IdP, such as the `TrustDomain` of each
issuer it trusts. The host applies the trust policy to every verified token,
whatever claim shape produced it: `enforce_trust_policy` drops `super-admin`
from the roles and memberships of any token whose issuer isn't `PLATFORM`.
`OidcAuthProvider.verify_token` calls it after `map_claims`, so a provider
built on the engine can't skip it.

The layering is enforced by
`tests/unit/m8flow_backend/integrations/auth/test_auth_layering.py`, which
parses each package's imports and fails on any import that points the wrong
way. The same test checks that selecting the `oidc` provider never loads the
Keycloak adapter.

## Consequences

- A new provider depends only on `base` and, where useful, `core` helpers.
  It can't quietly depend on Keycloak.
- The trust rule lives in one place. Changing who counts as a platform
  administrator is a host change, not a change to every provider.
- Modules that moved inward keep their old import paths as re-exports:
  `core/trust.py` re-exports `base/trust.py`, and `core/switching.py`
  re-exports `SwitchMode` from `base/models.py`.
- A layering violation fails the unit test suite instead of being caught in
  review.
