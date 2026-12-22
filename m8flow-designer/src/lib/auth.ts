/**
 * Login for m8flow-designer is backend-mediated: the browser is sent to the
 * host backend's `/v1.0/login` route, which redirects to the identity
 * provider's hosted login page (Keycloak, Auth0, or another OIDC IdP — never a
 * frontend React component). The IdP then redirects to the backend's
 * `/v1.0/login_return`, which exchanges the code for tokens and sets
 * non-httpOnly `access_token` / `id_token` cookies on this shared host before
 * finally redirecting back here.
 *
 * Session facts that depend on the IdP's token shape (platform session, the
 * token's active tenant, username) come from the backend's provider-neutral
 * `GET /v1.0/m8flow/session` once it has been fetched (`cacheSessionView`).
 * The Keycloak-shaped JWT heuristics below remain for Keycloak tokens and as a
 * fallback before that view is available.
 *
 * See m8flow_backend/routes/login_controller.py for the backend side.
 */

const BACKEND_BASE_URL: string =
  (import.meta.env.VITE_BACKEND_BASE_URL as string | undefined) ?? 'http://localhost:6840';

function readCookie(name: string): string | null {
  const match = document.cookie
    .split('; ')
    .find((entry) => entry.startsWith(`${name}=`));
  return match ? decodeURIComponent(match.slice(name.length + 1)) : null;
}

function decodeJwtPayload(token: string): Record<string, unknown> | null {
  try {
    const payload = token.split('.')[1];
    const base64 = payload.replace(/-/g, '+').replace(/_/g, '/');
    const padded = base64.padEnd(base64.length + ((4 - (base64.length % 4)) % 4), '=');
    return JSON.parse(atob(padded)) as Record<string, unknown>;
  } catch {
    return null;
  }
}

function tokenIsExpired(decoded: Record<string, unknown> | null): boolean {
  const exp = decoded?.exp;
  if (typeof exp !== 'number') {
    return false;
  }
  return exp * 1000 <= Date.now();
}

export function getAccessToken(): string | null {
  return readCookie('access_token');
}

export function isLoggedIn(): boolean {
  const token = getAccessToken();
  if (!token) {
    return false;
  }
  return !tokenIsExpired(decodeJwtPayload(token));
}

/** Provider-neutral session view (`GET /v1.0/m8flow/session`). */
export type SessionView = {
  subject: string | null;
  username: string | null;
  email: string | null;
  trust_domain: string | null;
  is_platform_session: boolean;
  /** The verified token grants super-admin; `null` when the backend predates the field. */
  is_super_admin: boolean | null;
  selected_tenant: string | null;
  token_active_tenant: { id: string | null; alias: string | null; name: string | null } | null;
  switch_mode: string | null;
  capabilities: Record<string, boolean>;
};

/** Public pre-login auth configuration (`GET /v1.0/m8flow/auth-config`). */
export type AuthConfig = {
  provider: string;
  platform_login: boolean;
  /** The IdP's own sign-in page links to the platform-admin sign-in. */
  platform_login_on_idp_page?: boolean;
};

const SESSION_VIEW_STORAGE_KEY = 'm8flow_session_view';
const AUTH_CONFIG_STORAGE_KEY = 'm8flow_auth_config';

/** A short, non-secret fingerprint tying a cached session view to one access token. */
function tokenFingerprint(token: string): string {
  return token.slice(-24);
}

/** Remember the session view for the current access token (sessionStorage). */
export function cacheSessionView(view: SessionView): void {
  const token = getAccessToken();
  if (!token) {
    return;
  }
  try {
    sessionStorage.setItem(
      SESSION_VIEW_STORAGE_KEY,
      JSON.stringify({ token: tokenFingerprint(token), view }),
    );
  } catch {
    // sessionStorage unavailable: callers fall back to the JWT heuristics.
  }
}

