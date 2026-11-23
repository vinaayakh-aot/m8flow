import { Building2, Info } from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import { Trans, useTranslation } from 'react-i18next';

import { Button } from '@/components/ui/button';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { literalTransValues } from '@/i18n';
import { fetchOrganizationMemberships } from '@/lib/api';
import {
  clearSelectedTenantCookie,
  finalizeTenantLogin,
  getCurrentUser,
  getOrganizationMemberships,
  GLOBAL_ADMIN_LANDING_PATH,
  isLoggedIn,
  login,
  loginAsPlatformAdmin,
  logout,
  offersDesignerPlatformLogin,
  type OrganizationMembership,
} from '@/lib/auth';
import { fetchAuthConfig, fetchSessionView } from '@/lib/authSession';

function designerRootUrl(): string {
  return `${window.location.origin}/`;
}

// The directory response is the authoritative membership list (the JWT's
// `organization` claim only ever carries the single "active" org, never the
// full list). Backfill names from the token where the directory left one
// blank; never drop directory entries the token didn't know about.
function mergeOrganizationMemberships(
  currentMemberships: OrganizationMembership[],
  resolvedMemberships: OrganizationMembership[],
): OrganizationMembership[] {
  const currentByKey = new Map<string, OrganizationMembership>();
  for (const membership of currentMemberships) {
    if (membership.id) {
      currentByKey.set(`id:${membership.id}`, membership);
    }
    currentByKey.set(`alias:${membership.alias}`, membership);
  }

  return resolvedMemberships.map((membership) => {
    const known =
      (membership.id && currentByKey.get(`id:${membership.id}`)) ||
      currentByKey.get(`alias:${membership.alias}`);
    if (!known) {
      return membership;
    }
    return {
      alias: membership.alias,
      id: membership.id || known.id,
      name: membership.name || known.name,
    };
  });
}

