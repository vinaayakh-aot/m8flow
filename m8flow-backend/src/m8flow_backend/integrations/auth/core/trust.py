"""Compatibility re-export: the trust policy lives in ``base.trust`` so the
OIDC engine (``base.oidc``) applies it without importing ``core``."""
from m8flow_backend.integrations.auth.base.trust import enforce_trust_policy

__all__ = ["enforce_trust_policy"]
