"""Characterization pins (seam 5): what tenant-admin routes answer when the
active auth provider has no directory-admin capability.

Today nothing maps ``CapabilityNotSupported`` to an HTTP status, so it falls
through to the routes' handle_api_errors wrapper as ``500 internal_server_error``. The OIDC roadmap
(G16) changes this to 501; update these pins in that change.

The one place that does catch it today is the tenant switch re-mint, which
degrades to a cookie-only switch; that is already pinned
by test_switch_remint.py::test_remint_falls_back_to_cookie_only_for_unwired_switch_modes.
"""
from __future__ import annotations

import pytest

from m8flow_backend.auth import encode_auth_token
from m8flow_backend.auth.tenant_context import SELECTED_TENANT_COOKIE_NAME
from m8flow_backend.identity import ensure_membership, ensure_tenant, ensure_user, import_yaml, sync_groups
from m8flow_backend.integrations.auth.base.errors import CapabilityNotSupported
from m8flow_backend.integrations.auth.base.models import IssuerRef, TenantRef

_SERVICE = "https://example.test/realms/m8flow"


class _AuthOnlyProvider:
    """A provider that authenticates but offers no admin capability."""

    @property
    def directory_admin(self):
        raise CapabilityNotSupported("directory_admin")

    def default_tenant_ref(self) -> TenantRef:
        return TenantRef(alias="t1", name="t1")

    def default_issuer(self) -> IssuerRef:
        return IssuerRef(value="m8flow")


@pytest.fixture
def tenant_admin_token(client, db_session):
    from m8flow_core.services.authorization import ensure_v1_role

    tenant = ensure_tenant(db_session, tenant_id="t1", slug="t1")
    user = ensure_user(db_session, username="tadmin", service=_SERVICE, service_id="tadmin")
    ensure_membership(db_session, user, tenant)
    sync_groups(db_session, user=user, group_identifiers=["t1:tenant-admin"], tenant_id="t1")
    import_yaml(db_session, tenant_id="t1")
    ensure_v1_role(db_session, tenant_id="t1", role_name="user", user_ids=(user.id,))
    db_session.commit()
    client.set_cookie(SELECTED_TENANT_COOKIE_NAME, "t1")
    return encode_auth_token(user=user)


@pytest.fixture
def auth_only_provider(monkeypatch):
    provider = _AuthOnlyProvider()
    monkeypatch.setattr("m8flow_backend.services.tenant_role_service.get_auth_provider", lambda: provider)
    return provider


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/v1.0/m8flow/tenants/t1/members", None),
        ("GET", "/v1.0/m8flow/tenants/t1/groups", None),
        ("POST", "/v1.0/m8flow/tenants/t1/groups", {"name": "Designers"}),
    ],
)
def test_admin_route_without_directory_admin_capability_answers_500_internal_server_error(
    client, tenant_admin_token, auth_only_provider, method, path, body
):
    kwargs = {"headers": {"Authorization": f"Bearer {tenant_admin_token}"}}
    if body is not None:
        kwargs["json"] = body

    response = getattr(client, method.lower())(path, **kwargs)

    assert response.status_code == 500
    assert response.get_json() == {"error_code": "internal_server_error", "message": "An unexpected error occurred."}
