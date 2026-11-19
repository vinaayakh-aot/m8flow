import { expect, test, type Page, type Request } from '@playwright/test';

import {
  clearDesignerSession,
  cookieValue,
  editorCredentials,
  expectCombinedKeycloakLoginPage,
  logOutFromDesigner,
  SELECTED_TENANT_COOKIE,
  signInAsPlatformAdmin,
  signInAsSharedRealmUser,
  superAdminCredentials,
  useSession,
} from './helpers/auth';
import { seedBaselineOnce } from './seed/seed';

/**
 * AUP-01..06 -- characterization pins for today's login / refresh / logout
 * behaviour through the live designer -> backend -> Keycloak seam, taken
 * before the auth-provider OIDC roadmap (.scratch/auth-provider-oidc/) lands.
 * Several oracles record behaviour the gap report calls a defect (no nonce or
 * PKCE, ID token accepted as a bearer, ID token in the logout URL). A change
 * that flips one on purpose updates the oracle in the same change and names
 * the gap. Checklist: .e2e-agent/auth-provider/cases.md.
 */

const SESSION_COOKIES = ['access_token', 'id_token', 'refresh_token', 'authentication_identifier'] as const;

function recordRequests(page: Page, match: (url: URL) => boolean): Request[] {
  const seen: Request[] = [];
  page.on('request', (request) => {
    if (match(new URL(request.url()))) seen.push(request);
  });
  return seen;
}

function isAuthorizeRequest(url: URL): boolean {
  return /\/realms\/[^/]+\/protocol\/openid-connect\/auth$/.test(url.pathname);
}

function isKeycloakLogout(url: URL): boolean {
  return /\/realms\/[^/]+\/protocol\/openid-connect\/logout$/.test(url.pathname);
}

async function sessionCookie(page: Page, name: string) {
  return (await page.context().cookies()).find((cookie) => cookie.name === name);
}

async function bearerHeaders(page: Page, token: string | undefined): Promise<Record<string, string>> {
  expect(token, 'token cookie must be present').toBeTruthy();
  return { Accept: 'application/json', Authorization: `Bearer ${token}` };
}

