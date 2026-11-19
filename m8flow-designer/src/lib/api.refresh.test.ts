/**
 * Characterization pins (seam 7) for the designer's silent refresh: on a 401
 * the shared fetch calls POST /v1.0/refresh once (deduplicated across
 * concurrent 401s in this tab), retries once, and only then falls back to a
 * full login. The auth-provider OIDC roadmap (G14: single-flight refresh,
 * rotation) must keep this contract or change it on purpose with this file.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const resumeLoginAfterLogout = vi.fn();

vi.mock('./auth', () => ({
  getAccessToken: () => 'test-token',
  resumeLoginAfterLogout,
}));

type Api = typeof import('./api');

function response(status: number, body: unknown = {}) {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
    clone() {
      return response(status, body);
    },
  };
}

function isRefresh(url: unknown): boolean {
  return String(url).endsWith('/v1.0/refresh');
}

let api: Api;

beforeEach(async () => {
  // The refresh/redirect guards are module-level state; load a fresh module per test.
  vi.resetModules();
  resumeLoginAfterLogout.mockReset();
  api = await import('./api');
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('silent refresh on 401', () => {
  it('refreshes once with credentials, then retries the request and returns its body', async () => {
    let calls = 0;
    const fetchMock = vi.fn().mockImplementation((url: string) => {
      if (isRefresh(url)) {
        return Promise.resolve(response(200, { ok: true }));
      }
      calls += 1;
      return Promise.resolve(calls === 1 ? response(401) : response(200, { n: 1 }));
    });
    vi.stubGlobal('fetch', fetchMock);

    await expect(api.apiGet('/v1.0/tasks')).resolves.toEqual({ n: 1 });

    const refreshCalls = fetchMock.mock.calls.filter(([url]) => isRefresh(url));
    expect(refreshCalls).toHaveLength(1);
    expect(refreshCalls[0][1]).toEqual({ method: 'POST', credentials: 'include' });
    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(resumeLoginAfterLogout).not.toHaveBeenCalled();
  });

  it('deduplicates concurrent 401s into a single refresh call', async () => {
    let releaseRefresh: (value: unknown) => void = () => undefined;
    const refreshGate = new Promise((resolve) => {
      releaseRefresh = resolve;
    });
    const firstAttempt = new Set<string>();
    const fetchMock = vi.fn().mockImplementation((url: string) => {
      if (isRefresh(url)) {
        return refreshGate.then(() => response(200, { ok: true }));
      }
      const key = String(url);
      if (!firstAttempt.has(key)) {
        firstAttempt.add(key);
        return Promise.resolve(response(401));
      }
      return Promise.resolve(response(200, { path: key }));
    });
    vi.stubGlobal('fetch', fetchMock);

    const pending = Promise.all([
      api.apiGet('/v1.0/tasks'),
      api.apiGet('/v1.0/onboarding'),
      api.apiGet('/v1.0/m8flow/home-stats'),
    ]);
    await vi.waitFor(() => expect(firstAttempt.size).toBe(3));
    releaseRefresh(undefined);
    await pending;

    expect(fetchMock.mock.calls.filter(([url]) => isRefresh(url))).toHaveLength(1);
  });

  it('falls back to one full login redirect when the refresh fails', async () => {
    const fetchMock = vi.fn().mockImplementation((url: string) =>
      Promise.resolve(isRefresh(url) ? response(401) : response(401, { error_code: 'not_authenticated' })),
    );
    vi.stubGlobal('fetch', fetchMock);

    await expect(api.apiGet('/v1.0/tasks')).rejects.toMatchObject({ status: 401 });
    await expect(api.apiGet('/v1.0/onboarding')).rejects.toMatchObject({ status: 401 });

    expect(resumeLoginAfterLogout).toHaveBeenCalledTimes(1);
  });

  it('redirects to login when the retried request is still 401 after a successful refresh', async () => {
    const fetchMock = vi.fn().mockImplementation((url: string) =>
      Promise.resolve(isRefresh(url) ? response(200, { ok: true }) : response(401)),
    );
    vi.stubGlobal('fetch', fetchMock);

    await expect(api.apiGet('/v1.0/tasks')).rejects.toMatchObject({ status: 401 });

    expect(fetchMock.mock.calls.filter(([url]) => isRefresh(url))).toHaveLength(1);
    expect(resumeLoginAfterLogout).toHaveBeenCalledTimes(1);
  });
});
