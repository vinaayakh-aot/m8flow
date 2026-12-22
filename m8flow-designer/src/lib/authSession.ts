/**
 * Provider-neutral auth facts from the backend, so the designer never has to
 * decode a vendor's JWT shape to make a session decision:
 *
 * - `GET /v1.0/m8flow/session` (authenticated): platform session, the
 *   token's active tenant, switch mode, admin capabilities.
 * - `GET /v1.0/m8flow/auth-config` (public): which provider is configured and
 *   whether it has a platform-admin issuer.
 *
 * Both are best-effort: any failure resolves to `null` and callers keep their
 * previous (Keycloak-heuristic) behaviour. Plain `fetch` on purpose — the
 * shared `apiFetch` retries and re-logs-in on 401, which a probe must not do.
 */
import {
  type AuthConfig,
  cacheAuthConfig,
  cacheSessionView,
  getAccessToken,
  type SessionView,
} from './auth';

const BACKEND_BASE_URL: string =
  (import.meta.env.VITE_API_BASE_URL as string | undefined) ??
  (import.meta.env.VITE_BACKEND_BASE_URL as string | undefined) ??
  'http://localhost:6840';

function asString(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value.trim() : null;
}

function asTenant(value: unknown): SessionView['token_active_tenant'] {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    return null;
  }
  const record = value as Record<string, unknown>;
  const tenant = { id: asString(record.id), alias: asString(record.alias), name: asString(record.name) };
  return tenant.id || tenant.alias ? tenant : null;
}

export function parseSessionView(body: unknown): SessionView | null {
  if (!body || typeof body !== 'object' || Array.isArray(body)) {
    return null;
  }
  const record = body as Record<string, unknown>;
  const capabilities: Record<string, boolean> = {};
  if (record.capabilities && typeof record.capabilities === 'object') {
    for (const [name, value] of Object.entries(record.capabilities as Record<string, unknown>)) {
      capabilities[name] = value === true;
    }
  }
  return {
    subject: asString(record.subject),
    username: asString(record.username),
    email: asString(record.email),
    trust_domain: asString(record.trust_domain),
    is_platform_session: record.is_platform_session === true,
    is_super_admin: typeof record.is_super_admin === 'boolean' ? record.is_super_admin : null,
    selected_tenant: asString(record.selected_tenant),
    token_active_tenant: asTenant(record.token_active_tenant),
    switch_mode: asString(record.switch_mode),
    capabilities,
  };
}

async function getJson(path: string, withToken: boolean): Promise<unknown> {
  const headers: Record<string, string> = { Accept: 'application/json' };
  const token = withToken ? getAccessToken() : null;
  if (token) {
    headers.Authorization = `Bearer ${token}`;
  }
  const response = await fetch(`${BACKEND_BASE_URL}${path}`, { headers, credentials: 'include' });
  if (!response.ok) {
    throw new Error(`GET ${path} failed: ${response.status}`);
  }
  return response.json();
}

/** Fetch (and cache for the current token) the neutral session view; `null` on any failure. */
export async function fetchSessionView(): Promise<SessionView | null> {
  if (!getAccessToken()) {
    return null;
  }
  try {
    const view = parseSessionView(await getJson('/v1.0/m8flow/session', true));
    if (view) {
      cacheSessionView(view);
    }
    return view;
  } catch {
    return null;
  }
}

/** Fetch (and cache across logout) the public auth configuration; `null` on any failure. */
export async function fetchAuthConfig(): Promise<AuthConfig | null> {
  try {
    const body = await getJson('/v1.0/m8flow/auth-config', false);
    if (!body || typeof body !== 'object') {
      return null;
    }
    const record = body as Record<string, unknown>;
    const provider = asString(record.provider);
    if (!provider) {
      return null;
    }
    const config = {
      provider,
      platform_login: record.platform_login === true,
      platform_login_on_idp_page: record.platform_login_on_idp_page === true,
    };
    cacheAuthConfig(config);
    return config;
  } catch {
    return null;
  }
}