test.describe('Auth provider behaviour pins', () => {
  test.beforeAll(async ({ browser }) => {
    test.setTimeout(480_000);
    await seedBaselineOnce(browser);
  });

  test('AUP-01: Shared-realm login sends exactly five authorize parameters and lands with the session cookies', async ({
    page,
  }) => {
    const authorize = recordRequests(page, isAuthorizeRequest);

    await signInAsSharedRealmUser(page, editorCredentials());

    const shared = authorize.map((r) => new URL(r.url())).filter((u) => u.pathname.includes('/realms/m8flow/'));
    expect(shared.length, 'at least one authorize request to the m8flow realm').toBeGreaterThan(0);
    for (const url of shared) {
      const params = Object.fromEntries(url.searchParams);
      // `prompt=login` is added after a logout / cleared session; everything else is fixed.
      const { prompt, ...rest } = params;
      expect(prompt === undefined || prompt === 'login').toBe(true);
      expect(Object.keys(rest).sort()).toEqual(['client_id', 'redirect_uri', 'response_type', 'scope', 'state']);
      expect(rest.response_type).toBe('code');
      expect(rest.scope).toBe('openid email profile');
      expect(rest.redirect_uri).toMatch(/\/v1\.0\/login_return$/);
    }

    expect(await cookieValue(page, 'access_token')).toBeTruthy();
    expect(await page.evaluate(() => document.cookie)).toContain('id_token=');
    const refresh = await sessionCookie(page, 'refresh_token');
    expect(refresh?.httpOnly, 'refresh_token is httpOnly').toBe(true);
    expect(await page.evaluate(() => document.cookie)).not.toContain('refresh_token=');
    expect(await cookieValue(page, 'authentication_identifier')).toBe('m8flow');
    console.log('[AUP-01] Login sent five authorize parameters (no nonce/PKCE) and set the session cookies.');
  });

  test('AUP-02a: An expired access token cookie is renewed by a silent Keycloak SSO round trip, not by /v1.0/refresh', async ({
    page,
  }) => {
    await useSession(page, editorCredentials());
    await page.goto('/processes');
    await expect(page.getByRole('heading', { name: 'Processes', exact: true })).toBeVisible();
    const before = await cookieValue(page, 'access_token');
    // An expired cookie is dropped by the browser (its Max-Age equals the token's
    // expires_in), so "expired" means: no access_token cookie.
    await page.context().clearCookies({ name: 'access_token' });
    const refreshCalls = recordRequests(page, (url) => url.pathname.endsWith('/v1.0/refresh'));
    const authorize = recordRequests(page, isAuthorizeRequest);
    const callbacks = recordRequests(page, (url) => url.pathname.endsWith('/v1.0/login_return'));
    const finalization = recordRequests(page, (url) => url.searchParams.get('tenant_finalization') === '1');

    // The designer's session gate (isLoggedIn) sees no token and starts a login.
    await page.getByRole('link', { name: 'Process Instances', exact: true }).click();
    await expect(page.getByRole('heading', { name: 'Home', exact: true })).toBeVisible({ timeout: 60_000 });

    expect(refreshCalls, 'no silent /v1.0/refresh on a missing cookie').toEqual([]);
    expect(authorize.length).toBeGreaterThan(0);
    // The live Keycloak SSO session completes it without the credential form.
    expect(new URL(authorize[0].url()).searchParams.get('prompt')).toBeNull();
    expect(callbacks.length).toBeGreaterThan(0);
    // Keycloak sends RFC 9207 iss on the callback; the backend ignores it today (G3).
    expect(new URL(callbacks[0].url()).searchParams.get('iss')).toMatch(/\/realms\/m8flow$/);
    expect(finalization.length, 'the tenant is finalized again').toBeGreaterThan(0);
    // The user lands on Home, not on the page they navigated to.
    expect(new URL(page.url()).pathname).toBe('/');
    const after = await cookieValue(page, 'access_token');
    expect(after).toBeTruthy();
    expect(after).not.toBe(before);
    console.log('[AUP-02a] Missing access token: silent SSO login + tenant finalization, landed on Home; no /v1.0/refresh.');
  });

  test('AUP-02b: An access token the backend rejects is renewed once by /v1.0/refresh and the request is retried', async ({
    page,
  }) => {
    await useSession(page, editorCredentials());
    await page.goto('/processes');
    await expect(page.getByRole('heading', { name: 'Processes', exact: true })).toBeVisible();
    // A token the designer thinks is live (future exp) but the backend rejects (bad signature).
    const encode = (value: object) => Buffer.from(JSON.stringify(value)).toString('base64url');
    const rejected = `${encode({ alg: 'RS256', typ: 'JWT' })}.${encode({ exp: Math.floor(Date.now() / 1000) + 3600 })}.bad`;
    await page.context().clearCookies({ name: 'access_token' });
    await page.context().addCookies([{ name: 'access_token', value: rejected, domain: 'localhost', path: '/' }]);
    const keycloakVisits = recordRequests(page, (url) => url.pathname.includes('/realms/'));
    const refreshCalls = recordRequests(page, (url) => url.pathname.endsWith('/v1.0/refresh'));

    const refreshResponse = page.waitForResponse((response) => response.url().endsWith('/v1.0/refresh'));
    await page.getByRole('link', { name: 'Process Instances', exact: true }).click();
    const refreshed = await refreshResponse;

    expect(refreshed.request().method()).toBe('POST');
    expect(refreshed.status()).toBe(200);
    await expect(page.getByRole('heading', { name: 'Process Instances', exact: true })).toBeVisible();
    expect(refreshCalls, 'concurrent 401s share one refresh').toHaveLength(1);
    const after = await cookieValue(page, 'access_token');
    expect(after).toBeTruthy();
    expect(after).not.toBe(rejected);
    expect(keycloakVisits.map((r) => r.url()), 'no browser hop through Keycloak').toEqual([]);
    console.log('[AUP-02b] Rejected access token: one /v1.0/refresh, request retried, no Keycloak hop.');
  });

  test('AUP-03: The ID token is accepted as a bearer credential on protected routes', async ({ page }) => {
    await useSession(page, editorCredentials());
    const headers = await bearerHeaders(page, await cookieValue(page, 'id_token'));

    const onboarding = await page.request.get('/v1.0/onboarding', { headers });
    const tasks = await page.request.get('/v1.0/tasks', { headers });

    // G2: expected to become 401 once access-token rules reject ID tokens.
    expect(onboarding.status(), await onboarding.text()).toBe(200);
    expect(((await onboarding.json()) as { username?: string }).username).toBe(editorCredentials().username);
    expect(tasks.status(), await tasks.text()).toBe(200);
    console.log('[AUP-03] The ID token was accepted as a bearer token on onboarding and tasks (G2 pinned).');
  });

  test("AUP-04: The session endpoint describes the editor's session with every Keycloak capability", async ({
    page,
  }) => {
    await useSession(page, editorCredentials());
    const headers = await bearerHeaders(page, await cookieValue(page, 'access_token'));

    const response = await page.request.get('/v1.0/m8flow/session', { headers });

    expect(response.status(), await response.text()).toBe(200);
    const body = (await response.json()) as Record<string, unknown>;
    expect(body.username).toBe(editorCredentials().username);
    expect(body.trust_domain).toBe('shared');
    expect(body.is_platform_session).toBe(false);
    expect(body.switch_mode).toBe('remint');
    expect(body.selected_tenant).toBe(await cookieValue(page, SELECTED_TENANT_COOKIE));
    expect(body.capabilities).toEqual({
      user_admin: true,
      tenant_admin: true,
      group_admin: true,
      role_admin: true,
      directory_admin: true,
      provisioning: true,
    });
    console.log('[AUP-04] /v1.0/m8flow/session reported a shared remint session with all six capabilities.');
  });

  test('AUP-05: Logout sends the ID token in the URL, ends the Keycloak session for the realm and clears every session cookie', async ({
    page,
  }) => {
    await signInAsSharedRealmUser(page, editorCredentials());
    const idToken = await cookieValue(page, 'id_token');
    const backendLogout = recordRequests(page, (url) => url.pathname.endsWith('/v1.0/logout'));
    const keycloakLogout = recordRequests(page, isKeycloakLogout);
    const authorize = recordRequests(page, isAuthorizeRequest);

    await logOutFromDesigner(page);

    expect(backendLogout).toHaveLength(1);
    const logoutParams = new URL(backendLogout[0].url()).searchParams;
    expect(logoutParams.get('id_token')).toBe(idToken);
    expect(logoutParams.get('authentication_identifier')).toBe('m8flow');

    expect(keycloakLogout).toHaveLength(1);
    const kcLogout = new URL(keycloakLogout[0].url());
    expect(kcLogout.pathname).toBe('/realms/m8flow/protocol/openid-connect/logout');
    expect(Object.keys(Object.fromEntries(kcLogout.searchParams)).sort()).toEqual([
      'id_token_hint',
      'post_logout_redirect_uri',
    ]);
    expect(kcLogout.searchParams.get('id_token_hint')).toBe(idToken);

    for (const name of [...SESSION_COOKIES, SELECTED_TENANT_COOKIE]) {
      expect(await sessionCookie(page, name), `${name} cleared`).toBeUndefined();
    }
    const nextLogin = authorize.map((r) => new URL(r.url())).at(-1);
    expect(nextLogin?.pathname).toBe('/realms/m8flow/protocol/openid-connect/auth');
    expect(nextLogin?.searchParams.get('prompt')).toBe('login');
    await expectCombinedKeycloakLoginPage(page);
    console.log('[AUP-05] Logout passed the ID token, ended the m8flow realm session and cleared every cookie.');
  });

  test('AUP-06: A platform admin logs out of the master realm and the app returns to the shared-realm login', async ({
    page,
  }) => {
    await clearDesignerSession(page);
    await signInAsPlatformAdmin(page, superAdminCredentials());
    expect(await cookieValue(page, 'authentication_identifier')).toBe('master');
    const idToken = await cookieValue(page, 'id_token');
    const backendLogout = recordRequests(page, (url) => url.pathname.endsWith('/v1.0/logout'));
    const keycloakLogout = recordRequests(page, isKeycloakLogout);
    const authorize = recordRequests(page, isAuthorizeRequest);

    await logOutFromDesigner(page);

    expect(new URL(backendLogout[0].url()).searchParams.get('authentication_identifier')).toBe('master');
    expect(keycloakLogout).toHaveLength(1);
    const kcLogout = new URL(keycloakLogout[0].url());
    expect(kcLogout.pathname).toBe('/realms/master/protocol/openid-connect/logout');
    expect(kcLogout.searchParams.get('id_token_hint')).toBe(idToken);
    // Today the logged-out designer always auto-redirects to the shared realm,
    // with the credential form forced; it does not resume the master realm.
    const nextLogin = authorize.map((r) => new URL(r.url())).at(-1);
    expect(nextLogin?.pathname).toBe('/realms/m8flow/protocol/openid-connect/auth');
    expect(nextLogin?.searchParams.get('prompt')).toBe('login');
    for (const name of SESSION_COOKIES) {
      expect(await sessionCookie(page, name), `${name} cleared`).toBeUndefined();
    }
    console.log('[AUP-06] Platform admin logged out of the master realm; the app returned to the shared-realm login.');
  });
});