/** The cached session view, only if it belongs to the current access token. */
export function getCachedSessionView(): SessionView | null {
  const token = getAccessToken();
  if (!token) {
    return null;
  }
  try {
    const raw = sessionStorage.getItem(SESSION_VIEW_STORAGE_KEY);
    if (!raw) {
      return null;
    }
    const parsed = JSON.parse(raw) as { token?: unknown; view?: unknown };
    if (parsed.token !== tokenFingerprint(token) || !parsed.view || typeof parsed.view !== 'object') {
      return null;
    }
    return parsed.view as SessionView;
  } catch {
    return null;
  }
}

export function cacheAuthConfig(config: AuthConfig): void {
  try {
    localStorage.setItem(AUTH_CONFIG_STORAGE_KEY, JSON.stringify(config));
  } catch {
    // localStorage unavailable: the logged-out page keeps its default redirect.
  }
}

/** Last-known auth configuration (kept across logout so the logged-out page can use it). */
export function getCachedAuthConfig(): AuthConfig | null {
  try {
    const raw = localStorage.getItem(AUTH_CONFIG_STORAGE_KEY);
    if (!raw) {
      return null;
    }
    const parsed = JSON.parse(raw) as Record<string, unknown>;
    if (typeof parsed.provider !== 'string') {
      return null;
    }
    return {
      provider: parsed.provider,
      platform_login: parsed.platform_login === true,
      platform_login_on_idp_page: parsed.platform_login_on_idp_page === true,
    };
  } catch {
    return null;
  }
}

/**
 * Whether the logged-out page should offer a designer-owned "Platform admin
 * sign in" entry. Keycloak's own login theme renders that link, and so does
 * an IdP page the backend reports as linking to it (Auth0 with the bootstrap's
 * page template), so it is only offered for other providers that report a
 * platform issuer.
 */
export function offersDesignerPlatformLogin(config: AuthConfig | null = getCachedAuthConfig()): boolean {
  return Boolean(
    config && config.provider !== 'keycloak' && config.platform_login && !config.platform_login_on_idp_page,
  );
}

export function getCurrentUser(): { username: string | null; email: string | null } | null {
  const token = readCookie('id_token') ?? getAccessToken();
  if (!token) {
    return null;
  }
  const decoded = decodeJwtPayload(token);
  if (!decoded) {
    return null;
  }
  const view = getCachedSessionView();
  return {
    username:
      typeof decoded.preferred_username === 'string'
        ? decoded.preferred_username
        : view?.username ?? null,
    email: typeof decoded.email === 'string' ? decoded.email : view?.email ?? null,
  };
}

const SUPER_ADMIN_ROLE = 'super-admin';

function groupIndicatesSuperAdmin(group: string): boolean {
  const normalized = group.replace(/^\/+|\/+$/g, '').split('/').pop();
  return (
    normalized === SUPER_ADMIN_ROLE ||
    (normalized?.endsWith(`:${SUPER_ADMIN_ROLE}`) ?? false)
  );
}

function tokenIndicatesSuperAdmin(decoded: Record<string, unknown>): boolean {
  const roles = decoded.roles;
  if (Array.isArray(roles) && roles.includes(SUPER_ADMIN_ROLE)) {
    return true;
  }

  const groups = decoded.groups;
  if (Array.isArray(groups)) {
    for (const group of groups) {
      if (typeof group === 'string' && groupIndicatesSuperAdmin(group)) {
        return true;
      }
    }
  }

  const realmAccess = decoded.realm_access;
  if (realmAccess && typeof realmAccess === 'object') {
    const realmRoles = (realmAccess as Record<string, unknown>).roles;
    if (Array.isArray(realmRoles) && realmRoles.includes(SUPER_ADMIN_ROLE)) {
      return true;
    }
  }

  return false;
}

/** Keycloak access tokens always carry `realm_access`; other IdPs' don't. */
function tokenHasKeycloakRoleClaims(decoded: Record<string, unknown> | null): boolean {
  return Boolean(decoded && decoded.realm_access && typeof decoded.realm_access === 'object');
}

