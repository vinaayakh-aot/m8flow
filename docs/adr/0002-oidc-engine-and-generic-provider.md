# 0002: One OIDC engine and a generic OIDC provider

- Status: Accepted. The hook list below is superseded by
  [0004](0004-issuer-policy-and-sign-in-transaction.md): the engine now takes
  one `IssuerPolicy` per issuer.

## Context

Most identity providers speak standard OpenID Connect: discovery, JWKS, the
authorization-code and refresh grants, and RP-initiated logout. What differs
between them is small: endpoint URLs, which issuers and audiences to trust,
how the client authenticates, which signing algorithms are used, and where
claims live in the token.

An interface with only one implementation can't show whether it leaks that
implementation's shape. With Keycloak as the only provider, Keycloak
assumptions could enter the contract unnoticed.

## Decision

`base/oidc.py` holds one spec-driven engine:

- `OidcClient` implements discovery and JWKS caching, signature checks, the
  token-endpoint grants, and authorization and logout URL building.
  Everything vendor-shaped is a hook method: `discovery_url`, `token_url`,
  `authorization_endpoint`, `logout_endpoint`, `internalize_url`,
  `realm_from_issuer`, `issuer_is_allowed`, `audience_is_allowed`,
  `client_id`, `client_id_for`, `client_auth_params`, `client_auth_for`,
  `supported_algorithms`, `leeway_seconds`, `signing_key`, `scopes`,
  `extra_authorize_params`, `logout_params`, and `untrusted_issuer_message`.
  Every per-request hook takes the issuer, so a provider with several
  issuers fills hooks instead of replacing the URL builders.
- `OidcAuthProvider` implements the session and verification methods of
  `AuthProvider` on top of an `OidcClient`, and leaves `map_claims` to the
  provider.

Each hook's default keeps the Keycloak provider's behaviour: `RS256` only,
no clock leeway, the first RSA key matching the `kid`, and
`client_secret_post`. The Keycloak adapter overrides only the URL, issuer,
audience, and client hooks.

A second built-in provider, `oidc` (`integrations/auth/oidc/`), is
configured by environment variables only. It overrides the hooks with
stricter rules: endpoints come from discovery and the discovery `issuer` must
equal the configured issuer, the audience is required, ID tokens are refused
as bearer tokens, keys are filtered on `use` and `alg`, only asymmetric
algorithms are accepted, the default leeway is 60 seconds, and client
authentication follows discovery. It adds RFC 7662 introspection for opaque
tokens and maps claims through declarative presets.

Both providers, and the in-memory test provider, run the same
`AuthProviderConformance` suite (`testing/conformance.py`). The generic
provider runs it against `FakeOidcIssuer`, which serves non-Keycloak URL
layouts and claim names.

## Consequences

- Supporting a new standard IdP is usually configuration, not code.
- A provider that needs code subclasses the engine and overrides only the
  hooks that differ.
- The Keycloak provider's behaviour doesn't change when the engine gains a
  hook, because every default keeps it.
- Two independent implementations run one conformance suite, so a contract
  change that only fits one IdP fails a test.
- The generic provider's stricter rules apply only to it. Tightening the
  Keycloak provider is a separate, opt-in decision.
