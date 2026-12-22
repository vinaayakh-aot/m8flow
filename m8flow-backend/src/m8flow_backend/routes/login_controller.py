# m8flow-backend/src/m8flow_backend/routes/login_controller.py
"""Browser-redirect login/logout against the configured identity provider.

`POST /v1.0/login` (routes/v1.py) is a JSON credentials endpoint that mints an
internal token directly — it does not talk to Keycloak. This module is the
other kind of login: the one a browser hits by full-page redirect.

  1. `GET /v1.0/login` sends the browser to Keycloak's hosted login page.
  2. Keycloak redirects back to `GET /v1.0/login_return` with an authorization
     code.
  3. This exchanges the code for tokens (server-side, using the confidential
     `m8flow-backend` Keycloak client) and sets `access_token`/`id_token`/
     `refresh_token` cookies, then redirects to the caller's original
     `redirect_url`.
  4. `POST /v1.0/refresh` silently mints a fresh `access_token`/`id_token`
     from the `refresh_token` cookie. m8flow-frontend's HttpService tries this
     first on a 401 before falling back to a full `GET /v1.0/login` redirect —
     see HttpService.ts. Without it, every access-token expiry (30 min of
     idle) forced a full round trip through Keycloak's `/auth` endpoint, which
     is where a known Keycloak quirk (a still-live AUTH_SESSION_ID/KC_RESTART
     cookie pointing at an already-evicted server-side auth session) can
     surface as Keycloak's own "loginTimeout" error page.
  5. `GET /v1.0/logout` clears those cookies and ends the Keycloak SSO session.

This gap was later filled by this module.
"""
from __future__ import annotations

import logging
import os

from flask import Response, current_app, jsonify, redirect, request

from m8flow_backend.errors import ApiError
from m8flow_backend.integrations.auth import get_auth_provider
from m8flow_backend.integrations.auth.base.errors import ProviderUnavailable, TokenInvalid
from m8flow_backend.integrations.auth.base.models import IssuerRef, TenantRef
from m8flow_backend.integrations.auth.core.login import (
    TRANSACTION_MAX_AGE_SECONDS,
    LoginError,
    LoginFlow,
    LoginRestart,
)
from m8flow_backend.auth.tenant_context import SELECTED_TENANT_COOKIE_NAME
from m8flow_backend.routes.session_cookies import (
    clear_session_cookie,
    clear_session_cookies,
    set_session_cookie,
    set_token_cookies,
    token_set_as_dict,
)
from m8flow_backend.routes.safe_redirect import (
    require_safe_redirect_url,
    safe_redirect_or_fallback,
)

logger = logging.getLogger(__name__)

_LOGIN_RETURN_PATH = "/v1.0/login_return"
#: Overrides the callback URL (``https://app.example/v1.0/login_return``)
#: when the backend runs behind a proxy that rewrites the host or scheme, so
#: the ``redirect_uri`` matches the one registered at the IdP exactly.
_REDIRECT_URI_ENV = "M8FLOW_AUTH_REDIRECT_URI"


def _redirect_uri() -> str:
    """Callback URL registered on the IdP client (for Keycloak, a wildcard on
    this backend's own origin, e.g. http://localhost:6840/*)."""
    configured = (os.environ.get(_REDIRECT_URI_ENV) or "").strip()
    if configured:
        return configured
    return f"{request.host_url.rstrip('/')}{_LOGIN_RETURN_PATH}"


def _login_flow() -> LoginFlow:
    return LoginFlow(get_auth_provider(), secret=str(current_app.config.get("SECRET_KEY") or ""))


def login() -> Response:
    """GET /v1.0/login - start the browser-redirect Keycloak login flow.

    Query params:
      redirect_url (required): where to land in the app after a successful login.
        Must be a relative application path (``/…``) or an absolute URL whose
        origin is on the configured frontend/CORS allowlist.
      authentication_identifier (optional): realm to authenticate against;
        defaults to the shared realm.
      tenant + tenant_finalization (optional): when the browser already has a
        shared-realm session, finalize the active tenant locally (cookie +
        group sync) instead of starting another Keycloak round-trip.
    """
    redirect_url = request.args.get("redirect_url")
    if not redirect_url:
        raise ApiError("redirect_url_required", "redirect_url is required", 400)
    redirect_url = require_safe_redirect_url(redirect_url)

    from m8flow_backend.auth import try_finalize_shared_realm_session

    finalization = try_finalize_shared_realm_session()
    if finalization is not None:
        return _finalization_response(finalization, redirect_url=redirect_url)

    flow = _login_flow()
    issuer = flow.resolve_issuer(request.args.get("authentication_identifier"))
    # Optional OIDC prompt (e.g. login) — used after logout so a leftover SSO
    # session in another realm cannot silently re-authenticate.
    prompt = (request.args.get("prompt") or "").strip() or None
    return _start_login(identifier=issuer.value, redirect_url=redirect_url, prompt=prompt, restarted=False)


