"""The generic, configuration-only ``oidc`` provider runs the same
``AuthProviderConformance`` suite as Keycloak and the in-memory fake, against
a ``FakeOidcIssuer`` with non-Keycloak (Okta-shaped) URLs and claims. This is
the "second real implementation" the auth-provider gap report (G5) asks for.
"""
from __future__ import annotations

import time

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from m8flow_backend.integrations.auth.base.errors import ProviderUnavailable
from m8flow_backend.integrations.auth.base.models import IssuerRef, TenantRef
from m8flow_backend.integrations.auth.oidc.claims import ClaimMapping
from m8flow_backend.integrations.auth.oidc.provider import OidcProvider
from m8flow_backend.integrations.auth.oidc.settings import IssuerConfig, OidcSettings
from m8flow_backend.integrations.auth.testing.conformance import ALL_CAPABILITIES, AuthProviderConformance
from m8flow_backend.integrations.auth.testing.fake_oidc_issuer import FakeOidcIssuer

_ISSUER = "https://acme.okta.example/oauth2/default"


class TestOidcProviderConformance(AuthProviderConformance):
    declined_capabilities = frozenset(ALL_CAPABILITIES)

    @pytest.fixture(autouse=True)
    def _fake_issuer(self, monkeypatch):
        self.fake = FakeOidcIssuer(_ISSUER, shape="okta")
        self._monkeypatch = monkeypatch
        monkeypatch.setattr("requests.get", self.fake.get)
        monkeypatch.setattr("requests.post", self.fake.post)
        self._provider = OidcProvider(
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

    def build_provider(self):
        return self._provider

    def issuer(self) -> IssuerRef:
        return IssuerRef(value="default")

    def issue_authorization_code(self, *, username: str) -> str:
        return self.fake.issue_code(username)

    def tampered_access_token(self, *, username: str) -> str:
        other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        return self.fake.sign(
            {"iss": _ISSUER, "sub": "x", "aud": self.fake.audience, "exp": int(time.time()) + 60},
            key=other_key,
        )

    def expired_access_token(self, *, username: str) -> str:
        # Past the default 60 s leeway.
        return self.fake.access_token(username, exp=int(time.time()) - 600, iat=int(time.time()) - 4200)

    def wrong_issuer_access_token(self, *, username: str) -> str:
        return self.fake.access_token(username, iss="https://evil.example/oauth2/default")

    def access_token_with_multiple_memberships(self, *, username: str, tenant_refs) -> str:
        return self.fake.access_token(username, orgs=[{"id": ref.id, "alias": ref.alias} for ref in tenant_refs])

    def vendor_only_role_leaf(self) -> str | None:
        return "Okta-Admins"

    def access_token_with_vendor_role_leaf(self, *, username: str, leaf: str) -> str:
        return self.fake.access_token(username, roles=[leaf])

    def trigger_provider_unavailable(self) -> None:
        import requests

        def _down(*args, **kwargs):
            raise requests.ConnectionError("idp down")

        self._monkeypatch.setattr("requests.get", _down)
        with pytest.raises(ProviderUnavailable):
            self._provider.verify_token(self.fake.access_token("someone"))
