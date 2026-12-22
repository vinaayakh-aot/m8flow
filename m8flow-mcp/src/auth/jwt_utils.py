"""Lightweight JWT helpers for the m8flow MCP server.

These helpers decode a JWT *payload without verifying its signature*. They exist
only to read informational claims (username, tenant id, expiry) for logging and
context setup. Inbound tokens are verified (signature, issuer, expiry) by the
fastmcp ``JWTVerifier`` that ``src/main.py`` builds for each accepted realm or issuer.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping
from typing import Any

from src.config import settings

# JWT claim carrying the m8flow tenant id. Set by the Keycloak realm-info
# protocol mapper and read by the m8flow backend — keep all readers on this
# single constant (the backend's ``m8f_tenant_id`` is a DB column, not a claim).
TENANT_ID_CLAIM = "m8flow_tenant_id"


def decode_jwt_claims(token: str) -> dict[str, Any]:
    """Decode a JWT payload without verifying the signature.

    Args:
        token: A JWT, optionally prefixed with ``"Bearer "``.

    Returns:
        The decoded claims as a dict, or ``{}`` if the token is malformed.
    """
    raw = token[7:] if token.startswith("Bearer ") else token
    parts = raw.split(".")
    if len(parts) != 3:
        return {}

    payload_b64 = parts[1]
    payload_b64 += "=" * (-len(payload_b64) % 4)  # restore base64 padding
    try:
        claims: dict[str, Any] = json.loads(base64.urlsafe_b64decode(payload_b64))
        return claims
    except Exception:
        return {}


def _text(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def contract_claim(claims: Mapping[str, Any]) -> dict[str, Any]:
    """Return the m8flow claim contract (v1) a non-Keycloak provider adds, or ``{}``.

    The claim lives under ``settings.m8flow_contract_claim_key`` (default
    ``https://m8flow.io/claims``). Any other version is ignored rather than guessed at.
    """
    contract = claims.get(settings.m8flow_contract_claim_key)
    if isinstance(contract, Mapping) and contract.get("v") == 1:
        return dict(contract)
    return {}


def username_from_claims(claims: Mapping[str, Any]) -> str | None:
    """The user's name: ``preferred_username``, then the m8flow user claim, ``email``, ``sub``.

    Keycloak sets ``preferred_username``; other providers (Auth0) carry the username in
    the m8flow user claim (default ``https://m8flow.io/user``) instead.
    """
    username = _text(claims.get("preferred_username"))
    if username:
        return username
    user_claim = claims.get(settings.m8flow_user_claim_key)
    if isinstance(user_claim, Mapping):
        username = _text(user_claim.get("username"))
        if username:
            return username
    return _text(claims.get("email")) or _text(claims.get("sub"))
