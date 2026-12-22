/**
 * m8flow post-login Action for Auth0.
 *
 * Adds two namespaced claims to the access token (and the user claim to the
 * ID token) so m8flow's `auth0` provider can map a user without calling the
 * Management API on each request:
 *
 * - `https://m8flow.io/user`: { username, email, email_verified }.
 * - `https://m8flow.io/claims`: the m8flow claim contract v1. For a sign-in
 *   through an organization it names that organization as the active tenant,
 *   with the user's m8flow groups there. Groups are Auth0 roles named
 *   `<organization name>/<group>`; the prefix is stripped.
 *
 * Roles are not set here: Auth0 puts the permissions (`m8flow:<role>`) of
 * the user's roles in the organization into the access token's
 * `permissions` claim when the API has RBAC and "Add Permissions in the
 * Access Token" on.
 *
 * Deploy it with `m8flow-backend/bin/auth0-bootstrap.py`, which binds it to
 * the post-login trigger. Keep NAMESPACE equal to M8FLOW_AUTH0_CLAIM_NAMESPACE.
 */
const NAMESPACE = 'https://m8flow.io';

exports.onExecutePostLogin = async (event, api) => {
  const user = event.user || {};
  const userClaim = {
    // m8flow keeps its own username in app_metadata when Auth0 can't use it
    // as the username (an email address, or longer than the connection allows).
    username: (user.app_metadata && user.app_metadata.m8flow_username) || user.username || user.email || user.user_id,
    email: user.email || null,
    email_verified: user.email_verified === true,
  };
  api.accessToken.setCustomClaim(`${NAMESPACE}/user`, userClaim);
  api.idToken.setCustomClaim(`${NAMESPACE}/user`, userClaim);

  const org = event.organization;
  if (!org) {
    // A sign-in without an organization: the user picks a tenant in m8flow,
    // which then signs in again through that organization.
    api.accessToken.setCustomClaim(`${NAMESPACE}/claims`, { v: 1, tenants: [], tenants_complete: false });
    return;
  }

  const prefix = `${org.name}/`;
  const roleNames = (event.authorization && event.authorization.roles) || [];
  const groups = roleNames
    .filter((name) => typeof name === 'string' && name.startsWith(prefix) && name.length > prefix.length)
    .map((name) => name.slice(prefix.length));

  const metadata = org.metadata || {};
  const tenant = {
    id: metadata.m8flow_tenant_id || org.id,
    alias: org.name,
    name: org.display_name || org.name,
  };
  api.accessToken.setCustomClaim(`${NAMESPACE}/claims`, {
    v: 1,
    active_tenant: tenant,
    tenants: [{ tenant, roles: [], groups: groups.slice(0, 50), roles_complete: false }],
    tenants_complete: false,
  });
};
