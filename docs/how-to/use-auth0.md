# Sign in with Auth0

Use Auth0 as m8flow's identity provider (IdP), with Auth0 Organizations as
m8flow tenants. m8flow selects this setup with `M8FLOW_AUTH_PROVIDER=auth0`.

Unlike the generic `oidc` provider, the `auth0` provider uses the Auth0
Management API. The designer's tenant members, groups, and invitations pages
work, tenants can be created from the designer, and users can switch between
organizations.

## How m8flow maps onto Auth0

| m8flow | Auth0 |
|---|---|
| Tenant | Organization. The organization **name** is the tenant slug, the **display name** is the tenant name, and the metadata key `m8flow_tenant_id` holds the m8flow tenant ID. |
| Group in a tenant, for example `Designers` | Role named `<tenant-slug>/<group>`, for example `acme/Designers`, assigned to the user in that organization. |
| The roles a group grants | The role's permissions on the m8flow API: `m8flow:tenant-admin`, `m8flow:editor`, `m8flow:integrator`, `m8flow:reviewer`, `m8flow:submitter`, `m8flow:viewer`. |
| Tenant member | Organization member. |
| Username | The Auth0 `username` of a database connection with **Requires Username** (otherwise the email). |
| Platform administrator | A user of a second Auth0 tenant, configured as the platform issuer, with the `m8flow:super-admin` permission. |

Every new tenant gets the default groups `Administrators`, `Designers`,
`Support`, `Approvers`, `Submitters`, and `Viewers`, with the same roles as
under Keycloak. See [Roles and permissions](../reference/roles-and-permissions.md).

## Prerequisites

You need the following:

- An Auth0 tenant. Organizations are available on every Auth0 plan.
- A machine-to-machine application in that tenant, authorized for the
  **Auth0 Management API**, with the scopes listed in
  `m8flow-backend/src/m8flow_backend/integrations/auth/auth0/bootstrap.py`.
  The backend and the bootstrap script use it.
- The m8flow backend's Python environment, from
  [Run the backend and designer from source](run-from-source.md) or the
  backend container.

## Set up the Auth0 tenant

For a full walkthrough of the Auth0 dashboard, including test users, see
[Set up Auth0 step by step](set-up-auth0-step-by-step.md).

The bootstrap script creates the m8flow API, the web application, the
database connection, and the post-login Action. You can run it again safely:
it updates what already exists.

To set up the tenant, follow these steps:

1. From `m8flow-backend`, run the bootstrap script with the machine-to-machine
   application's credentials:

   ```bash
   M8FLOW_AUTH0_MGMT_CLIENT_ID=<mgmt-client-id> \
   M8FLOW_AUTH0_MGMT_CLIENT_SECRET=<mgmt-client-secret> \
   .venv/bin/python bin/auth0_bootstrap.py \
       --domain <your-tenant>.auth0.com \
       --api-identifier https://api.m8flow.example \
       --backend-url http://localhost:6840 \
       --designer-url http://localhost:6853
   ```

   Replace the following:

   - `<mgmt-client-id>` and `<mgmt-client-secret>`: the machine-to-machine
     application's credentials.
   - `<your-tenant>.auth0.com`: your Auth0 domain.
   - The URLs: where the browser reaches the backend and the designer.

2. Copy the variables the script prints into `.env`, and add the
   machine-to-machine credentials:

   ```bash
   M8FLOW_AUTH_PROVIDER=auth0
   M8FLOW_OIDC_ISSUER=https://<your-tenant>.auth0.com/
   M8FLOW_OIDC_CLIENT_ID=<client-id>
   M8FLOW_OIDC_CLIENT_SECRET=<client-secret>
   M8FLOW_OIDC_AUDIENCES=https://api.m8flow.example
   M8FLOW_AUTH0_MGMT_CLIENT_ID=<mgmt-client-id>
   M8FLOW_AUTH0_MGMT_CLIENT_SECRET=<mgmt-client-secret>
   M8FLOW_AUTH_MEMBERSHIP_CACHE_TTL_SECONDS=30
   ```

3. Restart the backend, the Celery worker, and Celery beat.

## Create tenants and users