def _finalization_response(finalization, *, redirect_url: str) -> Response:
    """Turn a tenant finalization into the browser response. The
    ``m8flow_selected_tenant`` cookie is set on every path: it is the
    authoritative active tenant whatever the identity provider managed."""
    from m8flow_backend.auth import set_selected_tenant_cookie
    from m8flow_backend.integrations.auth.base.errors import AuthProviderError
    from m8flow_backend.routes.session_cookies import set_token_cookies, token_set_as_dict

    outcome = finalization.outcome
    if outcome.reauthorize_tenant is not None:
        # REAUTHORIZE providers (Auth0 Organizations) bind a token to one
        # tenant: sign in again through it, silently while the IdP session lives.
        try:
            response = _start_login(
                identifier=finalization.identifier,
                redirect_url=redirect_url,
                prompt=None,
                restarted=False,
                tenant_ref=outcome.reauthorize_tenant,
            )
        except AuthProviderError:
            logger.warning("tenant switch: re-authorization URL unavailable; cookie-only switch", exc_info=True)
        else:
            set_selected_tenant_cookie(response, finalization.tenant_id)
            return response

    response = redirect(safe_redirect_or_fallback(redirect_url))
    if outcome.tokens is not None:
        set_token_cookies(response, token_set_as_dict(outcome.tokens), identifier=finalization.identifier)
    set_selected_tenant_cookie(response, finalization.tenant_id)
    return response


def _start_login(
    *,
    identifier: str,
    redirect_url: str,
    prompt: str | None,
    restarted: bool,
    tenant_ref: TenantRef | None = None,
) -> Response:
    start = _login_flow().begin(
        issuer=IssuerRef(value=identifier),
        redirect_uri=_redirect_uri(),
        return_to=redirect_url,
        prompt=prompt,
        restarted=restarted,
        tenant_ref=tenant_ref,
    )
    response = redirect(start.url)
    # httpOnly + scoped to the callback path: only ever read back by login_return,
    # never needed (or wanted) in frontend JS.
    # One cookie per attempt: a single shared slot gets overwritten when
    # several /login starts race (parallel 401s, another tab), failing the
    # earlier attempt's callback with invalid_state.
    set_session_cookie(
        response,
        start.cookie_name,
        start.cookie_value,
        max_age=TRANSACTION_MAX_AGE_SECONDS,
        path=_LOGIN_RETURN_PATH,
        httponly=True,
    )
    return response


def login_return() -> Response:
    """GET /v1.0/login_return - the IdP's OAuth authorization-code callback."""
    error = request.args.get("error")
    if error:
        raise ApiError("keycloak_login_failed", request.args.get("error_description") or error, 401)

    try:
        result = _login_flow().complete(
            params=request.args,
            cookies=request.cookies,
            redirect_uri=_redirect_uri(),
        )
    except LoginError as exc:
        raise ApiError(exc.code, exc.message, 400) from None
    except (TokenInvalid, ProviderUnavailable) as exc:
        # The browser only learns that sign-in failed; the reason goes to the log.
        hint = (
            " -- the IdP signs ID tokens with a shared secret; set its client to sign them with RS256"
            if "algorithm 'HS" in str(exc)
            else ""
        )
        logger.warning("login_return: sign-in failed: %s: %s%s", type(exc).__name__, exc, hint)
        raise ApiError("keycloak_token_exchange_failed", "Could not complete sign-in", 401) from None

    redirect_url = safe_redirect_or_fallback(result.return_to)
    if isinstance(result, LoginRestart):
        # The transaction cookie expired (IdP page left idle) or never reached
        # this browser. Never exchange this code; start a fresh attempt
        # instead. The IdP SSO session the user just created finishes it
        # without a form. One restart only, so blocked cookies can't loop.
        return _start_login(identifier=result.issuer.value, redirect_url=redirect_url, prompt=None, restarted=True)

    response = redirect(redirect_url)
    clear_session_cookie(response, result.cookie_name, path=_LOGIN_RETURN_PATH, httponly=True)
    set_token_cookies(response, token_set_as_dict(result.tokens), identifier=result.issuer.value)
    return response


