# Configure an OpenID Connect identity provider

Sign users in to m8flow with an OpenID Connect (OIDC) identity provider other
than Keycloak, such as Okta, Auth0, or Microsoft Entra ID, using environment
variables only. m8flow selects this setup with `M8FLOW_AUTH_PROVIDER=oidc`.

The `oidc` provider handles sign-in and token checks. It doesn't manage users,
tenants, or groups at the identity provider (IdP). If you need the designer's
tenant administration pages, keep the default Keycloak provider. See
[Limitations](#limitations).

## Prerequisites

You need the following:

- An OIDC identity provider that publishes a discovery document at
  `<issuer>/.well-known/openid-configuration`, and an admin account for it.
- A confidential web application (client) registered at the IdP, with its
  client ID and client secret (or a private key, see
  [Client authentication](#client-authentication)).
- On that client, these URLs registered:
  - Sign-in redirect URI: `http(s)://<backend-host>/v1.0/login_return`, where
    `<backend-host>` is the host and port the browser uses to reach the
    m8flow backend. On a local stack, this is
    `http://localhost:6840/v1.0/login_return`.
  - Post-logout redirect URI: the designer origin, for example
    `http://localhost:6853/`.
- The authorization-code and refresh-token grants enabled on the client.
- An API (resource) at the IdP that issues **JWT access tokens** whose `aud`
  claim m8flow can check. Most IdPs issue opaque or IdP-only access tokens
  until you register an API. See the per-IdP examples.

## Select the provider

To switch m8flow to the `oidc` provider, follow these steps:

1. In `.env`, set the provider and your issuer:

   ```bash
   M8FLOW_AUTH_PROVIDER=oidc
   M8FLOW_OIDC_ISSUER=https://idp.example.com/
   M8FLOW_OIDC_CLIENT_ID=<client-id>
   M8FLOW_OIDC_CLIENT_SECRET=<client-secret>
   M8FLOW_OIDC_AUDIENCES=<api-audience>
   ```

2. Add the variables for your IdP from the [examples](#examples).
3. Restart the backend.
4. Open the designer and sign in.

The backend reads these settings once at startup. A missing or invalid value
stops the provider from loading, and the error names the setting.

## Variables

### Issuer and client

| Variable | Default | Meaning |
|---|---|---|
| `M8FLOW_AUTH_PROVIDER` | `keycloak` | Set to `oidc` to use this provider. |
| `M8FLOW_OIDC_ISSUER` | none (required) | The issuer URL, exactly as the IdP writes it in the `iss` claim, including any trailing slash. May contain `{tenantid}`; see [Microsoft Entra ID, multi-tenant](#microsoft-entra-id-multi-tenant). |
| `M8FLOW_OIDC_CLIENT_ID` | none (required) | The client ID registered at the IdP. |
| `M8FLOW_OIDC_CLIENT_SECRET` | empty | The client secret. |
| `M8FLOW_OIDC_ISSUER_KEY` | `default` | The name m8flow uses for this issuer in its `authentication_identifier` cookie. |
| `M8FLOW_OIDC_DISCOVERY_URL` | `<issuer>/.well-known/openid-configuration` | Override the discovery document URL. Required when the issuer contains `{tenantid}`. |
| `M8FLOW_OIDC_ALLOWED_TENANTS` | empty | For an issuer containing `{tenantid}`: the tenant IDs accepted, comma-separated. Required for such an issuer. |
| `M8FLOW_OIDC_TRUST_DOMAIN` | `shared` | What kind of issuer this is: `shared` (one issuer for many tenants), `tenant` (the issuer is one tenant), or `platform` (platform administrators). |
| `M8FLOW_OIDC_SCOPES` | `openid email profile` | Scopes requested at sign-in, separated by commas or spaces. |
| `M8FLOW_OIDC_AUTHORIZE_PARAMS` | empty | Extra sign-in request parameters, as a query string, for example `audience=https://api.example.com&organization=org_123`. |
| `M8FLOW_OIDC_REQUEST_OFFLINE_ACCESS` | `true` | Add the `offline_access` scope when the discovery document lists it in `scopes_supported`, so Okta, Entra ID, and Auth0 return a refresh token. `openid` is always requested. |
| `M8FLOW_OIDC_INTERNAL_BASE_URL` | empty | The origin the backend uses for back-channel calls (token, JWKS, introspection, userinfo, revocation) when the IdP's public origin isn't reachable from the backend, for example `http://authentik:9000` in Docker Compose. Browser redirects still use the public URLs. |
| `M8FLOW_AUTH_REDIRECT_URI` | `<backend origin>/v1.0/login_return` | The sign-in callback URL sent to the IdP. Set it when the backend runs behind a proxy that changes the host or scheme, so it matches the redirect URI registered at the IdP exactly. |

### Token checks

| Variable | Default | Meaning |
|---|---|---|
| `M8FLOW_OIDC_AUDIENCES` | the client ID | Accepted access-token `aud` values, comma-separated. |
| `M8FLOW_OIDC_TOKEN_VALIDATION` | `jwt` | `jwt` checks the token signature locally. `introspection` asks the IdP's RFC 7662 introspection endpoint. `userinfo` checks an opaque token at `M8FLOW_OIDC_TOKENINFO_ENDPOINT` and reads the user from the userinfo endpoint; see [Opaque access tokens](#opaque-access-tokens). |
| `M8FLOW_OIDC_TOKENINFO_ENDPOINT` | empty | For `userinfo` validation: a URL that returns the token's `aud` or `azp` when called with `?access_token=`. Required for `userinfo`. |
| `M8FLOW_OIDC_ACCEPT_CLIENT_ID_CLAIM` | `false` | Accept a JWT access token that has no `aud` when its `client_id` claim is the configured client ID, as Amazon Cognito issues them. |
| `M8FLOW_OIDC_USERINFO_ENRICHMENT` | `false` | When an access token has no username or email claim, read them from the userinfo endpoint (cached for 5 minutes per user). Auth0, Okta, and Entra ID access tokens often omit them. |
| `M8FLOW_OIDC_JWKS_REFETCH_COOLDOWN_SECONDS` | `30` | A token with an unknown key ID makes the backend fetch the JWKS again at most once in this time. |
| `M8FLOW_OIDC_ALGORITHMS` | from discovery | Accepted signing algorithms, comma-separated. Allowed values: `RS256`, `RS384`, `RS512`, `PS256`, `PS384`, `PS512`, `ES256`, `ES384`, `ES512`, `EdDSA`. When unset, m8flow uses the algorithms in the discovery document's `id_token_signing_alg_values_supported` that are on this list, or `RS256`. |
| `M8FLOW_OIDC_LEEWAY_SECONDS` | `60` | Allowed clock difference, in seconds, when checking `exp`, `iat`, and `nbf`. |
| `M8FLOW_OIDC_INTROSPECTION_CACHE_SECONDS` | `30` | How long an introspection result is reused. Never longer than the token's own expiry. |
| `M8FLOW_OIDC_END_SESSION_ENDPOINT` | empty | The IdP's sign-out URL, used when its discovery document has no `end_session_endpoint`. Without either, signing out of m8flow leaves the IdP session open. The `auth0` provider defaults it to `<issuer>/oidc/logout`. |

### Client credentials

| Variable | Default | Meaning |
|---|---|---|
| `M8FLOW_OIDC_CLIENT_AUTH` | from discovery | How the backend authenticates to the token endpoint: `client_secret_basic`, `client_secret_post`, `private_key_jwt`, or `none` (a public client, which sends only `client_id` and relies on PKCE). With no secret and no private key, `none` is used. |
| `M8FLOW_OIDC_PRIVATE_KEY_PATH` | empty | Path to a PEM private key (RSA or EC). Required for `private_key_jwt`. |
| `M8FLOW_OIDC_PRIVATE_KEY_ID` | empty | The key ID (`kid`) the IdP knows the key by. Sent in the client assertion header. |

### Platform-admin issuer

| Variable | Default | Meaning |
|---|---|---|
| `M8FLOW_OIDC_PLATFORM_ISSUER` | empty | A second issuer for platform administrators. Tokens from it are trusted as `platform`. |
| `M8FLOW_OIDC_PLATFORM_ISSUER_KEY` | `master` | The name of the platform issuer. The designer's **Platform Admin Sign In** sends `master`. |
| `M8FLOW_OIDC_PLATFORM_CLIENT_ID` | `M8FLOW_OIDC_CLIENT_ID` | Client ID at the platform issuer. |
| `M8FLOW_OIDC_PLATFORM_CLIENT_SECRET` | `M8FLOW_OIDC_CLIENT_SECRET` | Client secret at the platform issuer. |
| `M8FLOW_OIDC_PLATFORM_DISCOVERY_URL` | `<platform-issuer>/.well-known/openid-configuration` | Override the platform discovery URL. |
| `M8FLOW_OIDC_PLATFORM_AUTHORIZE_PARAMS` | empty | Extra sign-in parameters for the platform issuer. The `auth0` provider defaults it to the main issuer's `audience=`. |
| `M8FLOW_OIDC_PLATFORM_END_SESSION_ENDPOINT` | empty | `M8FLOW_OIDC_END_SESSION_ENDPOINT` for the platform issuer. |

The platform issuer shares the audiences, scopes, token validation,
algorithms, leeway, and client authentication settings of the main issuer.

### Claims and tenants

| Variable | Default | Meaning |
|---|---|---|
| `M8FLOW_OIDC_CLAIM_PRESET` | `generic` | Where to find user, role, and tenant claims: `generic`, `keycloak`, `auth0`, `entra`, `okta`, or `google`. See [Claim presets](#claim-presets). |
| `M8FLOW_OIDC_USERNAME_CLAIMS` | from preset | Claims tried in order for the username, comma-separated. |
| `M8FLOW_OIDC_EMAIL_CLAIM` | `email` | The email claim. |
| `M8FLOW_OIDC_ROLE_CLAIMS` | from preset | Claims holding role names, comma-separated. |
| `M8FLOW_OIDC_GROUP_CLAIMS` | from preset | Claims holding group names, comma-separated. Group names are also mapped to roles. |
| `M8FLOW_OIDC_TENANT_CLAIM` | from preset | The claim naming the user's tenant or tenants. |
| `M8FLOW_OIDC_TENANT_NAME_CLAIM` | from preset | The claim holding the tenant's display name. |
| `M8FLOW_OIDC_ROLE_MAP` | empty | IdP role or group names to m8flow roles, as `IdPName=m8flow-role` pairs separated by commas or semicolons. See [Map roles](#map-roles). |
| `M8FLOW_OIDC_DEFAULT_TENANT` | `m8flow` | The tenant users work in when the token names none. |
| `M8FLOW_OIDC_DEFAULT_TENANT_NAME` | `M8FLOW_OIDC_DEFAULT_TENANT` | The display name of the default tenant. |
| `M8FLOW_OIDC_PROVISION_TENANTS` | `false` | Create the m8flow tenant the first time a user selects a tenant their verified token names (for example an Entra directory ID or an Auth0 organization). Only tenants the token itself lists are created. Platform-issuer tokens never create tenants. |

When a token sets `email_verified` to `false`, m8flow ignores its email: the
email is not stored, and it is not used as the username.

Claim names can be dotted paths, such as `realm_access.roles`. A claim name
that itself contains dots, such as the namespaced Auth0 claim
`https://example.com/roles`, is matched whole first.

### Several issuers

To trust more than two issuers, set `M8FLOW_OIDC_ISSUERS` to a JSON list.
When it's set, m8flow ignores all the single-issuer variables above
(`M8FLOW_OIDC_ISSUER` through the platform variables); the claim variables
still apply. Each object takes these keys: `key`, `issuer`, `client_id`
(required), `client_secret`, `client_auth`, `private_key_path`,
`private_key_id`, `audiences`, `scopes`, `authorize_params`,
`token_validation`, `trust_domain`, `discovery_url`, `allowed_tenants`,
`algorithms`, `leeway_seconds`, `introspection_cache_seconds`,
`internal_base_url`, `accept_client_id_claim`, `request_offline_access`,
`userinfo_enrichment`, `tokeninfo_endpoint`, `provision_tenants`, and
`jwks_refetch_cooldown_seconds`. For
example:

```bash
M8FLOW_OIDC_ISSUERS='[
  {"key": "default", "issuer": "https://acme.okta.com/oauth2/default",
   "client_id": "<id>", "client_secret": "<secret>", "audiences": "api://m8flow"},
  {"key": "master", "issuer": "https://ops.okta.com/oauth2/default",
   "client_id": "<id>", "client_secret": "<secret>", "audiences": "api://m8flow",
   "trust_domain": "platform"}
]'
```

## Examples

Each example lists only the variables it needs on top of
`M8FLOW_AUTH_PROVIDER=oidc`. Replace the values in angle brackets.

### Okta

Use a custom authorization server, such as `default`. Okta's org
authorization server issues access tokens meant only for Okta itself.

```bash
M8FLOW_OIDC_ISSUER=https://<your-org>.okta.com/oauth2/default
M8FLOW_OIDC_CLIENT_ID=<client-id>
M8FLOW_OIDC_CLIENT_SECRET=<client-secret>
M8FLOW_OIDC_AUDIENCES=api://default
M8FLOW_OIDC_CLAIM_PRESET=okta
M8FLOW_OIDC_SCOPES=openid email profile offline_access
M8FLOW_OIDC_ROLE_MAP=m8flow-editors=editor,m8flow-reviewers=reviewer
```

Add a `groups` claim to the access token in the authorization server's
**Claims** settings, so group membership reaches m8flow. Okta tokens name no
tenant, so every user works in the default tenant.

### Auth0

For Auth0 with Organizations as tenants and the designer's tenant
administration pages, use the dedicated `auth0` provider instead: see
[Sign in with Auth0](use-auth0.md). The `oidc` setup below signs users in
without any admin features.

Register an API in Auth0 and request it with the `audience` parameter;
without it, Auth0 issues an opaque access token. The issuer ends with a slash.

```bash
M8FLOW_OIDC_ISSUER=https://<your-tenant>.auth0.com/
M8FLOW_OIDC_CLIENT_ID=<client-id>
M8FLOW_OIDC_CLIENT_SECRET=<client-secret>
M8FLOW_OIDC_AUDIENCES=https://api.m8flow.example
M8FLOW_OIDC_AUTHORIZE_PARAMS=audience=https://api.m8flow.example
M8FLOW_OIDC_SCOPES=openid email profile offline_access
M8FLOW_OIDC_CLAIM_PRESET=auth0
M8FLOW_OIDC_ROLE_CLAIMS=https://m8flow.example/roles
M8FLOW_OIDC_CLIENT_AUTH=client_secret_post
```

With Auth0 Organizations, each token carries `org_id` and `org_name`, and
m8flow uses `org_id` as the tenant. To send users to one organization, add it
to the sign-in parameters:
`M8FLOW_OIDC_AUTHORIZE_PARAMS=audience=https://api.m8flow.example&organization=<org-id>`.

Auth0 puts no roles in tokens by default. Add a post-login Action that sets a
namespaced claim (here `https://m8flow.example/roles`) and point
`M8FLOW_OIDC_ROLE_CLAIMS` at it. Set `M8FLOW_OIDC_CLIENT_AUTH` to match the
application's **Token Endpoint Authentication Method** in Auth0.

### Microsoft Entra ID, single tenant

Expose an API on the app registration (for example a scope named
`access_as_user`), and set **Requested access token version** to 2 in the
app manifest so the issuer matches the v2.0 issuer below.

```bash
M8FLOW_OIDC_ISSUER=https://login.microsoftonline.com/<directory-id>/v2.0
M8FLOW_OIDC_CLIENT_ID=<application-id>
M8FLOW_OIDC_CLIENT_SECRET=<client-secret>
M8FLOW_OIDC_AUDIENCES=<application-id>,api://<application-id>
M8FLOW_OIDC_SCOPES=openid email profile offline_access api://<application-id>/access_as_user
M8FLOW_OIDC_CLAIM_PRESET=entra
M8FLOW_OIDC_ROLE_MAP=M8flow.Editor=editor,M8flow.Reviewer=reviewer
```

The `entra` preset reads app roles from `roles` and uses the directory ID
(`tid`) as the tenant. Without the API scope, Entra issues an access token for
Microsoft Graph, which m8flow can't verify.

### Microsoft Entra ID, multi-tenant

For an app registration that accepts several directories, use the issuer
template with `{tenantid}`, the `organizations` discovery document, and the
list of directories you accept:

```bash
M8FLOW_OIDC_ISSUER=https://login.microsoftonline.com/{tenantid}/v2.0
M8FLOW_OIDC_DISCOVERY_URL=https://login.microsoftonline.com/organizations/v2.0/.well-known/openid-configuration
M8FLOW_OIDC_ALLOWED_TENANTS=<directory-id-1>,<directory-id-2>
M8FLOW_OIDC_CLIENT_ID=<application-id>
M8FLOW_OIDC_CLIENT_SECRET=<client-secret>
M8FLOW_OIDC_AUDIENCES=<application-id>,api://<application-id>
M8FLOW_OIDC_SCOPES=openid email profile offline_access api://<application-id>/access_as_user
M8FLOW_OIDC_CLAIM_PRESET=entra
```

m8flow accepts a token only when its `iss` matches the template and the
directory ID in it is on `M8FLOW_OIDC_ALLOWED_TENANTS`. Each directory becomes
its own m8flow tenant.

### A generic OIDC server

Any server with a discovery document works the same way. With the `generic`
preset, m8flow reads the username from `preferred_username`, `email`, or
`sub`, roles from `roles`, and groups from `groups`:

```bash
M8FLOW_OIDC_ISSUER=https://sso.example.com/realms/apps
M8FLOW_OIDC_CLIENT_ID=m8flow
M8FLOW_OIDC_CLIENT_SECRET=<client-secret>
M8FLOW_OIDC_AUDIENCES=m8flow-api
M8FLOW_OIDC_TENANT_CLAIM=tenant
M8FLOW_OIDC_ROLE_MAP=workflow-admin=tenant-admin,workflow-author=editor
```

The tenant claim can be a string, a list of strings, a list of objects with
`id`, `alias`, and `name`, or an object keyed by tenant alias.

### A platform-admin issuer

Platform administrators (`super-admin`) sign in through a separate issuer.
m8flow honours the `super-admin` role only from that issuer; from any other
issuer it removes the role from the token's claims.

```bash
M8FLOW_OIDC_PLATFORM_ISSUER=https://<ops-org>.okta.com/oauth2/default
M8FLOW_OIDC_PLATFORM_CLIENT_ID=<platform-client-id>
M8FLOW_OIDC_PLATFORM_CLIENT_SECRET=<platform-client-secret>
M8FLOW_OIDC_ROLE_MAP=m8flow-platform-admins=super-admin,m8flow-editors=editor
```

Register the same redirect URIs on the platform client. The designer's
**Platform Admin Sign In** button signs in through this issuer. Its tokens
must carry one of the audiences in `M8FLOW_OIDC_AUDIENCES`, or the platform
client ID when that variable is unset.

## Claim presets

| Preset | Username | Roles from | Groups from | Tenant |
|---|---|---|---|---|
| `generic` | `preferred_username`, `email`, `sub` | `roles` | `groups` | none |
| `keycloak` | `preferred_username`, `username` | `roles`, `realm_access.roles` | `groups` | `organization` |
| `auth0` | `preferred_username`, `nickname`, `email`, `sub` | `roles`, `permissions` | none | `org_id` (name `org_name`) |
| `entra` | `preferred_username`, `upn`, `email`, `sub` | `roles` | `groups` | `tid` |
| `okta` | `preferred_username`, `sub` | `roles` | `groups` | none |
| `google` | `email`, `sub` | none | none | `hd` |

Any `M8FLOW_OIDC_*_CLAIM` or `M8FLOW_OIDC_*_CLAIMS` variable overrides the
preset's value for that field.

## Map roles

m8flow's tenant roles are `tenant-admin`, `editor`, `integrator`, `reviewer`,
`submitter`, and `viewer`. The platform role is `super-admin`. See
[Roles and permissions](../reference/roles-and-permissions.md).

m8flow collects names from the role claims and the group claims, keeps the
last segment of path-like names (`/Teams/Editors` becomes `Editors`), and then
applies `M8FLOW_OIDC_ROLE_MAP`. Names that are already m8flow role names need
no mapping. Names are case-sensitive.

```bash
M8FLOW_OIDC_ROLE_MAP=Admins=tenant-admin;Designers=editor;Approvers=reviewer;Everyone=viewer
```

When a token names one tenant, its roles apply to that tenant. When it names
no tenant, the user works in `M8FLOW_OIDC_DEFAULT_TENANT` with those roles.
The token is the only source of roles: m8flow doesn't look users up at the
IdP, so a role change takes effect when the user's next token is issued.

## Opaque access tokens

If your IdP issues opaque (non-JWT) access tokens, validate them with the
IdP's RFC 7662 introspection endpoint:

```bash
M8FLOW_OIDC_TOKEN_VALIDATION=introspection
M8FLOW_OIDC_INTROSPECTION_CACHE_SECONDS=30
```

The discovery document must list an `introspection_endpoint`. The backend
calls it with the client credentials, accepts only `active` tokens whose
audience or `client_id` matches, and caches each result for the cache
setting or until the token expires, whichever is sooner. A token revoked at
the IdP can stay usable for up to the cache time. Set it to `0` to call the
IdP on every request.

An IdP without introspection, such as Google, can be checked through
userinfo instead. Userinfo alone can't tell which application a token was
issued to, so m8flow first asks a token-info endpoint for the token's
audience and accepts the token only if it names m8flow's client:

```bash
M8FLOW_OIDC_TOKEN_VALIDATION=userinfo
M8FLOW_OIDC_TOKENINFO_ENDPOINT=https://oauth2.googleapis.com/tokeninfo
M8FLOW_OIDC_CLAIM_PRESET=google
```

Results are cached like introspection results.

## Client authentication

When `M8FLOW_OIDC_CLIENT_AUTH` is unset, the backend reads
`token_endpoint_auth_methods_supported` from discovery and uses
`client_secret_basic` if it's listed (or if the list is missing), then
`client_secret_post`, then `private_key_jwt` if a private key is configured.
If your client is registered for a different method than the one discovery
lists first, set `M8FLOW_OIDC_CLIENT_AUTH` explicitly.

For `private_key_jwt`, upload the public key or certificate to the IdP and
set:

```bash
M8FLOW_OIDC_CLIENT_AUTH=private_key_jwt
M8FLOW_OIDC_PRIVATE_KEY_PATH=/run/secrets/m8flow-oidc-key.pem
M8FLOW_OIDC_PRIVATE_KEY_ID=<key-id>
```

## How sign-in works

The browser sign-in follows OpenID Connect Core with the OAuth 2.0 security
best practices:

- every authorization request carries a PKCE `code_challenge` (`S256`) and a
  `nonce`;
- `state` is signed by the backend, and a signed, `HttpOnly` cookie scoped
  to `/v1.0/login_return` holds the PKCE verifier and nonce for that one
  attempt;
- the callback refuses a `state` the backend didn't sign, and refuses an
  `iss` parameter (RFC 9207) that names another issuer;
- the code exchange sends the PKCE verifier, and the returned ID token must
  be valid: signature, `iss`, `aud` containing the client ID, `azp`, `exp`,
  `nonce`, and `at_hash` when present;
- a sign-in hint (`authentication_identifier`) that names no configured
  issuer falls back to the default issuer.

If the callback arrives without its cookie (the sign-in page was left open
for more than an hour, or the browser blocked the cookie), the backend
starts one fresh attempt instead of redeeming the code.

## How tokens are checked

For each request, the backend:

- fetches the issuer's discovery document and refuses it unless its `issuer`
  equals the configured issuer exactly;
- takes the authorization, token, JWKS, introspection, and end-session
  endpoints from discovery, so you never configure endpoint URLs;
- requires the token's `iss` to match a configured issuer, and its `aud` to
  contain one of the accepted audiences;
- refuses ID tokens used as bearer tokens: tokens with `typ` `ID`,
  `token_use` `id`, or the ID-token-only claims `nonce`, `at_hash`,
  `c_hash`, or `s_hash`;
- uses only signing keys whose `use` is `sig` (or unset) and whose `alg`
  matches the token, including keys published only as an `x5c`
  certificate;
- never accepts `none` or shared-secret (`HS*`) algorithms.

On sign-out, the backend revokes the refresh token at the IdP's
`revocation_endpoint` (RFC 7009) when discovery lists one, then sends the
browser to the IdP's `end_session_endpoint` with `client_id`,
`post_logout_redirect_uri`, and `id_token_hint` when the session still has
an ID token. If discovery lists no end-session endpoint,
sign-out is local only: m8flow clears its own session, and the IdP session
stays active.

## Limitations

- **No tenant or user administration.** The `oidc` provider has no directory
  or admin API at the IdP. The designer's tenant members, groups, and
  invitations pages, and creating tenants, need the Keycloak provider. Manage
  users, roles, and tenant membership at your IdP instead. The
  `capabilities` field of `GET /v1.0/m8flow/session` reports every admin
  capability as `false`.
- **Tenant switching is by cookie only.** m8flow doesn't ask the IdP for a
  new token when a user switches tenant; the `m8flow_selected_tenant` cookie
  decides. The user's token must still name that tenant for the user's roles
  to apply there.
- **Super-admin comes only from a platform issuer.** Without
  `M8FLOW_OIDC_PLATFORM_ISSUER` (or an issuer with `trust_domain`
  `platform`), nobody is a platform administrator.
- **Google needs `userinfo` validation.** Google access tokens are opaque,
  and Google offers no RFC 7662 introspection endpoint. Use
  `M8FLOW_OIDC_TOKEN_VALIDATION=userinfo` with Google's token-info endpoint;
  see [Opaque access tokens](#opaque-access-tokens).
- **Tenants must exist, or be provisioned from tokens.** A tenant the token
  names must already exist in m8flow unless `M8FLOW_OIDC_PROVISION_TENANTS`
  is on.
- **Large tokens.** Tokens are kept in browser cookies, and browsers drop
  cookies over about 4 KB. Entra ID tokens that list many groups can exceed
  that: use app roles instead of group claims.

## Troubleshoot

Most sign-in failures show up as `401` responses from the backend. Check the
backend log for the reason, then match it below.

| Log message | Cause | Fix |
|---|---|---|
| `Token audience does not match the configured client` | The access token's `aud` isn't in `M8FLOW_OIDC_AUDIENCES` (default: the client ID), or the token is an ID token. | Request an API audience at sign-in (Auth0 `audience` parameter, Entra API scope, Okta custom authorization server) and list its value in `M8FLOW_OIDC_AUDIENCES`. |
| `Token signature verification failed` | The token isn't signed by a key m8flow trusts. With Entra, this usually means the token was issued for Microsoft Graph. | Add your API scope to `M8FLOW_OIDC_SCOPES`. |
| `OpenID discovery issuer ... does not match configured ...` | `M8FLOW_OIDC_ISSUER` differs from the discovery document's `issuer`, often by a trailing slash, or by an Entra `sts.windows.net` issuer where the `login.microsoftonline.com/<directory-id>/v2.0` issuer is expected. | Copy `issuer` from the discovery document exactly. |
| `Token issuer is not a configured OIDC issuer` | The token's `iss` matches no configured issuer, or a template issuer's tenant ID isn't on `M8FLOW_OIDC_ALLOWED_TENANTS`. | Compare the token's `iss` with your settings; add the tenant ID to the allow-list. |
| `Unsupported token algorithm ...` | The token is signed with an algorithm that isn't accepted. | Set `M8FLOW_OIDC_ALGORITHMS` to the IdP's algorithm, if it's one of the allowed values. |
| `Token signing key was not found in JWKS` | No key matches the token's `kid`, or the matching key is marked for encryption. | Check the IdP's signing-key configuration. |
| `OIDC authorization-code exchange failed` | The token endpoint refused the client authentication or the redirect URI. | Set `M8FLOW_OIDC_CLIENT_AUTH` to the method registered for the client, and check the registered redirect URI. |
| `No supported client authentication method for issuer ...` | Discovery lists only methods m8flow can't use with the current settings. | Set `M8FLOW_OIDC_CLIENT_AUTH`, and for `private_key_jwt` set `M8FLOW_OIDC_PRIVATE_KEY_PATH`. |
| `Token is malformed` | An opaque token arrived and no issuer uses introspection. | Set `M8FLOW_OIDC_TOKEN_VALIDATION=introspection`, or configure the IdP to issue JWT access tokens. |
| `ID token nonce does not match the login attempt` | The ID token returned at sign-in wasn't issued for this attempt. | Make sure the IdP echoes the `nonce` from the authorization request into the ID token. |
| `Authorization response issuer does not match the login attempt` | The callback's `iss` names a different issuer from the one the sign-in started at. | Check that several issuers don't share one redirect URI with crossed configurations. |
| `invalid_state` (HTTP 400) | The callback's `state` wasn't signed by this backend, or the attempt's cookie was missing twice. | Make sure every backend replica has the same `FLASK_SESSION_SECRET_KEY`, and that the browser accepts cookies for the backend's origin. |
| `Token has expired` | The token is past `exp` plus the leeway. | Check that the backend host's clock is in sync. |

For more general sign-in problems, see
[Troubleshoot m8flow](troubleshoot.md).

## Related pages

- [Auth provider overview](../auth-provider/README.md)
- [Identity provider prerequisites](../auth-provider/prerequisites.md)
- [Configuration](../reference/configuration.md#keycloak-and-sign-in)
- [Roles and permissions](../reference/roles-and-permissions.md)
