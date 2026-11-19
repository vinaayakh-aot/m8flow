/**
 * Characterization pins (seam 7) for what the designer reads from Keycloak
 * tokens and cookies and what it sends on logout. The auth-provider OIDC
 * roadmap (.scratch/auth-provider-oidc/, gap G6) must keep these working, or
 * change them on purpose together with this file, until the designer reads
 * GET /v1.0/m8flow/session instead of decoding vendor JWT claims.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  getCurrentUser,
  isLoggedIn,
  isSuperAdmin,
  logout,
  MASTER_REALM_IDENTIFIER,
  resumeLoginAfterLogout,
  skipsTenantCookieGate,
} from './auth';

function encodeJwt(payload: Record<string, unknown>): string {
  const body = btoa(JSON.stringify(payload)).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
  return `eyJhbGciOiJSUzI1NiJ9.${body}.sig`;
}

function setCookie(name: string, value: string): void {
  document.cookie = `${name}=${encodeURIComponent(value)}; Path=/`;
}

function clearCookie(name: string): void {
  document.cookie = `${name}=; Max-Age=0; Path=/`;
}

function stubLocation(href = 'http://localhost:6853/home') {
  const loc = { href, origin: 'http://localhost:6853', pathname: '/home', search: '' };
  vi.stubGlobal('location', loc);
  return loc;
}

function query(href: string): URLSearchParams {
  return new URL(href).searchParams;
}

const futureExp = Math.floor(Date.now() / 1000) + 3600;

afterEach(() => {
  for (const name of ['access_token', 'id_token', 'authentication_identifier', 'm8flow_selected_tenant']) {
    clearCookie(name);
  }
  sessionStorage.clear();
  vi.unstubAllGlobals();
});

describe('super-admin detection from Keycloak claims', () => {
  it.each([
    ['top-level roles', { roles: ['super-admin'] }],
    ['realm_access.roles', { realm_access: { roles: ['offline_access', 'super-admin'] } }],
    ['plain group path', { groups: ['/super-admin'] }],
    ['tenant-qualified group', { groups: ['/t1:super-admin'] }],
  ])('treats %s as super-admin', (_label, claims) => {
    setCookie('access_token', encodeJwt({ exp: futureExp, ...claims }));

    expect(isSuperAdmin()).toBe(true);
    expect(skipsTenantCookieGate()).toBe(true);
  });

  it('falls back to the id_token when the access token has no super-admin claim', () => {
    setCookie('access_token', encodeJwt({ exp: futureExp, roles: ['editor'] }));
    setCookie('id_token', encodeJwt({ exp: futureExp, realm_access: { roles: ['super-admin'] } }));

    expect(isSuperAdmin()).toBe(true);
  });

  it('does not treat editor-only claims or a super-admin substring as super-admin', () => {
    setCookie(
      'access_token',
      encodeJwt({ exp: futureExp, roles: ['editor'], groups: ['/super-admins'], realm_access: { roles: ['admin'] } }),
    );

    expect(isSuperAdmin()).toBe(false);
    expect(skipsTenantCookieGate()).toBe(false);
  });

  it("skips the tenant gate for the literal 'master' authentication_identifier cookie only", () => {
    setCookie('access_token', encodeJwt({ exp: futureExp }));
    expect(MASTER_REALM_IDENTIFIER).toBe('master');

    setCookie('authentication_identifier', 'Master');
    expect(skipsTenantCookieGate()).toBe(false);

    setCookie('authentication_identifier', 'master');
    expect(skipsTenantCookieGate()).toBe(true);
  });
});

describe('session identity from cookies', () => {
  it('reads preferred_username and email from the id_token before the access token', () => {
    setCookie('access_token', encodeJwt({ preferred_username: 'from-access', email: 'a@x.test' }));
    setCookie('id_token', encodeJwt({ preferred_username: 'from-id', email: 'i@x.test' }));

    expect(getCurrentUser()).toEqual({ username: 'from-id', email: 'i@x.test' });
  });

  it('falls back to the access token and ignores a non-Keycloak username claim', () => {
    setCookie('access_token', encodeJwt({ username: 'auth0-style', email: 'a@x.test' }));

    expect(getCurrentUser()).toEqual({ username: null, email: 'a@x.test' });
  });

  it('decides logged-in from the access_token exp alone, never verifying it', () => {
    expect(isLoggedIn()).toBe(false);

    setCookie('access_token', encodeJwt({ exp: Math.floor(Date.now() / 1000) - 1 }));
    expect(isLoggedIn()).toBe(false);

    setCookie('access_token', encodeJwt({ exp: futureExp }));
    expect(isLoggedIn()).toBe(true);

    // No exp claim at all counts as not expired.
    setCookie('access_token', encodeJwt({}));
    expect(isLoggedIn()).toBe(true);
  });
});

describe('logout and the next login', () => {
  it('sends the id_token and realm to the backend in the logout query string', () => {
    const loc = stubLocation();
    const idToken = encodeJwt({ sub: 'u1' });
    setCookie('id_token', idToken);
    setCookie('authentication_identifier', 'master');

    logout();

    const url = new URL(loc.href);
    expect(url.pathname).toBe('/v1.0/logout');
    expect(Object.fromEntries(query(loc.href))).toEqual({
      redirect_url: 'http://localhost:6853/',
      id_token: idToken,
      authentication_identifier: 'master',
    });
    expect(sessionStorage.getItem('m8flow_post_logout_prompt')).toBe('1');
    expect(sessionStorage.getItem('m8flow_last_auth_realm')).toBe('master');
  });

  it('sends an empty id_token and no realm when there is no session', () => {
    const loc = stubLocation();

    logout();

    expect(Object.fromEntries(query(loc.href))).toEqual({ redirect_url: 'http://localhost:6853/', id_token: '' });
    expect(sessionStorage.getItem('m8flow_last_auth_realm')).toBeNull();
  });

  it('resumes a master-realm session on master with the credential form forced', () => {
    sessionStorage.setItem('m8flow_last_auth_realm', 'master');
    const loc = stubLocation();

    resumeLoginAfterLogout();

    const params = query(loc.href);
    expect(new URL(loc.href).pathname).toBe('/v1.0/login');
    expect(params.get('authentication_identifier')).toBe('master');
    expect(params.get('prompt')).toBe('login');
    expect(params.get('redirect_url')).toBe('http://localhost:6853/tenants');
  });

  it('resumes a shared-realm session on the same realm with the credential form forced', () => {
    sessionStorage.setItem('m8flow_last_auth_realm', 'm8flow');
    const loc = stubLocation();

    resumeLoginAfterLogout();

    const params = query(loc.href);
    expect(params.get('authentication_identifier')).toBe('m8flow');
    expect(params.get('prompt')).toBe('login');
    expect(params.get('redirect_url')).toBe('http://localhost:6853/home');
  });
});
