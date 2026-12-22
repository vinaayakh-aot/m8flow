# 0004: Issuer policy and the sign-in transaction behind the seam

- Status: Accepted
- Supersedes: the hook list in [0002](0002-oidc-engine-and-generic-provider.md)

## Context

[0002](0002-oidc-engine-and-generic-provider.md) put every vendor-shaped
fact behind a hook method on `OidcClient`, 19 in all. The generic provider
overrode 17 of them, almost all as one-line reads of its per-issuer
settings, and hooks were added in pairs (`client_id` and `client_id_for`).
The discovery `issuer` check ran before keys were trusted only because one
hook happened to call another first.

The browser sign-in was split the other way. The route owned `state`, the
cookie binding a callback to its browser, and the restart, while the
provider only built URLs. Adding PKCE, a real OIDC nonce or ID-token
validation meant changing the route, the `AuthProvider` interface, the
engine and every test double at once, so none of it was done.

## Decision

**The engine takes data, not hooks.** `OidcClient` implements three hooks:
`policy(key)` returns an `IssuerPolicy` (endpoints, client authentication,
algorithms, leeway, scopes, authorize and logout parameters, key-selection
rules, an internal-URL rewrite); `issuer_key(iss)` routes a trusted issuer;
`audience_is_allowed(payload)` accepts an access token. Every engine
operation starts from `policy(key)`, so the generic provider's
discovery-and-issuer check runs before any endpoint or key is used. The
Keycloak adapter is a policy factory for realm URLs; its values are the
ones it used before.

**The sign-in transaction lives in `core/login.py`.** `LoginFlow.begin`
returns the redirect and a cookie; `LoginFlow.complete` returns tokens, a
restart, or a `LoginError`. Routes only move cookies and redirects. When
`AuthProvider.login_hardening` is true, the flow signs `state`, keeps a PKCE
verifier and nonce in a signed `HttpOnly` cookie, accepts only known issuers
as sign-in hints, and passes the verifier, nonce and RFC 9207 `iss` to
`exchange_code`, where the engine validates the ID token. Otherwise it
produces the original `state` and cookie exactly.

`login_hardening` is true for the `oidc` and `auth0` providers. For Keycloak
it is opt-in with `M8FLOW_AUTH_LOGIN_HARDENING`, because existing designer
sessions and pinned flows depend on the original transaction.

## Consequences

- Supporting another IdP's quirk is a policy value, usually set from
  discovery, not a new hook.
- The sign-in rules for every provider are tested through
  `LoginFlow.begin`/`complete` and `exchange_code`, against
  `FakeOidcIssuer`, which checks PKCE and echoes the nonce like a real IdP.
- The signing key is `FLASK_SESSION_SECRET_KEY`; every backend replica must
  share it, or callbacks that land on another replica fail with
  `invalid_state`.
- Turning hardening on for Keycloak by default is a separate decision; the
  flag and its tests exist for it.
