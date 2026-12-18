"""Tenant-switch vocabulary: how a provider makes a session's token carry a
different tenant, and what a switch produced.

The mode is a *fact about the identity provider's topology*, declared by the
provider (``AuthProvider.switch_mode``). ``AuthService.switch_tenant`` owns the
sequencing for every mode, so a provider never re-implements the flow.
"""
from __future__ import annotations

from dataclasses import dataclass

# SwitchMode lives in base.models (a provider fact the base port declares);
# re-exported here, its historical import path.
from m8flow_backend.integrations.auth.base.models import SwitchMode, TenantRef, TokenSet

__all__ = ["SwitchMode", "SwitchOutcome"]


@dataclass(frozen=True)
class SwitchOutcome:
    """Result of ``AuthService.switch_tenant``. The host still owns every
    cookie write and redirect: it always sets ``m8flow_selected_tenant``, sets
    token cookies when ``tokens`` is present, and starts a sign-in through
    ``reauthorize_tenant`` when that is present. With neither, the switch is
    cookie-only."""

    mode: SwitchMode
    tokens: TokenSet | None = None
    reauthorize_tenant: TenantRef | None = None

    @property
    def reminted(self) -> bool:
        return self.tokens is not None
