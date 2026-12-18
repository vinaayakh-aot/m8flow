"""Subclassable pytest suite asserting the ``AuthProvider`` *contract* --
never any one provider's internals. A reviewer should be able to read every
``test_*`` method below without knowing what a Keycloak realm is.

Built by the auth-provider-seam wayfinder map, ticket 02. Subclass
``AuthProviderConformance``, override the hooks in the first half of the
class body, and leave every ``test_*`` method untouched. Both
``InMemoryAuthProvider`` (``testing/fake.py``, via
``test_fake_conformance.py``) and ``KeycloakAuthProvider`` (via
``test_keycloak_conformance.py``) run the identical suite -- that's the
forcing function: an abstraction with one implementation has no way to
notice it's leaking, which is how the map's twelve original bypasses
accumulated unseen.

Where a provider's own shape genuinely can't exercise a clause (no
vendor-role-leaf translation to demonstrate, no network dependency capable
of being unavailable), its hook opts out with ``pytest.skip`` rather than
this file quietly weakening the assertion for every provider.
"""
from __future__ import annotations

import time

import pytest

from m8flow_backend.integrations.auth.base.errors import (
    CapabilityNotSupported,
    ProviderUnavailable,
    TokenInvalid,
    UserNotFound,
)
from m8flow_backend.integrations.auth.base.models import IssuerRef, TenantRef, TrustDomain
from m8flow_backend.integrations.auth.base.provider import AuthProvider
from m8flow_backend.integrations.auth.core import AuthService, SwitchMode
from m8flow_backend.integrations.auth.testing.fake_oidc_issuer import FakeOidcIssuer

#: Every capability accessor AuthProvider exposes (auth-provider-seam
#: wayfinder map, ticket 13's split). A conforming provider either returns
#: something usable from each, or declines it with CapabilityNotSupported --
#: nothing else.
ALL_CAPABILITIES = ("user_admin", "tenant_admin", "group_admin", "role_admin", "directory_admin", "provisioning")

#: A username used throughout; conformance scenarios don't care about its
#: value, only that it's stable within one test.
_USERNAME = "conformance-user"


def _skip_unless_remint(provider: AuthProvider) -> None:
    """``set_active_tenant`` + ``refresh`` re-minting is the REMINT contract;
    a cookie-only or re-authorizing provider has no server-side active
    tenant to reflect, so those clauses do not apply to it."""
    if SwitchMode(provider.switch_mode) is not SwitchMode.REMINT:
        pytest.skip("only REMINT providers re-mint the active tenant on refresh")


