"""The generic, configuration-only ``oidc`` provider runs the same
``AuthProviderConformance`` suite as Keycloak and the in-memory fake, against
a ``FakeOidcIssuer`` with non-Keycloak (Okta-shaped) URLs and claims. This is
the "second real implementation" the auth-provider gap report (G5) asks for.
"""
from __future__ import annotations

import pytest

from m8flow_backend.integrations.auth.oidc.claims import ClaimMapping
from m8flow_backend.integrations.auth.oidc.provider import OidcProvider
from m8flow_backend.integrations.auth.oidc.settings import IssuerConfig, OidcSettings
from m8flow_backend.integrations.auth.base.models import TenantRef
from m8flow_backend.integrations.auth.testing.conformance import ALL_CAPABILITIES, OidcIssuerConformance
from m8flow_backend.integrations.auth.testing.fake_oidc_issuer import FakeOidcIssuer

_ISSUER = "https://acme.okta.example/oauth2/default"


class TestOidcProviderConformance(OidcIssuerConformance):
    declined_capabilities = frozenset(ALL_CAPABILITIES)

    @pytest.fixture(autouse=True)
    def _fake_issuer(self, monkeypatch):
        self.fake = FakeOidcIssuer(_ISSUER, shape="okta")
        monkeypatch.setattr("requests.get", self.fake.get)
        monkeypatch.setattr("requests.post", self.fake.post)
        self.provider = OidcProvider(
            OidcSettings(
                issuers=(
                    IssuerConfig(
                        key="default",
                        issuer=_ISSUER,
                        client_id=self.fake.client_id,
                        client_secret=self.fake.client_secret,
                        audiences=(self.fake.audience,),
                    ),
                ),
                claims=ClaimMapping(
                    tenant_claim="orgs", role_claims=("roles",), role_map={"Okta-Admins": "tenant-admin"}
                ),
                default_tenant=TenantRef(alias="m8flow", name="m8flow"),
            )
        )

    def access_token_with_multiple_memberships(self, *, username: str, tenant_refs) -> str:
        return self.fake.access_token(username, orgs=[{"id": ref.id, "alias": ref.alias} for ref in tenant_refs])

    def vendor_only_role_leaf(self) -> str | None:
        return "Okta-Admins"

    def access_token_with_vendor_role_leaf(self, *, username: str, leaf: str) -> str:
        return self.fake.access_token(username, roles=[leaf])