/**
 * Client-side super-admin hint (ticket 02); backend RBAC stays the final
 * enforcement. Keycloak tokens: the JWT heuristic, exactly as before (prefer
 * access_token, where Keycloak puts M8Flow roles in a top-level `roles`
 * claim, fall back to id_token). Other IdPs (no Keycloak role claims): the
 * backend's session view: `is_super_admin` (granted only through a platform
 * issuer), falling back to `is_platform_session` from an older backend.
 */
export function isSuperAdmin(): boolean {
  const accessToken = getAccessToken();
  const decodedAccess = accessToken ? decodeJwtPayload(accessToken) : null;
  for (const decoded of [decodedAccess, decodeIdToken()]) {
    if (decoded && tokenIndicatesSuperAdmin(decoded)) {
      return true;
    }
  }
  if (decodedAccess && !tokenHasKeycloakRoleClaims(decodedAccess)) {
    const view = getCachedSessionView();
    return (view?.is_super_admin ?? view?.is_platform_session) === true;
  }
  return false;
}

/**
 * True when `isSuperAdmin()` can only be answered by the session view and it
 * has not been fetched for the current token yet. Always false for Keycloak
 * tokens, whose JWT heuristic stays authoritative.
 */
export function needsSessionViewForSuperAdmin(): boolean {
  const accessToken = getAccessToken();
  const decoded = accessToken ? decodeJwtPayload(accessToken) : null;
  return Boolean(decoded && !tokenHasKeycloakRoleClaims(decoded) && getCachedSessionView() === null);
}

function decodeIdToken(): Record<string, unknown> | null {
  const token = readCookie('id_token');
  return token ? decodeJwtPayload(token) : null;
}

export const MASTER_REALM_IDENTIFIER = 'master';
export const SELECTED_TENANT_COOKIE = 'm8flow_selected_tenant';
export const GLOBAL_ADMIN_LANDING_PATH = '/tenants';

const TENANT_FINALIZATION_REDIRECT_EXEMPT_PATHS = new Set(['/', '/tenant']);

export type OrganizationMembership = {
  alias: string;
  id: string | null;
  name: string | null;
};

export function getSelectedTenantId(): string | null {
  return readCookie(SELECTED_TENANT_COOKIE);
}

/**
 * Prefer the directory/JWT display name for the active tenant cookie.
 * Cookie may be the tenant id; JWT org claims often omit `name`.
 */
export function labelForActiveTenant(
  selected: string | null | undefined,
  memberships: OrganizationMembership[],
): string | null {
  const trimmed = selected?.trim();
  if (!trimmed) {
    return null;
  }
  for (const membership of memberships) {
    if (membership.id === trimmed || membership.alias === trimmed) {
      const name = membership.name?.trim();
      if (name) {
        return name;
      }
      const alias = membership.alias?.trim();
      if (alias) {
        return alias;
      }
    }
  }
  return trimmed;
}

/**
 * Label for the non-super-admin shell badge. Cookie is the active tenant;
 * membership name is display-only. Never reads localStorage.
 */
export function getActiveTenantDisplayLabel(
  extraMemberships: OrganizationMembership[] = [],
): string | null {
  const memberships =
    extraMemberships.length > 0
      ? extraMemberships
      : getOrganizationMemberships();
  return labelForActiveTenant(getSelectedTenantId(), memberships);
}

export function clearSelectedTenantCookie(): void {
  document.cookie = `${SELECTED_TENANT_COOKIE}=; Max-Age=0; Path=/`;
}

export function getAuthenticationIdentifier(): string | null {
  const value = readCookie('authentication_identifier');
  return value && value.trim() ? value.trim() : null;
}

/** Platform (master-realm / platform-issuer) session or super-admin: skip the shared-realm cookie gate. */
export function skipsTenantCookieGate(): boolean {
  return (
    isSuperAdmin() ||
    getAuthenticationIdentifier() === MASTER_REALM_IDENTIFIER ||
    getCachedSessionView()?.is_platform_session === true
  );
}