class AuthProviderConformance:
    """Override every method above the divider; leave every ``test_*``
    method below it alone -- those are the contract, not the harness."""

    #: Capability accessor names this provider declines (raises
    #: CapabilityNotSupported for). Empty by default -- a provider that
    #: supports everything (Keycloak) doesn't override this.
    declined_capabilities: frozenset[str] = frozenset()

    def build_provider(self) -> AuthProvider:
        """A fresh, ready-to-use provider instance, constructed with
        explicit settings (never bare env reads -- port surface decision 5)."""
        raise NotImplementedError

    def issuer(self) -> IssuerRef:
        """The issuer scenarios run against. Default: the provider's own
        default_issuer() -- override only if a provider's default issuer
        can't itself run the round trip."""
        return self.build_provider().default_issuer()

    def issue_authorization_code(self, *, username: str) -> str:
        """A one-time authorization code that ``exchange_code`` can redeem
        for ``username``, as if that user had just completed login at the
        real (or fake) IdP's hosted login page."""
        raise NotImplementedError

    def tampered_access_token(self, *, username: str) -> str:
        """A syntactically-plausible access token that must fail
        verification -- a bad signature for a real provider, an unrecognized
        opaque string for the fake. Either way, verify_token must reject it
        with TokenInvalid, never a vendor-specific exception."""
        raise NotImplementedError

    def expired_access_token(self, *, username: str) -> str:
        """A well-formed access token whose expiry has already passed."""
        raise NotImplementedError

    def wrong_issuer_access_token(self, *, username: str) -> str:
        """A well-formed, correctly-signed access token from an issuer this
        provider does not trust."""
        raise NotImplementedError

    def vendor_only_role_leaf(self) -> str | None:
        """A raw vendor role/group leaf name (e.g. Keycloak's
        "Administrators") this provider's claims-mapping code translates
        into a neutral role name -- or None if the provider has no such
        translation to demonstrate (the fake: it never ingests vendor-shaped
        role data in the first place, so there's nothing to mistranslate)."""
        return None

    def access_token_with_vendor_role_leaf(self, *, username: str, leaf: str) -> str:
        """An access token carrying ``leaf`` in whatever vendor-shaped claim
        this provider's claims-mapping code translates from. Only called
        when ``vendor_only_role_leaf`` returns non-None."""
        raise NotImplementedError

    def access_token_with_multiple_memberships(self, *, username: str, tenant_refs) -> str:
        """An access token for a user who belongs to every tenant in
        ``tenant_refs`` (each a ``TenantRef``), verifying to a
        ``VerifiedClaims.memberships`` entry per tenant."""
        raise NotImplementedError

    def trigger_provider_unavailable(self) -> None:
        """Exercise a codepath that should raise ProviderUnavailable, and
        assert it (e.g. ``with pytest.raises(ProviderUnavailable): ...``).
        Default: skip -- not every provider has a network dependency capable
        of being unavailable (the fake never does)."""
        pytest.skip("provider has no network dependency to simulate unavailability with")

    # ------------------------------------------------------------------
    # The contract. Do not override anything below this line.
    # ------------------------------------------------------------------

    def test_login_to_refresh_round_trip_uses_only_neutral_types(self):
        provider = self.build_provider()
        issuer = self.issuer()

        login_url = provider.build_login_url(redirect_uri="https://app.example/cb", state="s", issuer=issuer)
        assert isinstance(login_url, str) and login_url

        code = self.issue_authorization_code(username=_USERNAME)
        tokens = provider.exchange_code(code=code, redirect_uri="https://app.example/cb", issuer=issuer)
        assert tokens.access_token

        claims = provider.verify_token(tokens.access_token)
        assert claims.username == _USERNAME

        assert tokens.refresh_token, "exchange_code must return a refresh_token to continue the round trip"
        refreshed = provider.refresh(refresh_token=tokens.refresh_token, issuer=issuer)
        assert refreshed.access_token
        refreshed_claims = provider.verify_token(refreshed.access_token)
        assert refreshed_claims.username == _USERNAME

        logout_url = provider.build_logout_url(issuer=issuer, redirect_uri="https://app.example/")
        assert isinstance(logout_url, str) and logout_url

    def test_verify_token_rejects_bad_signature(self):
        provider = self.build_provider()
        token = self.tampered_access_token(username=_USERNAME)
        with pytest.raises(TokenInvalid):
            provider.verify_token(token)

    def test_verify_token_rejects_wrong_issuer(self):
        provider = self.build_provider()
        token = self.wrong_issuer_access_token(username=_USERNAME)
        with pytest.raises(TokenInvalid):
            provider.verify_token(token)

    def test_verify_token_rejects_expired_token(self):
        provider = self.build_provider()
        token = self.expired_access_token(username=_USERNAME)
        with pytest.raises(TokenInvalid):
            provider.verify_token(token)

    def test_get_user_raises_neutral_error_for_unknown_username(self):
        provider = self.build_provider()
        with pytest.raises(UserNotFound):
            provider.get_user(username="does-not-exist-anywhere", issuer=self.issuer())

    def test_provider_unavailable_is_neutral(self):
        self.trigger_provider_unavailable()

    def test_capability_accessors_match_declared_support(self):
        provider = self.build_provider()
        for name in ALL_CAPABILITIES:
            if name in self.declined_capabilities:
                with pytest.raises(CapabilityNotSupported):
                    getattr(provider, name)
            else:
                assert getattr(provider, name) is not None

    def test_verified_claims_never_carry_vendor_only_role_leaves(self):
        leaf = self.vendor_only_role_leaf()
        if leaf is None:
            pytest.skip("provider has no vendor role-leaf translation to verify")
        provider = self.build_provider()
        token = self.access_token_with_vendor_role_leaf(username=_USERNAME, leaf=leaf)
        claims = provider.verify_token(token)
        assert leaf not in claims.roles

    def test_set_active_tenant_then_refresh_reflects_the_new_tenant(self):
        provider = self.build_provider()
        _skip_unless_remint(provider)
        issuer = self.issuer()
        code = self.issue_authorization_code(username=_USERNAME)
        tokens = provider.exchange_code(code=code, redirect_uri="https://app.example/cb", issuer=issuer)

        provider.set_active_tenant(username=_USERNAME, tenant_id="tenant-xyz")
        refreshed = provider.refresh(refresh_token=tokens.refresh_token, issuer=issuer)
        claims = provider.verify_token(refreshed.access_token)

        assert claims.active_tenant_ref is not None
        assert claims.active_tenant_ref.id == "tenant-xyz" or claims.active_tenant_ref.alias == "tenant-xyz"

    def test_clear_active_tenant_then_refresh_no_longer_reflects_the_old_tenant(self):
        """Logout must not let the next login's token silently resume the
        previous session's tenant (multi-tenant users must always see the
        tenant selector again)."""
        provider = self.build_provider()
        _skip_unless_remint(provider)
        issuer = self.issuer()
        code = self.issue_authorization_code(username=_USERNAME)
        tokens = provider.exchange_code(code=code, redirect_uri="https://app.example/cb", issuer=issuer)

        provider.set_active_tenant(username=_USERNAME, tenant_id="tenant-xyz")
        provider.clear_active_tenant(username=_USERNAME)
        refreshed = provider.refresh(refresh_token=tokens.refresh_token, issuer=issuer)
        claims = provider.verify_token(refreshed.access_token)

        assert claims.active_tenant_ref is None

    def test_verified_claims_memberships_carries_every_tenant(self):
        """auth-provider-seam wayfinder map, ticket 10: request-time tenant
        resolution (auth/bind.py, services/tenant_management_authorization.py)
        reads VerifiedClaims.memberships to know every tenant a request's
        session may touch -- a provider that only surfaces one membership,
        or drops the tenant id/alias, silently breaks that boundary check."""
        provider = self.build_provider()
        tenant_refs = [TenantRef(id="multi-a", alias="multi-a"), TenantRef(id="multi-b", alias="multi-b")]
        token = self.access_token_with_multiple_memberships(username=_USERNAME, tenant_refs=tenant_refs)
        claims = provider.verify_token(token)

        seen_ids = {membership.tenant_ref.id for membership in claims.memberships}
        seen_aliases = {membership.tenant_ref.alias for membership in claims.memberships}
        for ref in tenant_refs:
            assert ref.id in seen_ids
            assert ref.alias in seen_aliases

    # --- authProvider-analysis redesign: flows owned by AuthService --------

    def test_switch_mode_is_a_declared_known_mode(self):
        assert SwitchMode(self.build_provider().switch_mode) in set(SwitchMode)

    def test_verified_tokens_have_a_known_trust_domain(self):
        provider = self.build_provider()
        issuer = self.issuer()
        code = self.issue_authorization_code(username=_USERNAME)
        tokens = provider.exchange_code(code=code, redirect_uri="https://app.example/cb", issuer=issuer)
        claims = provider.verify_token(tokens.access_token)
        assert AuthService(provider).trust_domain(claims) in set(TrustDomain)
        # A user login through the default issuer is never a platform session.
        assert AuthService(provider).is_platform_session(claims) is False

    def test_service_switch_tenant_follows_the_declared_switch_mode(self):
        provider = self.build_provider()
        issuer = self.issuer()
        code = self.issue_authorization_code(username=_USERNAME)
        tokens = provider.exchange_code(code=code, redirect_uri="https://app.example/cb", issuer=issuer)
        service = AuthService(provider)
        outcome = service.switch_tenant(
            username=_USERNAME, tenant_id="tenant-xyz", refresh_token=tokens.refresh_token, issuer=issuer
        )
        assert outcome.mode is service.switch_mode
        if service.switch_mode is SwitchMode.REAUTHORIZE:
            # The token can't carry another tenant: the host signs in again.
            assert outcome.tokens is None
            assert outcome.reauthorize_tenant is not None and outcome.reauthorize_tenant.id == "tenant-xyz"
            return
        if service.switch_mode is not SwitchMode.REMINT:
            # Cookie-only (or a mode not wired yet): nothing changes at the IdP.
            assert outcome.tokens is None and outcome.reauthorize_tenant is None
            return
        assert outcome.tokens is not None
        claims = provider.verify_token(outcome.tokens.access_token)
        assert claims.active_tenant_ref is not None
        assert "tenant-xyz" in {claims.active_tenant_ref.id, claims.active_tenant_ref.alias}

    def test_service_capabilities_match_declared_support(self):
        capabilities = AuthService(self.build_provider()).capabilities()
        assert set(capabilities) == set(ALL_CAPABILITIES)
        for name in ALL_CAPABILITIES:
            assert capabilities[name] is (name not in self.declined_capabilities)


