import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import TenantSelectPage from './TenantSelectPage';

const mockIsLoggedIn = vi.fn();
const mockGetOrganizationMemberships = vi.fn();
const mockLogin = vi.fn();
const mockLoginAsPlatformAdmin = vi.fn();
const mockLogout = vi.fn();
const mockClearSelectedTenantCookie = vi.fn();
const mockFinalizeTenantLogin = vi.fn();
const mockFetchOrganizationMemberships = vi.fn();
const mockGetCurrentUser = vi.fn();
const mockOffersDesignerPlatformLogin = vi.fn(() => false);
const mockFetchSessionView = vi.fn();
const mockFetchAuthConfig = vi.fn();

vi.mock('@/lib/auth', () => ({
  isLoggedIn: () => mockIsLoggedIn(),
  getOrganizationMemberships: () => mockGetOrganizationMemberships(),
  getCurrentUser: () => mockGetCurrentUser(),
  login: (...args: unknown[]) => mockLogin(...args),
  loginAsPlatformAdmin: (...args: unknown[]) => mockLoginAsPlatformAdmin(...args),
  logout: () => mockLogout(),
  clearSelectedTenantCookie: () => mockClearSelectedTenantCookie(),
  finalizeTenantLogin: (...args: unknown[]) => mockFinalizeTenantLogin(...args),
  offersDesignerPlatformLogin: () => mockOffersDesignerPlatformLogin(),
  GLOBAL_ADMIN_LANDING_PATH: '/tenants',
}));

vi.mock('@/lib/authSession', () => ({
  fetchSessionView: () => mockFetchSessionView(),
  fetchAuthConfig: () => mockFetchAuthConfig(),
}));

vi.mock('@/lib/api', () => ({
  fetchOrganizationMemberships: () => mockFetchOrganizationMemberships(),
}));