function membershipsFromPayload(decoded: Record<string, unknown>): OrganizationMembership[] {
  const claim = decoded.organization;
  if (Array.isArray(claim)) {
    return claim.flatMap((item) => {
      if (typeof item === 'string' && item.trim()) {
        return [{ alias: item.trim(), id: null, name: null }];
      }
      if (item && typeof item === 'object' && !Array.isArray(item)) {
        const record = item as Record<string, unknown>;
        const alias = typeof record.alias === 'string' ? record.alias.trim() : '';
        if (!alias) {
          return [];
        }
        return [
          {
            alias,
            id: typeof record.id === 'string' && record.id.trim() ? record.id.trim() : null,
            name: typeof record.name === 'string' && record.name.trim() ? record.name.trim() : null,
          },
        ];
      }
      return [];
    });
  }
  if (!claim || typeof claim !== 'object') {
    return [];
  }
  return Object.entries(claim).flatMap(([alias, details]) => {
    const trimmedAlias = alias.trim();
    if (!trimmedAlias) {
      return [];
    }
    if (!details || typeof details !== 'object' || Array.isArray(details)) {
      return [{ alias: trimmedAlias, id: null, name: null }];
    }
    const record = details as Record<string, unknown>;
    return [
      {
        alias: trimmedAlias,
        id: typeof record.id === 'string' && record.id.trim() ? record.id.trim() : null,
        name: typeof record.name === 'string' && record.name.trim() ? record.name.trim() : null,
      },
    ];
  });
}

/**
 * Organizations the current token names: Keycloak's `organization` claim, or
 * else the session view's `token_active_tenant` (any provider). Names may be
 * missing; load the full list and display names from
 * GET /v1.0/m8flow/organization-memberships when needed.
 */
export function getOrganizationMemberships(): OrganizationMembership[] {
  for (const token of [readCookie('id_token'), getAccessToken()]) {
    const decoded = token ? decodeJwtPayload(token) : null;
    if (!decoded) {
      continue;
    }
    const memberships = membershipsFromPayload(decoded);
    if (memberships.length > 0) {
      return memberships;
    }
  }
  const active = getCachedSessionView()?.token_active_tenant;
  const alias = active?.alias?.trim() || active?.id?.trim();
  if (alias) {
    return [{ alias, id: active?.id?.trim() || null, name: active?.name?.trim() || null }];
  }
  return [];
}

export function isTenantSelectionExemptPath(pathname: string): boolean {
  return pathname === '/accept-invitation' || pathname.startsWith('/accept-invitation/');
}

/**
 * Whether the designer should show the landing / tenant-selection page.
 * `localStorage` is never treated as finalization; only `m8flow_selected_tenant`.
 */
export function shouldShowTenantSelectionGate(pathname: string): boolean {
  if (isTenantSelectionExemptPath(pathname)) {
    return false;
  }
  if (!isLoggedIn()) {
    return true;
  }
  if (skipsTenantCookieGate()) {
    return false;
  }
  if (pathname === '/tenant') {
    return true;
  }
  return !getSelectedTenantId();
}

export function tenantFinalizationRedirectUrl(): string {
  const pathname = window.location.pathname || '/';
  if (TENANT_FINALIZATION_REDIRECT_EXEMPT_PATHS.has(pathname)) {
    return `${window.location.origin}/`;
  }
  return `${window.location.origin}${pathname}${window.location.search || ''}`;
}

const POST_LOGOUT_PROMPT_KEY = 'm8flow_post_logout_prompt';
const LAST_AUTH_REALM_KEY = 'm8flow_last_auth_realm';

function consumePostLogoutPrompt(): boolean {
  try {
    if (sessionStorage.getItem(POST_LOGOUT_PROMPT_KEY) !== '1') {
      return false;
    }
    sessionStorage.removeItem(POST_LOGOUT_PROMPT_KEY);
    return true;
  } catch {
    return false;
  }
}

/** Realm used for the previous session (set on logout so we resume the same Keycloak realm). */
export function getLastAuthRealm(): string | null {
  try {
    const value = sessionStorage.getItem(LAST_AUTH_REALM_KEY);
    return value && value.trim() ? value.trim() : null;
  } catch {
    return null;
  }
}

