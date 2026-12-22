import type { CapabilityFlags } from './SessionContext';

/**
 * Which admin capabilities the identity provider supports at all, from the
 * backend session view (`capabilities`). A provider without a directory (the
 * generic `oidc` provider, or Auth0 without Management API credentials)
 * answers `false`, and every tenant/member/group write would fail, so those
 * actions are withdrawn even when RBAC allows them. RBAC still decides for
 * the user; this only removes what the IdP cannot do.
 *
 * An unknown answer (no session view yet, or an older backend) keeps the
 * RBAC result unchanged.
 */
export type IdentityProviderCapabilities = Record<string, boolean> | null;

const TENANT_ADMIN_FLAGS = [
  'canAccessTenantManagement',
  'canCreateTenants',
  'canUpdateTenants',
  'canManageTenantMembers',
  'canAddTenantMembers',
  'canRemoveTenantMembers',
] as const satisfies readonly (keyof CapabilityFlags)[];

const GROUP_ADMIN_FLAGS = [
  'canManageTenantGroups',
  'canCreateTenantGroups',
  'canUpdateTenantGroups',
  'canDeleteTenantGroups',
  'canUpdateTenantGroupMemberships',
  'canUpdateTenantGroupRoles',
] as const satisfies readonly (keyof CapabilityFlags)[];

export function applyIdentityProviderCapabilities(
  flags: CapabilityFlags,
  idp: IdentityProviderCapabilities,
): CapabilityFlags {
  if (!idp) {
    return flags;
  }
  const result: CapabilityFlags = { ...flags };
  if (idp.tenant_admin === false) {
    for (const flag of TENANT_ADMIN_FLAGS) {
      result[flag] = false;
    }
  }
  if (idp.group_admin === false) {
    for (const flag of GROUP_ADMIN_FLAGS) {
      result[flag] = false;
    }
  }
  return result;
}