class OidcIssuerConformance(AuthProviderConformance):
    """``AuthProviderConformance`` for a provider built on the OIDC engine and
    tested against a ``FakeOidcIssuer``. Set ``self.fake`` (the issuer) and
    ``self.provider`` in an autouse fixture, with the fake's ``get`` / ``post``
    patched over ``requests``; the token hooks below come for free. Override
    ``access_token_with_multiple_memberships`` (where your IdP puts tenants)
    and anything your provider does differently."""

    fake: FakeOidcIssuer
    provider: AuthProvider

    def build_provider(self) -> AuthProvider:
        return self.provider

    def issue_authorization_code(self, *, username: str) -> str:
        return self.fake.issue_code(username)

    def tampered_access_token(self, *, username: str) -> str:
        from cryptography.hazmat.primitives.asymmetric import rsa

        other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        claims = {"iss": self.fake.issuer, "sub": "x", "aud": self.fake.audience, "exp": int(time.time()) + 60}
        return self.fake.sign(claims, key=other_key)

    def expired_access_token(self, *, username: str) -> str:
        # Past any clock leeway a provider allows (the generic provider: 60 s).
        now = int(time.time())
        return self.fake.access_token(username, exp=now - 600, iat=now - 4200)

    def wrong_issuer_access_token(self, *, username: str) -> str:
        return self.fake.access_token(username, iss="https://evil.example/")

    def trigger_provider_unavailable(self) -> None:
        import requests

        def _down(*args, **kwargs):
            raise requests.ConnectionError("idp down")

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr("requests.get", _down)
            # The fixture builds a provider per test, so no signing key is cached.
            with pytest.raises(ProviderUnavailable):
                self.provider.verify_token(self.fake.access_token("someone"))