export function login(options?: {
  authenticationIdentifier?: string;
  /** Force the IdP to show the credential form (no silent SSO). */
  promptLogin?: boolean;
  tenant?: string;
  tenantFinalization?: boolean;
  redirectUrl?: string;
}): void {
  const redirectUrl = options?.redirectUrl ?? window.location.href;
  const params = new URLSearchParams({
    redirect_url: redirectUrl,
  });
  const fromQuery = new URLSearchParams(window.location.search).get(
    'authentication_identifier',
  );
  const identifier = options?.authenticationIdentifier || fromQuery;
  if (identifier) {
    params.set('authentication_identifier', identifier);
  }
  if (options?.tenant) {
    params.set('tenant', options.tenant);
  }
  if (options?.tenantFinalization) {
    params.set('tenant_finalization', '1');
  }
  // Always evaluate the post-logout flag (do not short-circuit) so it is cleared.
  const fromLogout = consumePostLogoutPrompt();
  if (!options?.tenantFinalization && (options?.promptLogin || fromLogout)) {
    params.set('prompt', 'login');
  }
  window.location.href = `${BACKEND_BASE_URL}/v1.0/login?${params.toString()}`;
}

/**
 * Platform admin login: Keycloak's master realm, or the provider's platform
 * issuer (key `master` by default). Lands on the tenant registry.
 */
export function loginAsPlatformAdmin(options?: {
  promptLogin?: boolean;
  redirectUrl?: string;
}): void {
  login({
    authenticationIdentifier: MASTER_REALM_IDENTIFIER,
    promptLogin: options?.promptLogin,
    redirectUrl:
      options?.redirectUrl ?? `${window.location.origin}${GLOBAL_ADMIN_LANDING_PATH}`,
  });
}

/**
 * Backend hop that sets `m8flow_selected_tenant` for one organization. Works
 * for every switch mode: for `remint` the backend re-mints the token in place;
 * for `reauthorize` it redirects to the IdP (silently, with a live IdP
 * session) and back to `redirect_url`; for `cookie_only` only the cookie
 * changes. The designer just navigates and lets the page reload.
 */
export function finalizeTenantLogin(organization: OrganizationMembership): void {
  login({
    authenticationIdentifier: getAuthenticationIdentifier() || undefined,
    tenant: organization.alias,
    tenantFinalization: true,
    redirectUrl: tenantFinalizationRedirectUrl(),
  });
}

/**
 * After logout / cold visit: resume the same issuer as the last session when
 * known (so platform admins return to master), and always force the IdP's
 * credential form so a leftover SSO cookie cannot skip the password prompt.
 */
export function resumeLoginAfterLogout(): void {
  const lastRealm = getLastAuthRealm();
  if (lastRealm === 'master') {
    loginAsPlatformAdmin({ promptLogin: true });
    return;
  }
  login({
    authenticationIdentifier: lastRealm || undefined,
    promptLogin: true,
  });
}

export function logout(): void {
  const idToken = readCookie('id_token') ?? '';
  const authId = readCookie('authentication_identifier') ?? '';
  try {
    sessionStorage.setItem(POST_LOGOUT_PROMPT_KEY, '1');
    if (authId) {
      sessionStorage.setItem(LAST_AUTH_REALM_KEY, authId);
    }
  } catch {
    // sessionStorage may be unavailable; logout still proceeds.
  }
  // Trailing slash so Keycloak's registered `http://localhost:6853/*`
  // post-logout URI matches (bare origin often fails "Invalid redirect uri").
  const redirectUrl = `${window.location.origin}/`;
  const params = new URLSearchParams({
    redirect_url: redirectUrl,
    id_token: idToken,
  });
  if (authId) {
    params.set('authentication_identifier', authId);
  }
  window.location.href = `${BACKEND_BASE_URL}/v1.0/logout?${params.toString()}`;
}