def refresh() -> Response:
    """POST /v1.0/refresh - silently mint fresh tokens from the refresh_token
    cookie, without sending the browser back through Keycloak's /auth
    endpoint. See the module docstring for why this exists.

    Returns 401 (no cookies changed) if there's no refresh_token cookie or
    Keycloak rejects it (expired/revoked); the caller is expected to fall
    back to the full GET /v1.0/login redirect in that case.
    """
    refresh_token = request.cookies.get("refresh_token")
    if not refresh_token:
        raise ApiError("no_refresh_token", "No refresh token cookie present", 401)

    # The identifier is echoed back into a cookie, so it is taken from the provider's own
    # list (matched by value) rather than from the request (CodeQL py/cookie-injection).
    provider = get_auth_provider()
    cookie_identifier = request.cookies.get("authentication_identifier")
    if not cookie_identifier:
        identifier = provider.default_issuer().value
    else:
        identifier = next(
            (issuer.value for issuer in provider.known_issuers() if issuer.value == cookie_identifier),
            None,
        )
        if identifier is None:
            # Value not logged (client-controlled). Ops fix: add the realm to M8FLOW_KEYCLOAK_TRUSTED_REALMS.
            logger.warning("Silent refresh refused: authentication_identifier names a realm outside known_issuers()")
            raise ApiError("unknown_authentication_identifier", "Unknown authentication identifier", 401)

    try:
        token_set = get_auth_provider().refresh(
            refresh_token=refresh_token,
            issuer=IssuerRef(value=identifier),
        )
    except (TokenInvalid, ProviderUnavailable):
        raise ApiError("keycloak_refresh_failed", "Could not refresh session", 401) from None

    response = jsonify({"ok": True})
    set_token_cookies(response, token_set_as_dict(token_set), identifier=identifier)
    return response


def logout() -> Response:
    """GET /v1.0/logout - clear the app session and end the Keycloak SSO session.

    Query params (matching m8flow-frontend's UserService.doLogout()):
      redirect_url: where to land after logout.
      id_token: the session's id_token, used as Keycloak's id_token_hint.
      authentication_identifier (optional): defaults to the session's cookie,
        then the shared realm.
      backend_only=true (optional): skip the Keycloak round trip entirely
        (used for anonymous/public-user sessions with no real Keycloak login).
    """
    redirect_url = safe_redirect_or_fallback(request.args.get("redirect_url") or "/")
    flow = _login_flow()
    hint = request.args.get("authentication_identifier") or request.cookies.get("authentication_identifier")
    identifier = flow.resolve_issuer(hint).value if flow.hardened else (
        hint or get_auth_provider().default_issuer().value
    )
    id_token = request.args.get("id_token") or request.cookies.get("id_token")
    backend_only = (request.args.get("backend_only") or "").strip().lower() == "true"

    if flow.hardened and not backend_only:
        # End the IdP session even when the id_token cookie has expired: the
        # logout URL names the client instead. Revoke the refresh token too.
        refresh_token = request.cookies.get("refresh_token")
        if refresh_token:
            get_auth_provider().revoke_refresh_token(refresh_token=refresh_token, issuer=IssuerRef(value=identifier))
        target = get_auth_provider().build_logout_url(
            issuer=IssuerRef(value=identifier),
            redirect_uri=redirect_url,
            id_token_hint=id_token or None,
        )
    elif not backend_only and id_token:
        target = get_auth_provider().build_logout_url(
            issuer=IssuerRef(value=identifier),
            redirect_uri=redirect_url,
            id_token_hint=id_token,
        )
    else:
        target = redirect_url

    response = redirect(target)
    clear_session_cookies(response)
    clear_session_cookie(response, "m8flow_auth_realm")
    # A full logout should not let the next sign-in silently inherit the
    # previous session's tenant selection.
    clear_session_cookie(response, SELECTED_TENANT_COOKIE_NAME)
    _clear_active_tenant_best_effort(id_token)
    return response


def _clear_active_tenant_best_effort(id_token: str | None) -> None:
    """Clear the Keycloak ``m8flow_active_tenant`` attribute so a stale
    server-side "active org" can't survive a full logout and let the next
    login's token silently resume the previous session's tenant. Best-effort:
    logout must still succeed even if this fails."""
    if not id_token:
        return
    from m8flow_backend.auth import session_username

    try:
        username = session_username(id_token)
        if username:
            from m8flow_backend.integrations.auth.core import AuthService

            AuthService(get_auth_provider()).end_session(username=username)
    except Exception:
        logger.warning("logout: unable to clear active-tenant attribute", exc_info=True)
