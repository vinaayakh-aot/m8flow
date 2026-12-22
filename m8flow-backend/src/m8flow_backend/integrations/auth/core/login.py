"""The browser sign-in transaction: ``LoginFlow.begin`` and ``LoginFlow.complete``.

One module owns everything between "send the browser to the IdP" and "we
hold verified tokens": the OAuth ``state``, the cookie binding a callback to
the browser that started it, the one-time restart when that cookie is gone,
and (with ``AuthProvider.login_hardening``) PKCE, the OIDC nonce, ID-token
validation and the RFC 9207 ``iss`` check. Routes only move cookies and
redirects; they never parse ``state``.

Two modes:

- **Hardened** (``login_hardening`` on; always for the ``oidc`` and ``auth0``
  providers, opt-in for Keycloak with ``M8FLOW_AUTH_LOGIN_HARDENING``):
  ``state`` is signed and names the issuer and return URL; a signed,
  httpOnly transaction cookie holds the PKCE verifier and nonce; the code
  exchange sends the verifier and validates the ID token; the issuer hint
  must be a known issuer.
- **Original** (Keycloak default): the base64 ``state`` and per-attempt
  nonce cookie the designer and the pins expect, byte for byte.

Framework-free: callers pass request parameters and cookies as mappings and
apply the returned cookie instructions themselves.
"""
from __future__ import annotations

import ast
import base64
import hashlib
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import unquote

from itsdangerous import BadSignature, URLSafeTimedSerializer

from m8flow_backend.integrations.auth.base.models import IssuerRef, TenantRef, TokenSet
from m8flow_backend.integrations.auth.base.provider import AuthProvider

#: Must outlive the IdP's login page (Keycloak accessCodeLifespanLogin), or a
#: form left idle completes into a callback whose cookie is gone.
TRANSACTION_MAX_AGE_SECONDS = 3600
LEGACY_COOKIE_PREFIX = "m8flow_oauth_nonce"
COOKIE_PREFIX = "m8flow_login"
_STATE_SALT = "m8flow.login.state"
_TRANSACTION_SALT = "m8flow.login.transaction"


@dataclass(frozen=True)
class LoginStart:
    """Redirect the browser to ``url`` and set the transaction cookie."""

    url: str
    cookie_name: str
    cookie_value: str


@dataclass(frozen=True)
class LoginComplete:
    """Tokens for ``issuer``; clear ``cookie_name`` and go to ``return_to``."""

    tokens: TokenSet
    issuer: IssuerRef
    return_to: str | None
    cookie_name: str


@dataclass(frozen=True)
class LoginRestart:
    """The transaction cookie is gone (an idle IdP page, a blocked cookie):
    never redeem this code; start one fresh attempt for ``issuer``."""

    issuer: IssuerRef
    return_to: str | None


class LoginError(Exception):
    """A callback that can't be completed. ``code`` is the API error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def pkce_challenge(verifier: str) -> str:
    """RFC 7636 §4.2 ``S256`` code challenge."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