Create tenants in the designer, as a platform administrator, from the tenant
registry. m8flow creates the organization and its default groups.

An Auth0 deployment is its own namespace: its users, tenants, and groups live
in Auth0 and aren't shared with a Keycloak deployment.

Add users to a tenant on the designer's tenant members page, or in the Auth0
dashboard. In the dashboard, add the user to the organization, then assign
roles named `<tenant-slug>/<group>` to them there.

## Add platform administrators

m8flow honours `super-admin` only in a platform session, never in a tenant
session. Platform administrators get one in one of two ways:

- **Through a platform organization in the same tenant.** No second tenant to
  run. Platform administrators and tenant users share one Auth0 tenant and
  user directory, so an Auth0 dashboard administrator can make anyone a
  platform administrator.
- **Through a second Auth0 tenant.** Platform administrators live in their
  own tenant with their own issuer, like the Keycloak `master` realm. Choose
  this when platform access must be administered apart from tenant users.

### Through a platform organization in the same tenant

A token Auth0 issues for the platform organization is a platform session. A
token for any other organization never is, whatever roles it carries. The
platform organization is never an m8flow tenant: it is not listed, switched
to, or administered as one.

1. From `m8flow-backend`, after the main set-up, run:

   ```bash
   M8FLOW_AUTH0_MGMT_CLIENT_ID=<mgmt-client-id> \
   M8FLOW_AUTH0_MGMT_CLIENT_SECRET=<mgmt-client-secret> \
   M8FLOW_AUTH0_SUPER_ADMIN_PASSWORD=<password> \
   .venv/bin/python bin/auth0_bootstrap.py --platform-organization \
       --domain <tenant>.auth0.com \
       --super-admin-username super-admin \
       --super-admin-email ops@example.com
   ```

   It creates the organization `m8flow-platform` (pass a name after
   `--platform-organization` to change it), the role `m8flow super-admin`
   with the `m8flow:super-admin` permission, and the user as a member of the
   organization holding that role there. The role is assigned in the
   organization only, never tenant-wide.
2. Add the variable it prints to `.env`:

   ```bash
   M8FLOW_AUTH0_PLATFORM_ORGANIZATION=org_...
   ```

3. Restart the backend.

To add another platform administrator, add the user to the platform
organization in the Auth0 dashboard and assign them the `m8flow super-admin`
role there.

### Through a second Auth0 tenant

To add platform administrators, follow these steps:

1. Create a second Auth0 tenant and a machine-to-machine application in it
   for the Management API, with the same scopes as for the main tenant.
2. From `m8flow-backend`, run the bootstrap script in platform mode with that
   tenant's credentials and the **same** `--api-identifier` as the main
   tenant:

   ```bash
   M8FLOW_AUTH0_MGMT_CLIENT_ID=<ops-mgmt-client-id> \
   M8FLOW_AUTH0_MGMT_CLIENT_SECRET=<ops-mgmt-client-secret> \
   M8FLOW_AUTH0_SUPER_ADMIN_PASSWORD=<password> \
   .venv/bin/python bin/auth0_bootstrap.py --platform \
       --domain <ops-tenant>.auth0.com \
       --api-identifier https://api.m8flow.example \
       --backend-url http://localhost:6840 \
       --designer-url http://localhost:6853 \
       --super-admin-username super-admin \
       --super-admin-email ops@example.com
   ```

   It sets up the API, application, connection, and Action as for the main
   tenant, creates the role `m8flow super-admin` with the
   `m8flow:super-admin` permission, and creates the user with that role. Leave
   out the `--super-admin-*` options to only create the role, then assign it
   to users in the dashboard.
3. Add the `M8FLOW_OIDC_PLATFORM_*` variables it prints to `.env`, next to the
   main tenant's variables:

   ```bash
   M8FLOW_OIDC_PLATFORM_ISSUER=https://<ops-tenant>.auth0.com/
   M8FLOW_OIDC_PLATFORM_CLIENT_ID=<ops-client-id>
   M8FLOW_OIDC_PLATFORM_CLIENT_SECRET=<ops-client-secret>
   ```

   The platform sign-in asks for the same API audience as the main tenant;
   set `M8FLOW_OIDC_PLATFORM_AUTHORIZE_PARAMS` only to override it.
