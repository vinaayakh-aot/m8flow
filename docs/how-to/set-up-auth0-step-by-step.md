# Set up Auth0 step by step

This guide walks you through every setting m8flow needs in Auth0, from two
empty tenants to a signed-in test user. For how the integration works and for
the full list of variables, see [Sign in with Auth0](use-auth0.md).

You configure two Auth0 tenants:

| Auth0 tenant | Who signs in there | Called here |
|---|---|---|
| Main | Everyone who works inside an m8flow tenant | `<main-domain>` |
| Platform | Platform administrators, who create m8flow tenants | `<ops-domain>` |

A script configures the API, web application, database connection, and login
Action. You do the rest in the [Auth0 dashboard](https://manage.auth0.com/).
Auth0 changes its dashboard from time to time, so a label might differ slightly.

## Before you begin

- **Use new tenants for testing.** The script changes the tenant's default
  database connection and adds an Action to every sign-in.
- **Check your Auth0 plan.** [Auth0's pricing page](https://auth0.com/pricing)
  lists one tenant and five organizations on the Free plan, and lists role
  management as not included. m8flow needs roles. If your account can't create
  a second tenant or a role, use a trial or a paid plan.
- **Set up the backend's Python environment.** See
  [Run the backend and designer from source](run-from-source.md).

## Step 1: Create the two tenants

Do this once for each tenant:

1. In the dashboard, select the tenant name, then **Create Tenant**.
2. Enter a **Tenant Domain**, for example `m8flow-dev` or `m8flow-dev-ops`.
   You can't change it later.
3. Select a **Region**, then **Create**.
4. Go to **Settings > General**. Under **Assign Environment Tag**, choose
   **Development** and save.

## Step 2: Create the management application

m8flow uses a machine-to-machine (M2M) application to call the Auth0
Management API. Do this **in both tenants**:

1. Go to **Applications > Applications** and select **Create Application**.
2. Name it `m8flow-management`, select **Machine to Machine Applications**,
   then **Create**.
3. Select **Auth0 Management API**.
4. Select these permissions, then **Authorize**:

   | Area | Permissions |
   |---|---|
   | APIs | `read:resource_servers` `create:resource_servers` `update:resource_servers` |
   | Applications | `read:clients` `create:clients` `update:clients` `read:client_keys` |
   | Connections | `read:connections` `create:connections` `update:connections` `read:connections_options` `update:connections_options` |
   | Actions | `read:actions` `create:actions` `update:actions` |
   | Organizations | `read:organizations` `create:organizations` `update:organizations` `delete:organizations` `create:organization_connections` |
   | Organization members | `read:organization_members` `create:organization_members` `delete:organization_members` |
   | Organization member roles | `read:organization_member_roles` `create:organization_member_roles` `delete:organization_member_roles` |
   | Roles | `read:roles` `create:roles` `update:roles` `delete:roles` |
   | Users | `read:users` `create:users` `delete:users` |

   In the platform tenant, the first four rows are enough.

5. Open the application's **Settings**. Note the **Client ID** and **Client
   Secret**, and the full domain, for example `m8flow-dev.us.auth0.com`.

Treat the client secret as a password. Don't commit it or paste it into chat.

## Step 3: Run the setup script on the main tenant

From `m8flow-backend`, in bash or zsh, enter the **main** tenant's M2M
credentials. The secret isn't shown as you type:

```bash
read -r M8FLOW_AUTH0_MGMT_CLIENT_ID
read -rs M8FLOW_AUTH0_MGMT_CLIENT_SECRET
export M8FLOW_AUTH0_MGMT_CLIENT_ID M8FLOW_AUTH0_MGMT_CLIENT_SECRET
```

Then run the script:

```bash
.venv/bin/python bin/auth0_bootstrap.py \
    --domain <main-domain> \
    --api-identifier https://api.m8flow.local \
    --backend-url http://localhost:6840 \
    --designer-url http://localhost:6853
```

The API identifier is only a name. It doesn't need to be a working URL, but it
must be the same for both tenants.

The script prints a block of variables, including the new web application's
client secret. Keep it for step 6. You can rerun the script safely.

## Step 4: Run the setup script on the platform tenant

Repeat step 3 with the **platform** tenant's M2M credentials and
`--domain <ops-domain>`. Keep every other option the same.

From this output, you need only `M8FLOW_OIDC_CLIENT_ID` and
`M8FLOW_OIDC_CLIENT_SECRET`. Label them as the platform values.

## Step 5: Check what the script configured

Check these settings in both tenants. Change a setting only if it differs.

### API

Go to **Applications > APIs > m8flow**.

| Setting | Expected value |
|---|---|
| Identifier | `https://api.m8flow.local` |
| Enable RBAC | On |
| Add Permissions in the Access Token | On |
| Offline access (refresh tokens) | Allowed |
| Permissions | `m8flow:` followed by `tenant-admin`, `editor`, `integrator`, `reviewer`, `submitter`, `viewer`, and `super-admin` |

### Web application

Go to **Applications > Applications > m8flow**.

| Setting | Expected value |
|---|---|
| Application type | Regular Web Application |
| Allowed Callback URLs | `http://localhost:6840/v1.0/login_return` |
| Allowed Logout URLs | `http://localhost:6853/` |
| Grant types | Authorization Code and Refresh Token |
| Authentication method | Client Secret (Post) |
| Refresh token rotation | On |
| **Advanced > OAuth > Non-Verifiable Callback URI End-User Confirmation** | Off when the backend URL is `localhost`; on for a real domain |
| **Login Experience > Type of Users** | **Both** |
| **Login Experience > Login Flow** | **No Prompt** |

With a `localhost` callback, Auth0 otherwise asks every user to confirm the
app on each sign-in. The script turns that prompt off only for loopback
backend URLs; keep it on in production.

**Both** matters: m8flow first signs users in without an organization, then
again with the one they pick.

### Database connection

Go to **Authentication > Database > Username-Password-Authentication**.

- The `m8flow` application is enabled for this connection.
- Username is required. Depending on your tenant, this is **Requires
  Username** or the **Username** entry on the **Attributes** tab.

Let the script set this before you change the **Attributes** tab yourself.

### Login Action

Go to **Actions > Flows > Login**. `m8flow-post-login` must be in the flow.
In **Actions > Library**, it must be deployed.

## Step 6: Configure m8flow

Save a copy of your current `.env` outside the repository so that you can go
back to it. For testing, also use a separate m8flow database: tenants and
users from another identity provider don't carry over.

Add these values to `.env`:

```bash
M8FLOW_AUTH_PROVIDER=auth0

# Main tenant: values printed in step 3
M8FLOW_OIDC_ISSUER=https://<main-domain>/
M8FLOW_OIDC_CLIENT_ID=<main-client-id>
M8FLOW_OIDC_CLIENT_SECRET=<main-client-secret>
M8FLOW_OIDC_AUDIENCES=https://api.m8flow.local
M8FLOW_OIDC_AUTHORIZE_PARAMS=audience=https://api.m8flow.local

# Main tenant: M2M application from step 2
M8FLOW_AUTH0_DOMAIN=<main-domain>
M8FLOW_AUTH0_MGMT_CLIENT_ID=<main-mgmt-client-id>
M8FLOW_AUTH0_MGMT_CLIENT_SECRET=<main-mgmt-client-secret>

# Platform tenant: values printed in step 4
M8FLOW_OIDC_PLATFORM_ISSUER=https://<ops-domain>/
M8FLOW_OIDC_PLATFORM_CLIENT_ID=<ops-client-id>
M8FLOW_OIDC_PLATFORM_CLIENT_SECRET=<ops-client-secret>
M8FLOW_OIDC_PLATFORM_AUTHORIZE_PARAMS=audience=https://api.m8flow.local

M8FLOW_AUTH_MEMBERSHIP_CACHE_TTL_SECONDS=30
```

Check three details:

- Both issuer URLs end with `/`.
- `M8FLOW_OIDC_PLATFORM_AUTHORIZE_PARAMS` is set. It isn't filled in for you,
  and platform sign-in fails without it.
- The platform tenant's M2M credentials aren't here. Only the script uses them.

Recreate the backend, Celery worker, and Celery beat so that they read the new
values. With Docker Compose, `restart` doesn't reload `.env`; use
`up -d --force-recreate`.

## Step 7: Create a platform administrator

In the **platform** tenant:

1. Go to **User Management > Users** and create a user in
   `Username-Password-Authentication`, with an email, a username, and a
   password.
2. Go to **User Management > Roles**, select **Create Role**, and name it
   `m8flow-super-admin`.
3. In the role's permissions, add `m8flow:super-admin` from the **m8flow** API.
4. Open the user, go to **Roles**, and assign the role.

Usernames have a default limit of 15 characters and can't be email addresses.

## Step 8: Create two m8flow tenants

1. Open `http://localhost:6853` and select **Platform admin sign in**.
2. Sign in as the platform administrator.
3. In the tenant registry, create two tenants, for example `acme` and `globex`.

In the **main** Auth0 tenant, check the result:

- **Organizations** lists `acme` and `globex`.
- **User Management > Roles** lists `acme/Administrators`, `acme/Designers`,
  `acme/Support`, `acme/Approvers`, `acme/Submitters`, and `acme/Viewers`, and
  the same for `globex`.

Create tenants in m8flow, not in the Auth0 dashboard. m8flow also creates the
roles and links the organization to its own tenant record.

## Step 9: Create test users

### Seed the default tenant and users

The seed script creates the same defaults as a new Keycloak setup: the
`m8flow` tenant with the default groups, and the users `admin`, `editor`,
`integrator`, `reviewer`, `submitter`, and `viewer`, each in the group of
their role. It works through m8flow's auth provider, so the same script works
for Keycloak, Auth0, and any provider with directory administration. You can
run it again safely: it only adds what's missing.

1. Require usernames on the database connection first (step 5). Without them,
   Auth0 refuses to create the users.
2. Set the connection's password policy to **None**: go to **Authentication >
   Database > Username-Password-Authentication**, open the password settings,
   and choose **None**. As with Keycloak, each user's password is then their
   user name, for example `editor`/`editor`. Do this only on a local or test
   tenant.

   To keep a stronger policy, add one password for all new users to `.env`
   instead:

   ```bash
   M8FLOW_SEED_PASSWORD=<password>
   ```

3. From `m8flow-backend`, with the variables from step 6 set, run:

   ```bash
   .venv/bin/python bin/seed_identity.py
   ```

Existing users keep their password. The emails are `<user>@example.com`.

### Create users by hand

To create other users, in the **main** tenant:

1. Under **User Management > Users**, create `editor1` and `reviewer1` in
   `Username-Password-Authentication`.
2. Open **Organizations > acme > Members** and add both users.
3. Select each member and assign a role **from this page**:

   | User | Organization | Role |
   |---|---|---|
   | `editor1` | `acme` | `acme/Designers` |
   | `reviewer1` | `acme` | `acme/Approvers` |
   | `editor1` | `globex` | `globex/Designers` |

4. Add `editor1` to `globex` in the same way.

Assign these roles inside the organization. A role assigned on the user's own
page doesn't apply to the organization, so m8flow won't see it.

## Step 10: Check the sign-in

1. In a private browser window, open the designer and sign in as `editor1`.
2. Pick `acme`. The browser goes to Auth0 and back, normally without a form.
3. Open `http://localhost:6840/v1.0/m8flow/session`. Check that `switch_mode`
   is `reauthorize` and that `alias` in `token_active_tenant` is `acme`.
4. Check that the home page and **Tasks** load.
5. Switch to `globex` and repeat steps 3 and 4.
6. Sign out, then sign in as `reviewer1`. Only `acme` must be available.

## Troubleshoot

| Symptom | Check |
|---|---|
| The script reports a 403 or a missing scope | The M2M application's Management API permissions (step 2). |
| The script fails on the database connection | Whether **Attributes** were already customized on the connection. Use a new connection name with `--connection`, and set `M8FLOW_AUTH0_CONNECTION` to it. |
| Auth0 shows a callback URL mismatch | **Allowed Callback URLs** matches the backend URL exactly, including the port. |
| Platform sign-in fails, or the administrator has no access | `M8FLOW_OIDC_PLATFORM_AUTHORIZE_PARAMS` is set, and the user has `m8flow:super-admin` in the platform tenant. |
| The user can pick a tenant but has no access in it | The role was assigned inside the organization, and the API adds permissions to the access token. |
| Sign-in fails after the password is accepted | **Monitoring > Logs** in Auth0, then the backend log. |

For more symptoms, see [Sign in with Auth0](use-auth0.md#troubleshoot).