class LoginFlow:
    def __init__(self, provider: AuthProvider, *, secret: str) -> None:
        self._provider = provider
        # `is True`: a MagicMock test double must not switch hardening on.
        self._hardened = getattr(provider, "login_hardening", False) is True
        self._serializer = URLSafeTimedSerializer(secret) if self._hardened else None

    @property
    def hardened(self) -> bool:
        return self._hardened

    # --- issuer --------------------------------------------------------------

    def resolve_issuer(self, hint: str | None) -> IssuerRef:
        """The issuer a client-supplied ``hint`` may name. Hardened: only a
        known issuer, anything else falls back to the default. Original:
        the hint as given (Keycloak routes it to a realm)."""
        hint = (hint or "").strip()
        default = self._provider.default_issuer()
        if not hint:
            return default
        if not self._hardened:
            return IssuerRef(value=hint)
        return next((issuer for issuer in self._provider.known_issuers() if issuer.value == hint), default)

    # --- begin ---------------------------------------------------------------

    def begin(
        self,
        *,
        issuer: IssuerRef,
        redirect_uri: str,
        return_to: str,
        prompt: str | None = None,
        restarted: bool = False,
        tenant_ref: TenantRef | None = None,
    ) -> LoginStart:
        if not self._hardened:
            return self._begin_original(
                issuer=issuer,
                redirect_uri=redirect_uri,
                return_to=return_to,
                prompt=prompt,
                restarted=restarted,
                tenant_ref=tenant_ref,
            )
        assert self._serializer is not None
        handle = secrets.token_urlsafe(24)
        verifier = secrets.token_urlsafe(64)
        nonce = secrets.token_urlsafe(24)
        state = self._serializer.dumps(
            {"h": handle, "i": issuer.value, "r": return_to, "x": 1 if restarted else 0}, salt=_STATE_SALT
        )
        challenge = pkce_challenge(verifier)
        if tenant_ref is not None:
            url = self._provider.build_tenant_login_url(
                redirect_uri=redirect_uri,
                state=state,
                issuer=issuer,
                tenant_ref=tenant_ref,
                nonce=nonce,
                code_challenge=challenge,
            )
        else:
            url = self._provider.build_login_url(
                redirect_uri=redirect_uri,
                state=state,
                issuer=issuer,
                prompt=prompt,
                nonce=nonce,
                code_challenge=challenge,
            )
        cookie_value = self._serializer.dumps({"h": handle, "v": verifier, "n": nonce}, salt=_TRANSACTION_SALT)
        return LoginStart(url=url, cookie_name=f"{COOKIE_PREFIX}_{handle}", cookie_value=cookie_value)

    def _begin_original(
        self,
        *,
        issuer: IssuerRef,
        redirect_uri: str,
        return_to: str,
        prompt: str | None,
        restarted: bool,
        tenant_ref: TenantRef | None,
    ) -> LoginStart:
        nonce = secrets.token_urlsafe(24)
        state = _encode_original_state(
            authentication_identifier=issuer.value, redirect_url=return_to, nonce=nonce, restarted=restarted
        )
        if tenant_ref is not None:
            url = self._provider.build_tenant_login_url(
                redirect_uri=redirect_uri, state=state, issuer=issuer, tenant_ref=tenant_ref
            )
        else:
            url = self._provider.build_login_url(redirect_uri=redirect_uri, state=state, issuer=issuer, prompt=prompt)
        return LoginStart(url=url, cookie_name=f"{LEGACY_COOKIE_PREFIX}_{nonce}", cookie_value=nonce)

    # --- complete ------------------------------------------------------------

    def complete(
        self,
        *,
        params: Mapping[str, str],
        cookies: Mapping[str, str],
        redirect_uri: str,
    ) -> LoginComplete | LoginRestart:
        """Finish a callback. Raises ``LoginError`` for a bad ``state`` or a
        missing code; ``TokenInvalid``/``ProviderUnavailable`` from the IdP
        propagate."""
        if not self._hardened:
            return self._complete_original(params=params, cookies=cookies, redirect_uri=redirect_uri)
        assert self._serializer is not None
        try:
            state = self._serializer.loads(params.get("state") or "", salt=_STATE_SALT)
        except BadSignature:
            raise LoginError("invalid_state", "Missing or malformed state parameter") from None
        if not isinstance(state, dict) or not isinstance(state.get("h"), str):
            raise LoginError("invalid_state", "Missing or malformed state parameter")
        issuer = self.resolve_issuer(state.get("i") if isinstance(state.get("i"), str) else None)
        return_to = state.get("r") if isinstance(state.get("r"), str) else None
        cookie_name = f"{COOKIE_PREFIX}_{state['h']}"

        transaction = self._transaction(cookies.get(cookie_name), handle=state["h"])
        if transaction is None:
            if state.get("x"):
                raise LoginError("invalid_state", "state did not match the expected login attempt")
            return LoginRestart(issuer=issuer, return_to=return_to)

        code = params.get("code")
        if not code:
            raise LoginError("missing_code", "code is required")
        callback_issuer = params.get("iss")
        tokens = self._provider.exchange_code(
            code=code,
            redirect_uri=redirect_uri,
            issuer=issuer,
            code_verifier=transaction["v"],
            nonce=transaction["n"],
            callback_issuer=callback_issuer if isinstance(callback_issuer, str) and callback_issuer else None,
        )
        return LoginComplete(tokens=tokens, issuer=issuer, return_to=return_to, cookie_name=cookie_name)

    def _transaction(self, raw: str | None, *, handle: str) -> dict[str, str] | None:
        if not raw:
            return None
        assert self._serializer is not None
        try:
            value = self._serializer.loads(raw, salt=_TRANSACTION_SALT, max_age=TRANSACTION_MAX_AGE_SECONDS)
        except BadSignature:
            return None
        if not isinstance(value, dict) or value.get("h") != handle:
            return None
        if not isinstance(value.get("v"), str) or not isinstance(value.get("n"), str):
            return None
        return value

    def _complete_original(
        self,
        *,
        params: Mapping[str, str],
        cookies: Mapping[str, str],
        redirect_uri: str,
    ) -> LoginComplete | LoginRestart:
        state = _decode_original_state(params.get("state"))
        if not state:
            raise LoginError("invalid_state", "Missing or malformed state parameter")
        # state is unauthenticated until the nonce check below, and the restart path uses it before then.
        identifier = state.get("authentication_identifier")
        if not isinstance(identifier, str) or not identifier:
            identifier = self._provider.default_issuer().value
        issuer = IssuerRef(value=identifier)
        return_to = state.get("redirect_url")
        return_to = return_to if isinstance(return_to, str) else None

        nonce = state.get("nonce")
        cookie_name = f"{LEGACY_COOKIE_PREFIX}_{nonce}"
        if not isinstance(nonce, str) or not nonce or cookies.get(cookie_name) != nonce:
            if state.get("restarted"):
                raise LoginError("invalid_state", "state did not match the expected login attempt")
            return LoginRestart(issuer=issuer, return_to=return_to)

        code = params.get("code")
        if not code:
            raise LoginError("missing_code", "code is required")
        tokens = self._provider.exchange_code(code=code, redirect_uri=redirect_uri, issuer=issuer)
        return LoginComplete(tokens=tokens, issuer=issuer, return_to=return_to, cookie_name=cookie_name)


def _encode_original_state(*, authentication_identifier: str, redirect_url: str, nonce: str, restarted: bool) -> str:
    """Base64 of a Python dict repr: the original ``state`` format."""
    state_dict = {
        "authentication_identifier": authentication_identifier,
        "redirect_url": redirect_url,
        "nonce": nonce,
    }
    if restarted:
        state_dict["restarted"] = "1"
    return base64.b64encode(str(state_dict).encode("utf-8")).decode("ascii")


def _decode_original_state(state: str | None) -> dict[str, str] | None:
    if not state:
        return None
    try:
        raw = base64.b64decode(unquote(state)).decode("utf-8")
        # literal_eval parses literals only (no code execution); the original
        # format is a dict repr. Hardened mode uses a signed JSON state instead.
        state_dict = ast.literal_eval(raw)
    except Exception:
        return None
    return state_dict if isinstance(state_dict, dict) else None