class DirectoryAdminConformance:
    """The ``SupportsDirectoryAdmin`` contract, the interface the tenant
    administration pages use. Subclass it for a provider whose
    ``directory_admin`` is supported, override the hooks, and leave every
    ``test_*`` method alone.

    It pins the rules every directory must agree on, whatever the IdP calls
    them: a new tenant has the default groups, roles are granted through
    those groups, and an unknown user has no memberships rather than an
    error."""

    #: The neutral role each default group grants (from ``base/roles.py``).
    default_role = "editor"

    def directory(self):
        """The provider's ``directory_admin``."""
        raise NotImplementedError

    def seed_user(self, username: str) -> None:
        """Make ``username`` exist in the IdP's user store, outside any tenant."""
        raise NotImplementedError

    # --- the contract --------------------------------------------------------

    def _new_tenant(self, alias: str = "conformance-co"):
        return self.directory().create_tenant(alias=alias, name="Conformance Co")

    def test_create_tenant_round_trips_through_get_and_update(self):
        from m8flow_backend.integrations.auth.base.errors import TenantNotFound

        tenant = self._new_tenant()
        assert tenant.ref.id, "a created tenant has a stable id"
        assert tenant.ref.alias == "conformance-co"
        assert self.directory().get_tenant(TenantRef(id=tenant.ref.id)).ref.same_tenant_as(tenant.ref)

        renamed = self.directory().update_tenant(TenantRef(id=tenant.ref.id), name="Renamed Co")
        assert renamed.display_name == "Renamed Co"

        self.directory().delete_tenant(TenantRef(id=tenant.ref.id))
        with pytest.raises(TenantNotFound):
            self.directory().get_tenant(TenantRef(id=tenant.ref.id))

    def test_a_new_tenant_has_every_default_group_granting_its_role(self):
        from m8flow_backend.integrations.auth.base.roles import DEFAULT_GROUP_FOR_TENANT_ROLE

        tenant = self._new_tenant()
        groups = {group.identifier: group for group in self.directory().list_groups(tenant.ref)}
        for role, group_name in DEFAULT_GROUP_FOR_TENANT_ROLE.items():
            assert group_name in groups, f"missing default group {group_name!r}"
            assert role in self.directory().roles_for_group(groups[group_name])

    def test_ensure_default_groups_is_idempotent(self):
        tenant = self._new_tenant()
        first = sorted(group.identifier for group in self.directory().ensure_default_groups(tenant.ref))
        second = sorted(group.identifier for group in self.directory().ensure_default_groups(tenant.ref))
        assert first == second
        assert sorted({g.identifier for g in self.directory().list_groups(tenant.ref)}) == sorted(set(first))

    def test_members_are_added_listed_and_removed(self):
        tenant = self._new_tenant()
        self.seed_user("member-1")
        membership = self.directory().add_member(username="member-1", tenant_ref=tenant.ref)
        assert membership.tenant_ref.shares_identifier_with(tenant.ref)
        assert self.directory().get_member(username="member-1", tenant_ref=tenant.ref).username == "member-1"
        assert "member-1" in [u.username for u in self.directory().list_members(tenant_ref=tenant.ref)]

        self.directory().remove_member(username="member-1", tenant_ref=tenant.ref)
        with pytest.raises(UserNotFound):
            self.directory().get_member(username="member-1", tenant_ref=tenant.ref)

    def test_assigning_a_role_grants_it_through_the_default_group(self):
        from m8flow_backend.integrations.auth.base.roles import DEFAULT_GROUP_FOR_TENANT_ROLE

        tenant = self._new_tenant()
        self.seed_user("member-2")
        self.directory().add_member(username="member-2", tenant_ref=tenant.ref)

        granted = self.directory().assign_roles(
            username="member-2", tenant_ref=tenant.ref, roles=[self.default_role, "not-a-role"]
        )
        assert granted.roles == [self.default_role], "assign_roles reports the normalized roles it granted"

        group_name = DEFAULT_GROUP_FOR_TENANT_ROLE[self.default_role]
        member_groups = [g.identifier for g in self.directory().list_member_groups(username="member-2", tenant_ref=tenant.ref)]
        assert group_name in member_groups
        (membership,) = [
            m for m in self.directory().list_memberships(username="member-2") if m.tenant_ref.shares_identifier_with(tenant.ref)
        ]
        assert self.default_role in membership.roles
        assert group_name in membership.groups

        self.directory().remove_roles(username="member-2", tenant_ref=tenant.ref, roles=[self.default_role])
        member_groups = [g.identifier for g in self.directory().list_member_groups(username="member-2", tenant_ref=tenant.ref)]
        assert group_name not in member_groups

    def test_set_group_roles_is_what_roles_for_group_reports(self):
        tenant = self._new_tenant()
        group = self.directory().create_group(tenant.ref, identifier="Custom")
        updated = self.directory().set_group_roles(group, roles=["reviewer", "viewer"])
        assert sorted(self.directory().roles_for_group(updated)) == ["reviewer", "viewer"]

    def test_an_unknown_user_has_no_memberships(self):
        assert self.directory().list_memberships(username="nobody-at-all") == []

    def test_an_unknown_member_or_tenant_raises_neutral_errors(self):
        from m8flow_backend.integrations.auth.base.errors import TenantNotFound

        tenant = self._new_tenant()
        with pytest.raises(UserNotFound):
            self.directory().get_member(username="nobody-at-all", tenant_ref=tenant.ref)
        with pytest.raises(TenantNotFound):
            self.directory().get_tenant(TenantRef(id="no-such-tenant"))