describe('TenantSelectPage', () => {
  beforeEach(() => {
    mockFetchAuthConfig.mockResolvedValue(null);
  });

  afterEach(() => {
    vi.clearAllMocks();
    mockGetOrganizationMemberships.mockReturnValue([]);
    mockFetchOrganizationMemberships.mockResolvedValue([]);
    mockGetCurrentUser.mockReturnValue(null);
    mockOffersDesignerPlatformLogin.mockReturnValue(false);
    mockFetchSessionView.mockResolvedValue(null);
    mockFetchAuthConfig.mockResolvedValue(null);
  });

  it('auto-redirects straight to the shared-realm Keycloak sign-in when logged out', async () => {
    mockIsLoggedIn.mockReturnValue(false);
    mockGetOrganizationMemberships.mockReturnValue([]);

    render(<TenantSelectPage />);

    expect(screen.getByTestId('sign-in-redirecting')).toBeInTheDocument();
    await waitFor(() => expect(mockLogin).toHaveBeenCalledTimes(1));
    expect(mockFetchAuthConfig).toHaveBeenCalledTimes(1);
    expect(mockClearSelectedTenantCookie).toHaveBeenCalled();
    expect(mockLogin).toHaveBeenCalledWith({ redirectUrl: `${window.location.origin}/` });
    expect(mockLoginAsPlatformAdmin).not.toHaveBeenCalled();
    expect(mockFinalizeTenantLogin).not.toHaveBeenCalled();
  });

  it('offers the platform-admin sign-in on a first visit when auth-config reports a platform issuer', async () => {
    mockIsLoggedIn.mockReturnValue(false);
    // No cached config on the first render; the fetched config offers it.
    mockOffersDesignerPlatformLogin.mockReturnValueOnce(false).mockReturnValue(true);
    mockFetchAuthConfig.mockResolvedValue({ provider: 'auth0', platform_login: true });

    render(<TenantSelectPage />);

    expect(await screen.findByTestId('platform-admin-sign-in-button')).toBeInTheDocument();
    expect(mockLogin).not.toHaveBeenCalled();
  });

  it('blocks a logged-in user with zero organizations and logs out from Back to login', async () => {
    mockIsLoggedIn.mockReturnValue(true);
    mockGetOrganizationMemberships.mockReturnValue([]);
    mockFetchOrganizationMemberships.mockResolvedValue([]);
    mockGetCurrentUser.mockReturnValue({ username: 'abil', email: 'abil@example.com' });

    render(<TenantSelectPage />);

    expect(await screen.findByTestId('no-tenant-access-message')).toBeInTheDocument();
    expect(screen.getByText('abil@example.com')).toBeInTheDocument();
    expect(screen.queryByTestId('global-admin-sign-in-button')).not.toBeInTheDocument();
    expect(mockFinalizeTenantLogin).not.toHaveBeenCalled();

    fireEvent.click(screen.getByTestId('back-to-login-button'));
    expect(mockLogout).toHaveBeenCalledTimes(1);
  });

  it('auto-finalizes when the JWT omits organizations but the directory lists one', async () => {
    mockIsLoggedIn.mockReturnValue(true);
    mockGetOrganizationMemberships.mockReturnValue([]);
    mockFetchOrganizationMemberships.mockResolvedValue([
      { alias: 'acme', id: 'tenant-acme', name: 'Acme' },
    ]);

    render(<TenantSelectPage />);

    await waitFor(() => {
      expect(mockFinalizeTenantLogin).toHaveBeenCalledWith({
        alias: 'acme',
        id: 'tenant-acme',
        name: 'Acme',
      });
    });
    expect(screen.getByText('Finalizing tenant access')).toBeInTheDocument();
  });

  it('auto-finalizes the only organization through the backend hop', async () => {
    mockIsLoggedIn.mockReturnValue(true);
    mockGetOrganizationMemberships.mockReturnValue([
      { alias: 'acme', id: 'tenant-acme', name: 'Acme' },
    ]);
    mockFetchOrganizationMemberships.mockResolvedValue([
      { alias: 'acme', id: 'tenant-acme', name: 'Acme' },
    ]);

    render(<TenantSelectPage />);

    await waitFor(() => {
      expect(mockFinalizeTenantLogin).toHaveBeenCalledWith({
        alias: 'acme',
        id: 'tenant-acme',
        name: 'Acme',
      });
    });
    expect(screen.getByText('Finalizing tenant access')).toBeInTheDocument();
  });

  it('does not auto-finalize when the JWT has one org but the directory lists more (stale active-tenant bug)', async () => {
    mockIsLoggedIn.mockReturnValue(true);
    // Simulates a stale m8flow_active_tenant Keycloak attribute: the JWT's
    // `organization` claim carries only one (named) org, but the user
    // actually belongs to two. The directory call must be trusted over the
    // JWT so the selector is shown instead of silently auto-finalizing.
    mockGetOrganizationMemberships.mockReturnValue([
      { alias: 'acme', id: 'tenant-acme', name: 'Acme' },
    ]);
    mockFetchOrganizationMemberships.mockResolvedValue([
      { alias: 'acme', id: 'tenant-acme', name: 'Acme' },
      { alias: 'other', id: 'tenant-other', name: 'Other Org' },
    ]);

    render(<TenantSelectPage />);

    fireEvent.click(await screen.findByTestId('tenant-select-trigger'));

    await waitFor(() => {
      expect(screen.getByTestId('organization-option-acme')).toBeInTheDocument();
    });
    expect(screen.getByTestId('organization-option-other')).toBeInTheDocument();
    expect(mockFinalizeTenantLogin).not.toHaveBeenCalled();
  });

  it('does not auto-finalize when the directory call fails', async () => {
    mockIsLoggedIn.mockReturnValue(true);
    // The JWT carries only the single *active* org, so a user who actually
    // belongs to two looks single-tenant here. If a failed directory call is
    // allowed to fall back to this list, the user is silently finalized into
    // the stale tenant and needs a full logout to escape.
    mockGetOrganizationMemberships.mockReturnValue([
      { alias: 'acme', id: 'tenant-acme', name: 'Acme' },
    ]);
    mockFetchOrganizationMemberships.mockRejectedValue(new Error('network'));

    render(<TenantSelectPage />);

    expect(await screen.findByTestId('tenant-directory-error')).toBeInTheDocument();
    expect(mockFinalizeTenantLogin).not.toHaveBeenCalled();
    expect(screen.queryByTestId('tenant-select-trigger')).not.toBeInTheDocument();
  });

  it('recovers and shows the selector when retry succeeds', async () => {
    mockIsLoggedIn.mockReturnValue(true);
    mockGetOrganizationMemberships.mockReturnValue([
      { alias: 'acme', id: 'tenant-acme', name: 'Acme' },
    ]);
    mockFetchOrganizationMemberships
      .mockRejectedValueOnce(new Error('network'))
      .mockResolvedValueOnce([
        { alias: 'acme', id: 'tenant-acme', name: 'Acme' },
        { alias: 'other', id: 'tenant-other', name: 'Other Org' },
      ]);

    render(<TenantSelectPage />);

    fireEvent.click(await screen.findByTestId('tenant-directory-retry-button'));

    fireEvent.click(await screen.findByTestId('tenant-select-trigger'));

    await waitFor(() => {
      expect(screen.getByTestId('organization-option-acme')).toBeInTheDocument();
    });
    expect(screen.getByTestId('organization-option-other')).toBeInTheDocument();
    expect(mockFinalizeTenantLogin).not.toHaveBeenCalled();
  });

  it('lets a multi-organization user pick a tenant from a dropdown and confirm', async () => {
    mockIsLoggedIn.mockReturnValue(true);
    mockGetOrganizationMemberships.mockReturnValue([
      { alias: 'acme', id: 'tenant-acme', name: null },
      { alias: 'other', id: 'tenant-other', name: null },
    ]);
    mockFetchOrganizationMemberships.mockResolvedValue([
      { alias: 'acme', id: 'tenant-acme', name: 'Acme Corp' },
      { alias: 'other', id: 'tenant-other', name: 'Other Org' },
    ]);

    render(<TenantSelectPage />);

    fireEvent.click(await screen.findByTestId('tenant-select-trigger'));

    await waitFor(() => {
      expect(screen.getByTestId('organization-option-acme')).toHaveTextContent('Acme Corp');
    });
    expect(screen.getByTestId('organization-option-other')).toHaveTextContent('Other Org');
    expect(mockFinalizeTenantLogin).not.toHaveBeenCalled();

    fireEvent.click(screen.getByTestId('organization-option-other'));
    fireEvent.click(screen.getByTestId('tenant-select-confirm-button'));

    expect(mockFinalizeTenantLogin).toHaveBeenCalledWith({
      alias: 'other',
      id: 'tenant-other',
      name: 'Other Org',
    });
  });
  it('offers a designer-owned platform admin sign in when the provider has no IdP-hosted link', () => {
    mockIsLoggedIn.mockReturnValue(false);
    mockOffersDesignerPlatformLogin.mockReturnValue(true);

    render(<TenantSelectPage />);

    expect(mockLogin).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId('platform-admin-sign-in-button'));
    expect(mockClearSelectedTenantCookie).toHaveBeenCalled();
    expect(mockLoginAsPlatformAdmin).toHaveBeenCalledWith({ promptLogin: true });

    fireEvent.click(screen.getByTestId('sign-in-button'));
    expect(mockLogin).toHaveBeenCalledWith({ redirectUrl: `${window.location.origin}/` });
  });

  it('sends a platform session to the tenant registry instead of finalizing a tenant', async () => {
    mockIsLoggedIn.mockReturnValue(true);
    mockFetchOrganizationMemberships.mockResolvedValue([{ alias: 'acme', id: 'tenant-acme', name: 'Acme' }]);
    mockFetchSessionView.mockResolvedValue({ is_platform_session: true });
    const assign = vi.fn();
    const originalLocation = window.location;
    Object.defineProperty(window, 'location', {
      configurable: true,
      value: { ...originalLocation, assign, origin: originalLocation.origin },
    });

    try {
      render(<TenantSelectPage />);
      await waitFor(() => {
        expect(assign).toHaveBeenCalledWith(`${originalLocation.origin}/tenants`);
      });
      expect(mockFinalizeTenantLogin).not.toHaveBeenCalled();
    } finally {
      Object.defineProperty(window, 'location', { configurable: true, value: originalLocation });
    }
  });
});
