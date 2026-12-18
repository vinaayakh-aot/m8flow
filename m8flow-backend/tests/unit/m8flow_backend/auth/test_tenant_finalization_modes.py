"""Route-level pins for tenant finalization (``GET /v1.0/login?tenant=...&
tenant_finalization=1``) across every switch mode, plus logout's
active-tenant cleanup.

These tests drive the real ``/v1.0/login`` and ``/v1.0/logout`` routes with a
duck-typed provider, so they keep passing whichever module owns the flow.
"""
from __future__ import annotations

import base64
import json
import pytest

from m8flow_backend.auth.tenant_context import SELECTED_TENANT_COOKIE_NAME
from m8flow_backend.integrations.auth.base.errors import AuthProviderError, CapabilityNotSupported
from m8flow_backend.integrations.auth.base.models import (
    IssuerRef,
    Membership,
    SwitchMode,
    TenantRef,
    TokenSet,
    TrustDomain,
    VerifiedClaims,
)

_REDIRECT = "http://localhost:6853/"
_ISSUER_VALUE = "shared"
_AUTHORIZE = "https://idp.example/authorize"


def _rs256_shaped_token(payload: dict) -> str:
    """A token whose header names RS256, so ``decode_auth_token`` routes it to
    the provider's ``verify_token`` (the fake never checks the signature)."""

    def part(value: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    return f"{part({'alg': 'RS256', 'typ': 'JWT'})}.{part(payload)}.c2ln"


class _Provider:
    """Duck-typed provider: verifies any token to ``claims``; the directory
    returns ``directory``; the switch mode is configurable."""

    def __init__(
        self,
        *,
        claims: VerifiedClaims,
        directory: list[Membership],
        switch_mode: SwitchMode,
        refreshed: TokenSet | None = None,
        tenant_login_error: Exception | None = None,
    ) -> None:
        self.claims = claims
        self.directory = directory
        self.switch_mode = switch_mode
        self.refreshed = refreshed
        self.tenant_login_error = tenant_login_error
        self.set_active_tenant_calls: list[tuple[str, str]] = []
        self.refresh_calls: list[str] = []
        self.cleared: list[str] = []

    def verify_token(self, token: str) -> VerifiedClaims:
        del token
        return self.claims

    def list_memberships(self, *, username: str) -> list[Membership]:
        del username
        return list(self.directory)

    def default_issuer(self) -> IssuerRef:
        return IssuerRef(value=_ISSUER_VALUE)

    def default_tenant_ref(self) -> TenantRef:
        return TenantRef(alias="t1")

    def set_active_tenant(self, *, username: str, tenant_id: str) -> None:
        self.set_active_tenant_calls.append((username, tenant_id))

    def clear_active_tenant(self, *, username: str) -> None:
        self.cleared.append(username)

    def refresh(self, *, refresh_token: str, issuer: IssuerRef) -> TokenSet:
        del issuer
        self.refresh_calls.append(refresh_token)
        if self.refreshed is None:
            raise AuthProviderError("refresh failed")
        return self.refreshed

    def build_tenant_login_url(self, *, redirect_uri: str, state: str, issuer: IssuerRef, tenant_ref: TenantRef) -> str:
        del redirect_uri, state, issuer
        if self.tenant_login_error is not None:
            raise self.tenant_login_error
        return f"{_AUTHORIZE}?organization={tenant_ref.alias}"

    def build_logout_url(self, *, issuer: IssuerRef, redirect_uri: str | None = None, id_token_hint=None) -> str:
        del issuer, id_token_hint
        return redirect_uri or _REDIRECT


def _claims(*, active: TenantRef | None = None, username: str | None = "editor") -> VerifiedClaims:
    return VerifiedClaims(
        subject="sub-editor",
        issuer="https://idp.example/",
        username=username,
        email="editor@example.test",
        roles=[],
        memberships=[Membership(tenant_ref=TenantRef(id="t1", alias="t1"))],
        active_tenant_ref=active,
        jwt_claims={"sub": "sub-editor"},
        issuer_key="shared-key",
        trust_domain=TrustDomain.SHARED,
        memberships_complete=False,
    )


_DIRECTORY = [
    Membership(tenant_ref=TenantRef(id="t1", alias="t1"), roles=["editor"], groups=["Designers"]),
    Membership(tenant_ref=TenantRef(id="t2", alias="t2"), roles=["reviewer"], groups=["Approvers"]),
]


def _install(monkeypatch, provider) -> None:
    for target in (
        "m8flow_backend.integrations.auth.get_auth_provider",
        "m8flow_backend.routes.login_controller.get_auth_provider",
    ):
        monkeypatch.setattr(target, lambda: provider)


@pytest.fixture
def tenants(db_session):
    from m8flow_backend.identity import ensure_tenant

    ensure_tenant(db_session, tenant_id="t1", slug="t1", name="Tenant 1")
    ensure_tenant(db_session, tenant_id="t2", slug="t2", name="Tenant 2")
    db_session.commit()


def _finalize(client, tenant: str = "t2", *, refresh_token: str | None = "old-rt"):
    client.set_cookie("access_token", _rs256_shaped_token({"sub": "sub-editor"}))
    client.set_cookie("authentication_identifier", _ISSUER_VALUE)
    if refresh_token:
        client.set_cookie("refresh_token", refresh_token)
    return client.get(
        "/v1.0/login",
        query_string={"redirect_url": _REDIRECT, "tenant": tenant, "tenant_finalization": "1"},
    )


def _set_cookies(response) -> list[str]:
    return response.headers.getlist("Set-Cookie")


def _has_cookie(response, name: str, value: str | None = None) -> bool:
    prefix = f"{name}={value}" if value is not None else f"{name}="
    return any(header.startswith(prefix) for header in _set_cookies(response))


# --- REMINT -----------------------------------------------------------------


def test_remint_finalization_writes_active_tenant_and_sets_new_token_cookies(client, tenants, monkeypatch):
    provider = _Provider(
        claims=_claims(),
        directory=_DIRECTORY,
        switch_mode=SwitchMode.REMINT,
        refreshed=TokenSet(access_token="new-at", refresh_token="new-rt", id_token="new-it"),
    )
    _install(monkeypatch, provider)

    response = _finalize(client)

    assert response.status_code == 302
    assert response.headers["Location"] == _REDIRECT
    assert provider.set_active_tenant_calls == [("editor", "t2")]
    assert provider.refresh_calls == ["old-rt"]
    assert _has_cookie(response, "access_token", "new-at")
    assert _has_cookie(response, SELECTED_TENANT_COOKIE_NAME, "t2")


def test_remint_failure_still_switches_the_cookie(client, tenants, monkeypatch):
    provider = _Provider(claims=_claims(), directory=_DIRECTORY, switch_mode=SwitchMode.REMINT, refreshed=None)
    _install(monkeypatch, provider)

    response = _finalize(client)

    assert response.status_code == 302
    assert response.headers["Location"] == _REDIRECT
    assert not _has_cookie(response, "access_token")
    assert _has_cookie(response, SELECTED_TENANT_COOKIE_NAME, "t2")


def test_remint_without_refresh_token_switches_the_cookie_only(client, tenants, monkeypatch):
    provider = _Provider(
        claims=_claims(), directory=_DIRECTORY, switch_mode=SwitchMode.REMINT, refreshed=TokenSet(access_token="x")
    )
    _install(monkeypatch, provider)

    response = _finalize(client, refresh_token=None)

    assert response.status_code == 302
    assert provider.refresh_calls == []
    assert not _has_cookie(response, "access_token")
    assert _has_cookie(response, SELECTED_TENANT_COOKIE_NAME, "t2")


# --- COOKIE_ONLY ------------------------------------------------------------


def test_cookie_only_finalization_never_touches_the_provider_session(client, tenants, monkeypatch):
    provider = _Provider(
        claims=_claims(), directory=_DIRECTORY, switch_mode=SwitchMode.COOKIE_ONLY, refreshed=TokenSet(access_token="x")
    )
    _install(monkeypatch, provider)

    response = _finalize(client)

    assert response.status_code == 302
    assert response.headers["Location"] == _REDIRECT
    assert provider.set_active_tenant_calls == []
    assert provider.refresh_calls == []
    assert not _has_cookie(response, "access_token")
    assert _has_cookie(response, SELECTED_TENANT_COOKIE_NAME, "t2")


# --- REAUTHORIZE ------------------------------------------------------------


def test_reauthorize_finalization_redirects_to_the_tenant_login(client, tenants, monkeypatch):
    provider = _Provider(claims=_claims(active=TenantRef(id="t1", alias="t1")), directory=_DIRECTORY,
                         switch_mode=SwitchMode.REAUTHORIZE)
    _install(monkeypatch, provider)

    response = _finalize(client)

    assert response.status_code == 302
    assert response.headers["Location"] == f"{_AUTHORIZE}?organization=t2"
    assert provider.refresh_calls == []
    assert _has_cookie(response, SELECTED_TENANT_COOKIE_NAME, "t2")
    assert any(header.startswith("m8flow_oauth_nonce_") for header in _set_cookies(response))


def test_reauthorize_is_skipped_when_the_token_is_already_for_the_tenant(client, tenants, monkeypatch):
    provider = _Provider(claims=_claims(active=TenantRef(id="t2", alias="t2")), directory=_DIRECTORY,
                         switch_mode=SwitchMode.REAUTHORIZE)
    _install(monkeypatch, provider)

    response = _finalize(client)

    assert response.status_code == 302
    assert response.headers["Location"] == _REDIRECT
    assert _has_cookie(response, SELECTED_TENANT_COOKIE_NAME, "t2")


@pytest.mark.parametrize("error", [CapabilityNotSupported("no tenant login"), AuthProviderError("idp down")])
def test_reauthorize_falls_back_to_a_cookie_switch_when_the_url_is_unavailable(client, tenants, monkeypatch, error):
    provider = _Provider(claims=_claims(), directory=_DIRECTORY, switch_mode=SwitchMode.REAUTHORIZE,
                         tenant_login_error=error)
    _install(monkeypatch, provider)

    response = _finalize(client)

    assert response.status_code == 302
    assert response.headers["Location"] == _REDIRECT
    assert _has_cookie(response, SELECTED_TENANT_COOKIE_NAME, "t2")


# --- REAUTHENTICATE (declared, not wired) -----------------------------------


def test_reauthenticate_finalization_degrades_to_a_cookie_switch(client, tenants, monkeypatch):
    provider = _Provider(claims=_claims(), directory=_DIRECTORY, switch_mode=SwitchMode.REAUTHENTICATE,
                         refreshed=TokenSet(access_token="x"))
    _install(monkeypatch, provider)

    response = _finalize(client)

    assert response.status_code == 302
    assert response.headers["Location"] == _REDIRECT
    assert provider.refresh_calls == []
    assert _has_cookie(response, SELECTED_TENANT_COOKIE_NAME, "t2")


# --- shared rules -----------------------------------------------------------


def test_finalization_refuses_a_tenant_outside_the_directory(client, db_session, tenants, monkeypatch):
    from m8flow_backend.identity import ensure_tenant

    ensure_tenant(db_session, tenant_id="t3", slug="t3")
    db_session.commit()
    provider = _Provider(claims=_claims(), directory=_DIRECTORY, switch_mode=SwitchMode.REMINT)
    _install(monkeypatch, provider)

    response = _finalize(client, tenant="t3")

    assert response.status_code == 403
    assert response.get_json()["error_code"] == "tenant_not_available"


def test_directory_enrichment_keeps_every_verified_claim_field(client, tenants, monkeypatch):
    """Finalization swaps in the directory's memberships, and must keep every
    other verified field (trust domain, issuer key, token tenant, ...)."""
    provider = _Provider(
        claims=_claims(active=TenantRef(id="t1", alias="t1")),
        directory=_DIRECTORY,
        switch_mode=SwitchMode.COOKIE_ONLY,
    )
    _install(monkeypatch, provider)
    seen: list[VerifiedClaims] = []

    def _capture(session, *, user, decoded, tenant_id):
        from flask import g

        del session, user, decoded, tenant_id
        seen.append(g.verified_claims)

    monkeypatch.setattr("m8flow_backend.auth.sync_groups_from_token", _capture)

    response = _finalize(client)

    assert response.status_code == 302
    claims = seen[-1]
    assert [m.tenant_ref.id for m in claims.memberships] == ["t1", "t2"]
    assert claims.trust_domain is TrustDomain.SHARED
    assert claims.issuer_key == "shared-key"
    assert claims.active_tenant_ref == TenantRef(id="t1", alias="t1")


# --- logout -----------------------------------------------------------------


def test_logout_clears_the_active_tenant_for_the_verified_username(client, monkeypatch):
    """The username comes from the verified claims, not a vendor claim name:
    this token carries no ``preferred_username`` at all."""
    provider = _Provider(claims=_claims(username="editor"), directory=[], switch_mode=SwitchMode.REMINT)
    _install(monkeypatch, provider)

    response = client.get(
        "/v1.0/logout",
        query_string={"redirect_url": _REDIRECT, "id_token": _rs256_shaped_token({"sub": "sub-editor"})},
    )

    assert response.status_code == 302
    assert provider.cleared == ["editor"]
    assert _has_cookie(response, SELECTED_TENANT_COOKIE_NAME)


def test_logout_skips_cleanup_without_a_username(client, monkeypatch):
    provider = _Provider(claims=_claims(username=None), directory=[], switch_mode=SwitchMode.REMINT)
    _install(monkeypatch, provider)

    response = client.get(
        "/v1.0/logout",
        query_string={"redirect_url": _REDIRECT, "id_token": _rs256_shaped_token({"sub": "sub-editor"})},
    )

    assert response.status_code == 302
    assert provider.cleared == []