export default function TenantSelectPage() {
  const { t } = useTranslation();
  const loggedIn = isLoggedIn();
  const tokenOrganizations = getOrganizationMemberships();
  const organizationMembershipsKey = JSON.stringify(tokenOrganizations);
  const [organizations, setOrganizations] = useState<OrganizationMembership[]>(
    () => tokenOrganizations,
  );
  const [directoryResolved, setDirectoryResolved] = useState(() => !loggedIn);
  const [directoryFailed, setDirectoryFailed] = useState(false);
  const [retryNonce, setRetryNonce] = useState(0);
  const autoFinalizeStarted = useRef(false);
  const autoSignInStarted = useRef(false);
  const [platformSession, setPlatformSession] = useState(false);
  // Keycloak's login theme renders its own "Platform Admin Sign In" link, so
  // the default stays a straight redirect to the IdP. Other providers with a
  // platform issuer get a designer-owned choice instead (last-known config).
  const [showSignInChoice, setShowSignInChoice] = useState(() => !loggedIn && offersDesignerPlatformLogin());
  // Seeded from tokenOrganizations (not left `null` until an effect runs) so
  // <Select> is controlled from its very first render — starting `undefined`
  // and flipping to a string once an effect sets it trips React's "Select is
  // changing from uncontrolled to controlled" warning.
  const [selectedAlias, setSelectedAlias] = useState<string | null>(() =>
    tokenOrganizations.length > 1 ? tokenOrganizations[0].alias : null,
  );

  useEffect(() => {
    setOrganizations(tokenOrganizations);
    // tokenOrganizations is rebuilt each render; the JSON key is the actual dependency.
  }, [organizationMembershipsKey]);

  useEffect(() => {
    // Skip the realm-chooser page entirely: send logged-out visitors straight
    // to Keycloak's shared "m8flow" realm login. Platform admins reach the
    // master realm via the "Platform Admin Sign In" link Keycloak's own login
    // page renders (see keycloak/themes/m8flow/login/login.ftl +
    // masterRealmLogin.js), which reuses the redirect_url/state this call sets.
    // A first visit has no cached provider config yet: ask the public
    // auth-config endpoint once before redirecting, so a non-Keycloak
    // provider's platform-admin choice shows on the very first visit too.
    // Any failure keeps the straight redirect.
    if (loggedIn || autoSignInStarted.current || showSignInChoice) {
      return;
    }
    autoSignInStarted.current = true;
    let ignore = false;
    void fetchAuthConfig().then((config) => {
      if (ignore) {
        return;
      }
      if (offersDesignerPlatformLogin(config)) {
        setShowSignInChoice(true);
        return;
      }
      clearSelectedTenantCookie();
      login({ redirectUrl: designerRootUrl() });
    });
    return () => {
      ignore = true;
    };
  }, [loggedIn, showSignInChoice]);

  useEffect(() => {
    if (!loggedIn) {
      setDirectoryResolved(true);
      return;
    }

    // Always resolve the real directory: the JWT's `organization` claim only
    // ever carries the single "active" org (RealmInfoMapper), never the full
    // membership list, so its length can never be trusted to decide
    // auto-finalize vs. show-selector for a multi-tenant user.
    let ignore = false;
    // Refresh the last-known provider config for the next logged-out visit.
    void fetchAuthConfig();
    // The neutral session view decides "platform session" for any provider
    // (Keycloak master realm or another IdP's platform issuer) and fills the
    // token's active tenant when the JWT isn't Keycloak-shaped.
    Promise.all([fetchOrganizationMemberships(), fetchSessionView()])
      .then(([resolved, sessionView]) => {
        if (ignore) {
          return;
        }
        if (sessionView?.is_platform_session) {
          setPlatformSession(true);
          window.location.assign(`${window.location.origin}${GLOBAL_ADMIN_LANDING_PATH}`);
          return;
        }
        setOrganizations(
          mergeOrganizationMemberships(
            tokenOrganizations.length > 0 ? tokenOrganizations : getOrganizationMemberships(),
            resolved,
          ),
        );
        setDirectoryFailed(false);
        setDirectoryResolved(true);
      })
      .catch(() => {
        if (ignore) {
          return;
        }
        // Directory unreachable: the JWT's `organization` claim carries only
        // the single active org, so it cannot stand in for the membership
        // list here. Surface the failure and let the user retry rather than
        // auto-finalizing them into a possibly-stale tenant that would then
        // take a full logout to escape.
        setDirectoryFailed(true);
        setDirectoryResolved(true);
      });

    return () => {
      ignore = true;
    };
  }, [loggedIn, organizationMembershipsKey, retryNonce]);

  useEffect(() => {
    if (
      !loggedIn ||
      !directoryResolved ||
      directoryFailed ||
      platformSession ||
      organizations.length !== 1 ||
      autoFinalizeStarted.current
    ) {
      return;
    }
    autoFinalizeStarted.current = true;
    finalizeTenantLogin(organizations[0]);
  }, [loggedIn, directoryResolved, directoryFailed, platformSession, organizations]);

  useEffect(() => {
    if (!loggedIn || organizations.length < 2) {
      return;
    }
    if (!selectedAlias || !organizations.some((organization) => organization.alias === selectedAlias)) {
      setSelectedAlias(organizations[0].alias);
    }
  }, [loggedIn, organizations, selectedAlias]);

  if (!loggedIn && showSignInChoice) {
    return (
      <main className="flex min-h-screen items-center justify-center bg-background px-6 text-foreground">
        <div className="w-full max-w-md space-y-6 rounded-2xl border-t-4 border-t-primary bg-card p-8 shadow-lg">
          <div className="space-y-2">
            <h1 className="font-display text-3xl font-semibold tracking-tight">{t('tenantSelect.signIn.title')}</h1>
            <p className="text-sm text-muted-foreground">{t('tenantSelect.signIn.description')}</p>
          </div>
          <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
            <Button
              type="button"
              variant="pill"
              size="pill"
              onClick={() => {
                clearSelectedTenantCookie();
                login({ redirectUrl: designerRootUrl() });
              }}
              data-testid="sign-in-button"
              className="bg-primary text-primary-foreground hover:bg-primary/80"
            >
              {t('tenantSelect.signIn.signIn')}
            </Button>
            <Button
              type="button"
              variant="ghost"
              onClick={() => {
                clearSelectedTenantCookie();
                loginAsPlatformAdmin({ promptLogin: true });
              }}
              data-testid="platform-admin-sign-in-button"
            >
              {t('tenantSelect.signIn.platformAdmin')}
            </Button>
          </div>
        </div>
      </main>
    );
  }

  if (!loggedIn || platformSession) {
    return (
      <main className="flex min-h-screen items-center justify-center bg-background px-6 text-foreground">
        <p className="text-sm text-muted-foreground" data-testid="sign-in-redirecting">
          {t('tenantSelect.redirectingToSignIn')}
        </p>
      </main>
    );
  }

  if (!directoryResolved) {
    return (
      <main className="flex min-h-screen items-center justify-center bg-background px-6 text-foreground">
        <p className="text-sm text-muted-foreground" data-testid="tenant-membership-loading">
          {t('tenantSelect.checkingMembership')}
        </p>
      </main>
    );
  }

  if (directoryFailed) {
    return (
      <main className="flex min-h-screen items-center justify-center bg-background px-6 text-foreground">
        <div className="w-full max-w-md space-y-6">
          <div className="space-y-2">
            <h1 className="font-display text-3xl font-semibold tracking-tight">
              {t('tenantSelect.directoryError.title')}
            </h1>
            <p className="rounded-lg border border-border bg-card px-4 py-3 text-sm">
              {t('tenantSelect.directoryError.message')}
            </p>
            <p className="text-sm text-muted-foreground" data-testid="tenant-directory-error">
              {t('tenantSelect.directoryError.hint')}
            </p>
          </div>
          <div className="flex items-center gap-2">
            <Button
              type="button"
              variant="pill"
              size="pill"
              onClick={() => {
                setDirectoryFailed(false);
                setDirectoryResolved(false);
                setRetryNonce((nonce) => nonce + 1);
              }}
              data-testid="tenant-directory-retry-button"
              className="bg-primary text-primary-foreground hover:bg-primary/80"
            >
              {t('tenantSelect.retry')}
            </Button>
            <Button type="button" variant="ghost" onClick={() => logout()} data-testid="back-to-login-button">
              {t('tenantSelect.backToLogin')}
            </Button>
          </div>
        </div>
      </main>
    );
  }

  if (organizations.length === 0) {
    const currentUser = getCurrentUser();
    const signedInAs = currentUser?.email || currentUser?.username;
    return (
      <main className="flex min-h-screen items-center justify-center bg-background px-6 text-foreground">
        <div className="w-full max-w-md overflow-hidden rounded-xl border border-border bg-card shadow-sm">
          <div className="h-1 bg-primary" />
          <div className="space-y-6 p-8">
            <div className="flex size-11 items-center justify-center rounded-lg bg-primary/10 text-primary">
              <Building2 className="size-5" aria-hidden="true" />
            </div>
            <div className="space-y-3">
              <h1 className="font-display text-3xl font-semibold tracking-tight">{t('tenantSelect.noTenants.title')}</h1>
              <p className="text-sm text-muted-foreground" data-testid="no-tenant-access-message">
                {t('tenantSelect.noTenants.message')}
              </p>
            </div>
            {signedInAs ? (
              <div className="flex items-center gap-2 rounded-lg border border-border bg-muted/40 px-4 py-3 text-sm text-muted-foreground">
                <Info className="size-4 shrink-0" aria-hidden="true" />
                <span>
                  <Trans
                    {...literalTransValues}
                    i18nKey="tenantSelect.noTenants.signedInAs"
                    values={{ user: signedInAs }}
                    components={{ user: <span className="font-mono text-foreground" /> }}
                  />
                </span>
              </div>
            ) : null}
            <Button
              type="button"
              className="w-full text-xs font-semibold uppercase tracking-wider sm:w-auto"
              onClick={() => logout()}
              data-testid="back-to-login-button"
            >
              {t('tenantSelect.backToLogin')}
            </Button>
          </div>
        </div>
      </main>
    );
  }

  if (organizations.length === 1) {
    const tenant = organizations[0];
    return (
      <main className="flex min-h-screen items-center justify-center bg-background px-6 text-foreground">
        <div className="w-full max-w-md space-y-2">
          <h1 className="font-display text-2xl font-semibold tracking-tight">{t('tenantSelect.finalizing.title')}</h1>
          <p className="text-sm text-muted-foreground">
            {t('tenantSelect.finalizing.continuingInto', { tenant: tenant.name || tenant.alias })}
          </p>
        </div>
      </main>
    );
  }

  const selectedOrganization =
    organizations.find((organization) => organization.alias === selectedAlias) ?? organizations[0];

  return (
    <main className="flex min-h-screen items-center justify-center bg-background px-6 text-foreground">
      <div className="w-full max-w-md space-y-6 rounded-2xl border-t-4 border-t-primary bg-card p-8 shadow-lg">
        <div className="space-y-2">
          <h1 className="font-display text-3xl font-semibold tracking-tight">{t('tenantSelect.select.title')}</h1>
          <p className="text-sm text-muted-foreground">{t('tenantSelect.select.description')}</p>
        </div>
        <div className="space-y-4">
          <div className="space-y-1.5">
            <label className="text-xs font-semibold tracking-[0.04em] text-muted-foreground uppercase">
              {t('tenantSelect.select.tenantLabel')}
            </label>
            <Select value={selectedOrganization?.alias} onValueChange={setSelectedAlias}>
              <SelectTrigger
                data-testid="tenant-select-trigger"
                className="border-primary focus:border-primary focus:ring-primary/50"
              >
                <SelectValue placeholder={t('tenantSelect.select.placeholder')} />
              </SelectTrigger>
              <SelectContent>
                {organizations.map((organization) => {
                  const displayName = organization.name || organization.alias;
                  const showAlias = displayName !== organization.alias;
                  return (
                    <SelectItem
                      key={organization.alias}
                      value={organization.alias}
                      data-testid={`organization-option-${organization.alias}`}
                    >
                      {displayName}
                      {showAlias ? ` (${organization.alias})` : ''}
                    </SelectItem>
                  );
                })}
              </SelectContent>
            </Select>
          </div>
          <div className="flex justify-end">
            <Button
              type="button"
              variant="pill"
              size="pill"
              disabled={!selectedOrganization}
              onClick={() => selectedOrganization && finalizeTenantLogin(selectedOrganization)}
              data-testid="tenant-select-confirm-button"
              className="bg-primary text-primary-foreground hover:bg-primary/80"
            >
              {t('common.continue')}
            </Button>
          </div>
        </div>
      </div>
    </main>
  );
}