4. Restart the backend.

The designer's sign-in page now shows **Platform admin sign in**. A platform
administrator selects tenants in the designer without signing in to an
organization, so the token keeps `super-admin` in every tenant.

### Link the platform sign-in from Auth0's login page

By default the designer shows **Sign in** and **Platform admin sign in**
before it sends you to Auth0. To put the link on Auth0's login page instead,
as the Keycloak theme does, add `--login-page-platform-link` to the
`--platform-organization` run. It sets Auth0's login page template and prints
`M8FLOW_AUTH0_LOGIN_PAGE_PLATFORM_LINK=true`; add that to `.env` and the
designer goes straight to Auth0.

Auth0 allows login page templates only on a tenant with a
[custom domain](https://auth0.com/docs/customize/custom-domains), and shows
them only on that domain, so `M8FLOW_OIDC_ISSUER` must be the custom domain.
The Management API application also needs the `update:branding` scope.
Without these the script prints a warning and the designer keeps its own
button.

## How sign-in and tenant switching work

1. A user signs in without an organization. The token names no tenant yet.
2. The designer lists the user's organizations, read from the Management API.
3. When the user picks a tenant, the backend sets the `m8flow_selected_tenant`
   cookie and sends the browser back to Auth0 with `organization=<org_id>`.
   While the Auth0 session is alive, this second sign-in needs no form.
4. The new access token is for that organization. It carries the user's
   groups there (from the post-login Action) and their roles (from
   `permissions`), so requests need no Management API call.

Switching tenant repeats step 3.

## Check the setup

To check the setup, follow these steps:

1. Sign in to the designer as a non-administrator, for example a member of
   `Designers`, and pick a tenant.
2. Open `<backend-url>/v1.0/m8flow/session` in the same browser. Check that
   `switch_mode` is `reauthorize` and that `token_active_tenant` is the tenant
   you picked.
3. Check that the designer's home page and **Tasks** page load. They call
   `GET /v1.0/onboarding` and `GET /v1.0/tasks`.
4. Add the user to a second organization, switch to it in the designer, and
   repeat step 3.

## Variables

The `auth0` provider reads every `M8FLOW_OIDC_*` variable of the
[`oidc` provider](configure-an-oidc-identity-provider.md#variables), with
these defaults: claim preset `auth0`, client authentication
`client_secret_post`, scopes `openid email profile offline_access`, and the
sign-in parameter `audience=<first M8FLOW_OIDC_AUDIENCES value>`.

| Variable | Default | Meaning |
|---|---|---|
| `M8FLOW_AUTH0_DOMAIN` | the host of `M8FLOW_OIDC_ISSUER` | The Auth0 domain for the Management API. Set it when the issuer is a custom domain. |
| `M8FLOW_AUTH0_MGMT_CLIENT_ID` | empty | The machine-to-machine application for the Management API. Without it, the provider works from tokens only and has no admin features. |
| `M8FLOW_AUTH0_MGMT_CLIENT_SECRET` | empty | Its client secret. |
| `M8FLOW_AUTH0_CONNECTION` | `Username-Password-Authentication` | The database connection that holds m8flow users. |
| `M8FLOW_AUTH0_API_IDENTIFIER` | the first `M8FLOW_OIDC_AUDIENCES` value | The API that holds the `m8flow:*` permissions. |
| `M8FLOW_AUTH0_CLAIM_NAMESPACE` | `https://m8flow.io` | The namespace of the claims the post-login Action adds. It must match `NAMESPACE` in the Action. |
| `M8FLOW_AUTH0_PLATFORM_ORGANIZATION` | empty | The id (`org_...`) of the organization platform administrators sign in through. See [Through a platform organization in the same tenant](#through-a-platform-organization-in-the-same-tenant). Don't combine it with `M8FLOW_OIDC_PLATFORM_ISSUER`. |
| `M8FLOW_AUTH0_LOGIN_PAGE_PLATFORM_LINK` | `false` | `true` when Auth0's login page links to the platform sign-in, so the designer doesn't show its own button. |

## Sessions and sign-out

- **Access token lifetime.** The bootstrap script sets the m8flow API's access
  token lifetime to 1800 seconds, as Keycloak's default, so a removed member
  or a revoked role stops working within half an hour. Change it with
  `--access-token-lifetime`.
- **Sign-out.** Signing out of m8flow also ends the Auth0 session through
  Auth0's `/oidc/logout` endpoint, whether or not the tenant advertises it in
  discovery. Add each designer URL to the application's **Allowed Logout
  URLs** (the bootstrap script adds `--designer-url`).

## Limitations

- **No Management API, no admin features.** Without
  `M8FLOW_AUTH0_MGMT_CLIENT_ID` and `_SECRET`, the designer hides tenant,
  member, and group administration, and the matching API routes answer
  `501 identity_provider_capability_not_supported`.
- **Passwords stay at the IdP.** Users created by m8flow or by the directory
  sync get a random password and must reset it. Users who accept an
  invitation set their password then; Auth0's password policy for the
  connection applies, and a password it refuses is reported on the accept
  page.
- **Usernames.** Invitations use the invitee's email address as the m8flow
  username. Auth0 refuses email addresses as usernames, so m8flow gives such
  a user a short generated Auth0 username and keeps the m8flow username in
  the user's `app_metadata.m8flow_username`, which the post-login Action
  reads. After upgrading, rerun the bootstrap script to redeploy the Action.
- **Management API rate limits.** The tenant switcher, tenant finalization,
  and admin pages call the Management API. Keep
  `M8FLOW_AUTH_MEMBERSHIP_CACHE_TTL_SECONDS` set in production.
- **Tenant slugs are role prefixes.** Changing a tenant's slug also requires
  renaming its roles. The directory sync does this, but the designer can't
  change slugs.

## Troubleshoot

| Symptom | Cause | Fix |
|---|---|---|
| `Token audience does not match the configured client` | The access token was issued for another API, or isn't a JWT. | Check that `M8FLOW_OIDC_AUDIENCES` is the API identifier, and that `M8FLOW_OIDC_AUTHORIZE_PARAMS` (if set) includes `audience=`. |
| `token_active_tenant` stays `null` after you pick a tenant | Auth0 didn't sign the user in to the organization. | Check that the application's **Organizations** setting allows members ("Both"), and that the user is a member of the organization. |
| The user has a tenant but no roles | The role has no `m8flow:*` permissions, or the API doesn't add permissions to the token. | Rerun the bootstrap script, then check the role's permissions in the dashboard. |
| `Invalid m8flow contract claim` | The Action was edited and emits a malformed claim. | Redeploy the Action with the bootstrap script. |
| Tenant and member pages are missing in the designer | The Management API credentials aren't set. | Set `M8FLOW_AUTH0_MGMT_CLIENT_ID` and `M8FLOW_AUTH0_MGMT_CLIENT_SECRET` and restart the backend. |
| Accepting an invitation fails with `identity_provider_rejected_request` | Auth0 refused the user, for example the password doesn't meet the connection's password policy. | Use a password that meets the policy shown in the error. |
| Sign-in fails and the backend log shows `Unsupported token algorithm 'HS256'` | The application signs ID tokens with its client secret. | Rerun the bootstrap script, or set **Advanced Settings → OAuth → JSON Web Token Signature Algorithm** to RS256. |
| An invited user signs in with a generated username | The post-login Action predates `app_metadata.m8flow_username`. | Rerun the bootstrap script to redeploy the Action. |
| No **Platform admin sign in** on the sign-in page | No platform organization or platform tenant is configured. | Follow [Add platform administrators](#add-platform-administrators). |
| Platform administrator signs in but isn't a super-admin | The user holds `m8flow super-admin` tenant-wide, or not in the platform organization. | Assign the role to the user inside the platform organization. |

## Related pages

- [Configure an OpenID Connect identity provider](configure-an-oidc-identity-provider.md)
- [How the auth provider works](../auth-provider/how-it-works.md)
- [JWT token shape](../auth-provider/jwt-token-shape.md#the-m8flow-claim-contract-v1)
