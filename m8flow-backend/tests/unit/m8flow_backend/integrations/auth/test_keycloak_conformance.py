"""KeycloakAuthProvider runs the AuthProvider conformance suite against the
shared ``FakeOidcIssuer`` (Keycloak URL layout, public issuer base plus a
back-channel base), the same harness the ``oidc`` and ``auth0`` providers use.

The only Keycloak-specific fake left is the one Admin API round trip
``set_active_tenant`` needs (find a user, write the active-tenant attribute).
The issuer reads that attribute back into ``m8flow_tenant_id`` at every mint,
so a refresh reflects the switch, as Keycloak's protocol mapper does. The
master-realm admin token fetch is monkeypatched away; exercising it isn't this
suite's job.
"""
from __future__ import annotations

from typing import Any

import pytest

from m8flow_backend.integrations.auth.keycloak.oidc import oidc_client
from m8flow_backend.integrations.auth.keycloak.provider import KeycloakAuthProvider
from m8flow_backend.integrations.auth.keycloak.settings import KeycloakSettings, reset_keycloak_settings
from m8flow_backend.integrations.auth.testing.conformance import OidcIssuerConformance
from m8flow_backend.integrations.auth.testing.fake_oidc_issuer import FakeOidcIssuer

_INTERNAL_BASE = "http://keycloak.internal"
_PUBLIC_BASE = "http://keycloak.public"
_REALM = "m8flow"
_CLIENT_ID = "m8flow-backend"
_SECRET = "test-secret"
_ACTIVE_TENANT_ATTRIBUTE = "m8flow_active_tenant"


class _Response:
    def __init__(self, payload: Any, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code
        self.ok = status_code < 400
        self.text = ""

    def raise_for_status(self) -> None:
        if not self.ok:
            import requests

            raise requests.HTTPError(f"http {self.status_code}")

    def json(self) -> Any:
        return self._payload


class _FakeUserAdmin:
    """The Admin API's user lookup and attribute update. A user exists once
    the issuer has minted a token for them."""

    users_url = f"{_INTERNAL_BASE}/admin/realms/{_REALM}/users"

    def __init__(self) -> None:
        self.attributes: dict[str, dict[str, str]] = {}

    def claims_for(self, username: str) -> dict[str, Any]:
        tenant = self.attributes.setdefault(username, {}).get(_ACTIVE_TENANT_ATTRIBUTE)
        return {"m8flow_tenant_id": tenant} if tenant else {}

    def get(self, url: str, params: Any = None, **kwargs: Any) -> _Response:
        assert url == self.users_url, url
        username = (params or {}).get("username")
        if username not in self.attributes:
            return _Response([])
        attributes = {key: [value] for key, value in self.attributes[username].items()}
        return _Response([{"id": f"id-{username}", "username": username, "attributes": attributes}])

    def put(self, url: str, json: Any = None, **kwargs: Any) -> _Response:
        username = url.removeprefix(f"{self.users_url}/id-")
        raw = (json or {}).get("attributes") or {}
        self.attributes[username] = {k: v[0] for k, v in raw.items() if isinstance(v, list) and v}
        return _Response({}, 204)


def _settings() -> KeycloakSettings:
    return KeycloakSettings(
        keycloak_url=_INTERNAL_BASE,
        keycloak_public_issuer_base=_PUBLIC_BASE,
        keycloak_admin_user="admin",
        keycloak_admin_password="admin-pw",
        shared_realm_name=_REALM,
        shared_realm_label="M8Flow Realm",
        default_organization_alias=_REALM,
        default_organization_name=_REALM,
        master_realm_name="master",
        realm_template_path="/dev/null",
        keycloak_default_groups_path="/dev/null",
        spoke_keystore_p12_path=None,
        spoke_keystore_password="",
        spoke_client_id=_CLIENT_ID,
        spoke_client_secret=_SECRET,
        master_client_secret=_SECRET,
        template_realm_name=_REALM,
    )


class TestKeycloakAuthProviderConformance(OidcIssuerConformance):
    # KeycloakAuthProvider supports every capability: nothing declined.
    declined_capabilities = frozenset()

    @pytest.fixture(autouse=True)
    def _setup(self, monkeypatch):
        reset_keycloak_settings()
        oidc_client.reset_cache()
        self.admin = _FakeUserAdmin()
        self.fake = FakeOidcIssuer(
            f"{_PUBLIC_BASE}/realms/{_REALM}",
            shape="keycloak",
            client_id=_CLIENT_ID,
            client_secret=_SECRET,
            internal_base=f"{_INTERNAL_BASE}/realms/{_REALM}",
            claims_for=self.admin.claims_for,
        )

        def _get(url, **kwargs):
            return self.admin.get(url, **kwargs) if url.startswith(self.admin.users_url) else self.fake.get(url, **kwargs)

        monkeypatch.setattr("requests.get", _get)
        monkeypatch.setattr("requests.post", self.fake.post)
        monkeypatch.setattr("requests.put", self.admin.put)
        monkeypatch.setattr(
            "m8flow_backend.integrations.auth.keycloak.admin_client.fetch_master_admin_token",
            lambda: "fake-admin-token",
        )
        self.provider = KeycloakAuthProvider(_settings())
        yield
        reset_keycloak_settings()
        oidc_client.reset_cache()

    def vendor_only_role_leaf(self) -> str | None:
        # The Keycloak organization group role_mapping.py translates to "tenant-admin".
        return "Administrators"

    def access_token_with_vendor_role_leaf(self, *, username: str, leaf: str) -> str:
        return self.fake.access_token(username, groups=[f"/{leaf}"])

    def access_token_with_multiple_memberships(self, *, username: str, tenant_refs) -> str:
        return self.fake.access_token(username, organization={ref.alias: {"id": ref.id} for ref in tenant_refs})
