import { describe, expect, it } from 'vitest';

import type { CapabilityFlags } from './SessionContext';
import { applyIdentityProviderCapabilities } from './identityProviderCapabilities';

const allowed = {
  canAccessTenantManagement: true,
  canCreateTenants: true,
  canUpdateTenants: true,
  canManageTenantMembers: true,
  canAddTenantMembers: true,
  canRemoveTenantMembers: true,
  canManageTenantGroups: true,
  canCreateTenantGroups: true,
  canUpdateTenantGroups: true,
  canDeleteTenantGroups: true,
  canUpdateTenantGroupMemberships: true,
  canUpdateTenantGroupRoles: true,
  canStartProcesses: true,
} as unknown as CapabilityFlags;

describe('applyIdentityProviderCapabilities', () => {
  it('keeps RBAC results when the identity provider answer is unknown', () => {
    expect(applyIdentityProviderCapabilities(allowed, null)).toBe(allowed);
  });

  it('keeps RBAC results when the identity provider supports the directory', () => {
    const flags = applyIdentityProviderCapabilities(allowed, { tenant_admin: true, group_admin: true });
    expect(flags).toEqual(allowed);
  });

  it('withdraws tenant and member actions without tenant admin', () => {
    const flags = applyIdentityProviderCapabilities(allowed, { tenant_admin: false, group_admin: true });
    expect(flags.canAccessTenantManagement).toBe(false);
    expect(flags.canCreateTenants).toBe(false);
    expect(flags.canAddTenantMembers).toBe(false);
    expect(flags.canCreateTenantGroups).toBe(true);
    expect(flags.canStartProcesses).toBe(true);
  });

  it('withdraws group actions without group admin', () => {
    const flags = applyIdentityProviderCapabilities(allowed, { tenant_admin: true, group_admin: false });
    expect(flags.canCreateTenantGroups).toBe(false);
    expect(flags.canUpdateTenantGroupRoles).toBe(false);
    expect(flags.canAddTenantMembers).toBe(true);
  });
});
