"""Spec-defined OIDC engine (RFC 6749 / RFC 7517 / RFC 7636 / OIDC Core).

``OidcClient`` owns everything the specs define: discovery and JWKS loading,
signature checks, the authorization-code and refresh grants, PKCE and nonce
on the authorization request, ID-token validation, userinfo, revocation, and
the authorization and logout URLs.

Everything that differs between identity providers is data: one
``IssuerPolicy`` per issuer (endpoints, client authentication, algorithms,
leeway, scopes, authorize and logout parameters, key-selection rules). A
provider subclasses ``OidcClient`` and implements three hooks only:

- ``policy(key)``: the resolved ``IssuerPolicy`` for an issuer key;
- ``issuer_key(iss)``: the issuer key a trusted ``iss`` routes to, or ``None``;
- ``audience_is_allowed(payload)``: whether an access token is meant for m8flow.

``OidcAuthProvider`` wraps an ``OidcClient`` to implement ``AuthProvider``'s
session and verification methods, leaving ``map_claims`` to the provider.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode

import jwt
import requests
from jwt import PyJWK
from jwt.algorithms import RSAAlgorithm

from m8flow_backend.integrations.auth.base.errors import ProviderUnavailable, TokenInvalid
from m8flow_backend.integrations.auth.base.models import IssuerRef, TenantRef, TokenSet, VerifiedClaims
from m8flow_backend.integrations.auth.base.provider import AuthProvider
from m8flow_backend.integrations.auth.base.trust import enforce_trust_policy

logger = logging.getLogger(__name__)

JWKS_CACHE_TTL_SECONDS = 600
SUPPORTED_ALGS = ("RS256",)
_HTTP_TIMEOUT_SECONDS = 10
_TOKEN_TIMEOUT_SECONDS = 30

#: ``(form fields, headers)`` authenticating the client at ``endpoint``.
ClientAuth = Callable[[str], tuple[dict[str, str], dict[str, str]]]


def _no_client_auth(endpoint: str) -> tuple[dict[str, str], dict[str, str]]:
    del endpoint
    return {}, {}


def _identity(url: str) -> str:
    return url


@dataclass(frozen=True)
class IssuerPolicy:
    """Everything the engine needs to know about one issuer.

    ``key`` is the opaque routing key (the ``IssuerRef`` value). Endpoints are
    browser-facing for ``authorization_endpoint``/``end_session_endpoint`` and
    back-channel for the rest; ``internal_url`` rewrites a public URL found in
    a discovery document to the base the backend should fetch it from.
    """

    key: str
    client_id: str
    authorization_endpoint: str
    token_endpoint: str
    #: ``""``: the issuer has no end-session endpoint, so logout is local only.
    end_session_endpoint: str = ""
    #: ``None``: read ``jwks_uri`` from ``discovery_url`` on every JWKS load.
    jwks_uri: str | None = None
    discovery_url: str | None = None
    introspection_endpoint: str | None = None
    userinfo_endpoint: str | None = None
    revocation_endpoint: str | None = None
    scopes: tuple[str, ...] = ("openid", "email", "profile")
    authorize_params: Mapping[str, str] = field(default_factory=dict)
    logout_params: Mapping[str, str] = field(default_factory=dict)
    algorithms: tuple[str, ...] = SUPPORTED_ALGS
    leeway_seconds: int = 0
    #: ``True``: pick keys by ``kid``/``use``/``alg`` across RSA, EC and OKP
    #: (and ``x5c``). ``False``: the first RSA key matching ``kid``.
    strict_keys: bool = False
    #: Minimum seconds between forced JWKS refetches for an unknown ``kid``.
    jwks_refetch_cooldown: float = 0.0
    client_auth: ClientAuth = _no_client_auth
    internal_url: Callable[[str], str] = _identity


class OidcClient(ABC):
    """Generic OIDC engine, driven by one ``IssuerPolicy`` per issuer."""

    #: TokenInvalid message for an issuer this client does not trust.
    untrusted_issuer_message = "Token issuer is not trusted"

    def __init__(self) -> None:
        self._cache_lock = threading.Lock()
        self._jwks_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._jwks_forced_at: dict[str, float] = {}

    # --- hooks ----------------------------------------------------------------

    @abstractmethod
    def policy(self, key: str) -> IssuerPolicy:
        """The resolved policy for issuer ``key``."""
        raise NotImplementedError

    @abstractmethod
    def issuer_key(self, issuer: str) -> str | None:
        """The issuer key a trusted ``iss`` value routes to, or ``None`` when
        this client does not trust ``issuer``."""
        raise NotImplementedError

    @abstractmethod
    def audience_is_allowed(self, payload: dict[str, Any]) -> bool:
        """Whether a verified access-token payload is meant for m8flow."""
        raise NotImplementedError

    # --- JWKS -------------------------------------------------------------------

    def reset_cache(self) -> None:
        with self._cache_lock:
            self._jwks_cache.clear()
            self._jwks_forced_at.clear()

    def _load_jwks(self, policy: IssuerPolicy, *, force: bool = False) -> dict[str, Any]:
        key = policy.key
        now = time.monotonic()
        with self._cache_lock:
            cached = self._jwks_cache.get(key)
            if cached is not None and not force:
                expires_at, jwks = cached
                if expires_at > now:
                    return jwks
        try:
            jwks_uri = policy.jwks_uri
            if not jwks_uri:
                discovery = requests.get(policy.discovery_url or "", timeout=_HTTP_TIMEOUT_SECONDS)
                discovery.raise_for_status()
                document = discovery.json()
                jwks_uri = document.get("jwks_uri")
                if not isinstance(jwks_uri, str) or not jwks_uri:
                    raise ProviderUnavailable(f"OpenID discovery for realm {key!r} omitted jwks_uri")
            jwks_response = requests.get(policy.internal_url(jwks_uri), timeout=_HTTP_TIMEOUT_SECONDS)
            jwks_response.raise_for_status()
            jwks = jwks_response.json()
        except (TokenInvalid, ProviderUnavailable):
            raise
        except Exception as exc:
            raise ProviderUnavailable(f"Could not fetch JWKS for realm {key!r}") from exc
        if not isinstance(jwks, dict) or not isinstance(jwks.get("keys"), list):
            raise ProviderUnavailable(f"JWKS for realm {key!r} is malformed")
        with self._cache_lock:
            self._jwks_cache[key] = (now + JWKS_CACHE_TTL_SECONDS, jwks)
        return jwks

    def _key_for(self, policy: IssuerPolicy, kid: str | None, alg: str):
        """The verification key for ``kid``/``alg``. An unknown ``kid`` forces
        one JWKS refetch (key rotation), at most once per cooldown."""
        key = self._select_key(policy, self._load_jwks(policy), kid, alg)
        if key is not None:
            return key
        now = time.monotonic()
        with self._cache_lock:
            last = self._jwks_forced_at.get(policy.key)
            if policy.jwks_refetch_cooldown and last is not None and now - last < policy.jwks_refetch_cooldown:
                return None
            self._jwks_forced_at[policy.key] = now
        return self._select_key(policy, self._load_jwks(policy, force=True), kid, alg)

    @classmethod
    def _select_key(cls, policy: IssuerPolicy, jwks: dict[str, Any], kid: str | None, alg: str):
        if policy.strict_keys:
            return _strict_signing_key(jwks, kid, alg)
        return cls._signing_key(jwks, kid)

    @staticmethod
    def _signing_key(jwks: dict[str, Any], kid: str | None):
        for jwk in jwks.get("keys") or []:
            if not isinstance(jwk, dict):
                continue
            if kid is not None and jwk.get("kid") != kid:
                continue
            if jwk.get("kty") != "RSA":
                continue
            return RSAAlgorithm.from_jwk(json.dumps(jwk))
        return None

    # --- access tokens ----------------------------------------------------------

    def _issuer_and_realm_allowed(self, issuer: str) -> bool:
        return bool(self.issuer_key(issuer))

    def _verified_jwt(self, token: str, *, audience: str | None = None) -> tuple[dict[str, Any], IssuerPolicy]:
        """Signature, algorithm, expiry and issuer checks shared by access and
        ID tokens. ``audience`` is checked by ``jwt.decode`` when given."""
        try:
            header = jwt.get_unverified_header(token)
            # Routing only: peek at `iss` to pick the issuer's JWKS. Nothing else is trusted
            # before the verified jwt.decode below checks signature, exp, issuer and audience.
            # nosemgrep: python.jwt.security.unverified-jwt-decode.unverified-jwt-decode
            unverified = jwt.decode(token, options={"verify_signature": False, "verify_exp": False})
        except jwt.PyJWTError as exc:
            raise TokenInvalid("Token is malformed") from exc

        issuer = unverified.get("iss")
        key = self.issuer_key(issuer) if isinstance(issuer, str) else None
        if not key:
            raise TokenInvalid(self.untrusted_issuer_message)
        policy = self.policy(key)

        alg = header.get("alg")
        if alg not in policy.algorithms:
            raise TokenInvalid(f"Unsupported token algorithm {alg!r}")

        kid = header.get("kid") if isinstance(header.get("kid"), str) else None
        signing_key = self._key_for(policy, kid, alg)
        if signing_key is None:
            raise TokenInvalid("Token signing key was not found in JWKS")

        options: dict[str, Any] = {"require": ["exp", "iss"], "verify_aud": audience is not None}
        try:
            payload = jwt.decode(
                token,
                key=signing_key,
                algorithms=[alg],
                options=options,
                audience=audience,
                leeway=policy.leeway_seconds,
            )
        except jwt.ExpiredSignatureError as exc:
            raise TokenInvalid("Token has expired") from exc
        except jwt.InvalidIssuerError as exc:
            raise TokenInvalid("Token issuer is invalid") from exc
        except jwt.InvalidAudienceError as exc:
            raise TokenInvalid("Token audience does not match the configured client") from exc
        except jwt.PyJWTError as exc:
            raise TokenInvalid("Token signature verification failed") from exc

        # jwt.decode is not given issuer= (public and internal bases both
        # occur), so repeat the routing check on the verified payload.
        verified_iss = payload.get("iss")
        if not isinstance(verified_iss, str) or self.issuer_key(verified_iss) != key:
            raise TokenInvalid(self.untrusted_issuer_message)
        return payload, policy

    def verify_access_token(self, token: str) -> dict[str, Any]:
        """Verify signature (JWKS), issuer, audience and expiry; return the payload."""
        payload, _ = self._verified_jwt(token)
        if not self.audience_is_allowed(payload):
            raise TokenInvalid("Token audience does not match the configured client")
        return payload

    def verify_id_token(
        self,
        token: str,
        *,
        key: str,
        nonce: str | None,
        access_token: str | None = None,
    ) -> dict[str, Any]:
        """OIDC Core §3.1.3.7: signature, ``iss``, ``aud`` contains the client,
        ``azp``, ``exp``, ``iat``, ``nonce`` and, when present, ``at_hash``."""
        policy = self.policy(key)
        payload, verified_policy = self._verified_jwt(token, audience=policy.client_id)
        if verified_policy.key != key:
            raise TokenInvalid("ID token was issued by another issuer")
        for claim in ("sub", "iat"):
            if claim not in payload:
                raise TokenInvalid(f"ID token has no {claim}")
        aud = payload.get("aud")
        azp = payload.get("azp")
        if (isinstance(aud, list) and len(aud) > 1 or azp is not None) and azp != policy.client_id:
            raise TokenInvalid("ID token azp does not match the configured client")
        if nonce is not None and payload.get("nonce") != nonce:
            raise TokenInvalid("ID token nonce does not match the login attempt")
        at_hash = payload.get("at_hash")
        if access_token and isinstance(at_hash, str):
            expected = _token_hash(access_token, jwt.get_unverified_header(token).get("alg"))
            if expected is not None and expected != at_hash:
                raise TokenInvalid("ID token at_hash does not match the access token")
        return payload

    # --- token endpoint ---------------------------------------------------------

    def _post_token(self, policy: IssuerPolicy, data: dict[str, str], *, failure_log: str) -> TokenSet:
        url = policy.token_endpoint
        auth_fields, auth_headers = policy.client_auth(url)
        try:
            response = requests.post(
                url,
                data={**data, **auth_fields},
                headers={"Content-Type": "application/x-www-form-urlencoded", **auth_headers},
                timeout=_TOKEN_TIMEOUT_SECONDS,
            )
        except requests.RequestException as exc:
            raise ProviderUnavailable(f"OIDC {failure_log} request failed") from exc
        if not response.ok:
            logger.warning(
                "OIDC %s failed: realm=%s status=%s body=%s",
                failure_log,
                policy.key,
                response.status_code,
                response.text[:500],
            )
            raise TokenInvalid(f"OIDC {failure_log} was rejected")
        try:
            payload = response.json()
        except ValueError as exc:
            raise TokenInvalid(f"OIDC {failure_log} returned non-JSON") from exc
        if not isinstance(payload, dict):
            raise TokenInvalid(f"OIDC {failure_log} returned an unexpected payload")
        return self._token_set_from_response(payload)

    @staticmethod
    def _token_set_from_response(payload: dict[str, Any]) -> TokenSet:
        access_token = payload.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            raise TokenInvalid("OIDC provider did not return an access token")
        expires_in = payload.get("expires_in")
        refresh_expires_in = payload.get("refresh_expires_in")
        return TokenSet(
            access_token=access_token,
            refresh_token=payload.get("refresh_token") if isinstance(payload.get("refresh_token"), str) else None,
            id_token=payload.get("id_token") if isinstance(payload.get("id_token"), str) else None,
            expires_in=int(expires_in) if expires_in is not None else None,
            refresh_expires_in=int(refresh_expires_in) if refresh_expires_in is not None else None,
        )

    def exchange_authorization_code(
        self,
        *,
        realm: str,
        code: str,
        redirect_uri: str,
        code_verifier: str | None = None,
    ) -> TokenSet:
        data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
        }
        if code_verifier:
            data["code_verifier"] = code_verifier
        return self._post_token(self.policy(realm), data, failure_log="authorization-code exchange")

    def refresh_tokens(self, *, realm: str, refresh_token: str) -> TokenSet:
        data = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        }
        return self._post_token(self.policy(realm), data, failure_log="refresh")

    def revoke_token(self, *, realm: str, token: str, token_type_hint: str = "refresh_token") -> bool:
        """RFC 7009 revocation. ``False`` when the issuer has no revocation
        endpoint or the call failed; never raises."""
        policy = self.policy(realm)
        if not policy.revocation_endpoint:
            return False
        fields, headers = policy.client_auth(policy.revocation_endpoint)
        try:
            response = requests.post(
                policy.revocation_endpoint,
                data={"token": token, "token_type_hint": token_type_hint, **fields},
                headers={"Content-Type": "application/x-www-form-urlencoded", **headers},
                timeout=_HTTP_TIMEOUT_SECONDS,
            )
        except requests.RequestException:
            logger.warning("OIDC revocation request failed: realm=%s", policy.key)
            return False
        return bool(response.ok)

    def userinfo(self, *, realm: str, access_token: str) -> dict[str, Any]:
        """The OIDC userinfo response for ``access_token``. Raises
        ``TokenInvalid`` when the issuer rejects the token."""
        policy = self.policy(realm)
        if not policy.userinfo_endpoint:
            raise ProviderUnavailable(f"Issuer {policy.key!r} has no userinfo endpoint")
        try:
            response = requests.get(
                policy.userinfo_endpoint,
                headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
                timeout=_HTTP_TIMEOUT_SECONDS,
            )
        except requests.RequestException as exc:
            raise ProviderUnavailable("userinfo request failed") from exc
        if response.status_code >= 500:
            raise ProviderUnavailable(f"userinfo failed with HTTP {response.status_code}")
        if not response.ok:
            raise TokenInvalid("userinfo rejected the token")
        try:
            payload = response.json()
        except ValueError as exc:
            raise TokenInvalid("userinfo returned non-JSON") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("sub"), str) or not payload["sub"]:
            raise TokenInvalid("userinfo response has no sub")
        return payload

    # --- authorization / logout URLs --------------------------------------------

    def build_authorization_url(
        self,
        *,
        realm: str,
        redirect_uri: str,
        state: str,
        prompt: str | None = None,
        nonce: str | None = None,
        code_challenge: str | None = None,
        extra_params: Mapping[str, str] | None = None,
    ) -> str:
        policy = self.policy(realm)
        params: dict[str, str] = {
            "client_id": policy.client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(policy.scopes),
            "state": state,
        }
        if prompt:
            params["prompt"] = prompt
        if nonce:
            params["nonce"] = nonce
        if code_challenge:
            params["code_challenge"] = code_challenge
            params["code_challenge_method"] = "S256"
        for key, value in {**policy.authorize_params, **(extra_params or {})}.items():
            params.setdefault(key, value)
        return f"{policy.authorization_endpoint}?{urlencode(params)}"

    def build_logout_url(self, *, realm: str, redirect_uri: str | None = None, id_token_hint: str | None = None) -> str:
        """RP-initiated logout. Without an end-session endpoint, logout is
        local only: straight back to ``redirect_uri``."""
        policy = self.policy(realm)
        endpoint = policy.end_session_endpoint
        if not endpoint:
            return redirect_uri or "/"
        params: dict[str, str] = dict(policy.logout_params)
        if id_token_hint:
            params["id_token_hint"] = id_token_hint
        if redirect_uri:
            params["post_logout_redirect_uri"] = redirect_uri
        if not params:
            return endpoint
        return f"{endpoint}?{urlencode(params)}"


def _strict_signing_key(jwks: dict[str, Any], kid: str | None, alg: str):
    """A key for ``alg`` filtered on ``kid``, ``use`` and ``alg``; any key
    type PyJWT supports, falling back to the first ``x5c`` certificate."""
    for jwk in jwks.get("keys") or []:
        if not isinstance(jwk, dict):
            continue
        if kid is not None and jwk.get("kid") != kid:
            continue
        if jwk.get("use") not in (None, "sig"):
            continue
        if jwk.get("alg") not in (None, alg):
            continue
        try:
            return PyJWK(jwk, algorithm=alg).key
        except (jwt.PyJWTError, ValueError, TypeError, KeyError):
            pass
        key = _x5c_key(jwk)
        if key is not None:
            return key
    return None


def _x5c_key(jwk: Mapping[str, Any]):
    chain = jwk.get("x5c")
    if not isinstance(chain, list) or not chain or not isinstance(chain[0], str):
        return None
    try:
        from cryptography import x509

        return x509.load_der_x509_certificate(base64.b64decode(chain[0])).public_key()
    except Exception:
        return None


_HASHES = {"256": hashlib.sha256, "384": hashlib.sha384, "512": hashlib.sha512}


def _token_hash(token: str, alg: Any) -> str | None:
    """OIDC Core §3.1.3.6 ``at_hash``: left half of the hash used by ``alg``."""
    if not isinstance(alg, str) or alg[-3:] not in _HASHES or alg[:2] not in ("RS", "PS", "ES", "HS"):
        return None
    digest = _HASHES[alg[-3:]](token.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest[: len(digest) // 2]).rstrip(b"=").decode("ascii")


class OidcAuthProvider(AuthProvider):
    """``AuthProvider`` realized on top of an ``OidcClient``. Subclass and
    implement ``map_claims``; every session and verification method is here."""

    def __init__(self, client: OidcClient) -> None:
        self._oidc = client

    def build_login_url(
        self,
        *,
        redirect_uri: str,
        state: str,
        issuer: IssuerRef,
        nonce: str | None = None,
        prompt: str | None = None,
        code_challenge: str | None = None,
    ) -> str:
        return self._oidc.build_authorization_url(
            realm=issuer.value,
            redirect_uri=redirect_uri,
            state=state,
            prompt=prompt,
            # Without login hardening the nonce is the host's own CSRF binding
            # and was never sent to the IdP; keep it that way.
            nonce=nonce if self.login_hardening else None,
            code_challenge=code_challenge,
            extra_params=self.tenant_authorize_params(None),
        )

    def build_tenant_login_url(
        self,
        *,
        redirect_uri: str,
        state: str,
        issuer: IssuerRef,
        tenant_ref: TenantRef,
        nonce: str | None = None,
        code_challenge: str | None = None,
    ) -> str:
        params = self.tenant_authorize_params(tenant_ref)
        if params is None:
            return super().build_tenant_login_url(
                redirect_uri=redirect_uri, state=state, issuer=issuer, tenant_ref=tenant_ref
            )
        return self._oidc.build_authorization_url(
            realm=issuer.value,
            redirect_uri=redirect_uri,
            state=state,
            nonce=nonce if self.login_hardening else None,
            code_challenge=code_challenge,
            extra_params=params,
        )

    def tenant_authorize_params(self, tenant_ref: TenantRef | None) -> dict[str, str] | None:
        """Authorization-request parameters that bind a token to
        ``tenant_ref`` (Auth0: ``organization``). ``None`` when this provider
        can't request a tenant-bound token. Called with ``None`` for an
        ordinary login, where the default adds nothing."""
        del tenant_ref
        return None

    def exchange_code(
        self,
        *,
        code: str,
        redirect_uri: str,
        issuer: IssuerRef,
        code_verifier: str | None = None,
        nonce: str | None = None,
        callback_issuer: str | None = None,
    ) -> TokenSet:
        """Exchange ``code``. With ``nonce``, the response must carry an ID
        token, which is validated (OIDC Core §3.1.3.7). With
        ``callback_issuer`` (RFC 9207 ``iss``), it must name ``issuer``."""
        if callback_issuer is not None and self._oidc.issuer_key(callback_issuer) != issuer.value:
            raise TokenInvalid("Authorization response issuer does not match the login attempt")
        tokens = self._oidc.exchange_authorization_code(
            realm=issuer.value, code=code, redirect_uri=redirect_uri, code_verifier=code_verifier
        )
        if nonce is not None:
            if not tokens.id_token:
                raise TokenInvalid("OIDC provider did not return an ID token")
            self._oidc.verify_id_token(
                tokens.id_token, key=issuer.value, nonce=nonce, access_token=tokens.access_token
            )
        return tokens

    def refresh(self, *, refresh_token: str, issuer: IssuerRef) -> TokenSet:
        return self._oidc.refresh_tokens(realm=issuer.value, refresh_token=refresh_token)

    def revoke_refresh_token(self, *, refresh_token: str, issuer: IssuerRef) -> bool:
        return self._oidc.revoke_token(realm=issuer.value, token=refresh_token)

    def build_logout_url(
        self,
        *,
        issuer: IssuerRef,
        redirect_uri: str | None = None,
        id_token_hint: str | None = None,
    ) -> str:
        return self._oidc.build_logout_url(realm=issuer.value, redirect_uri=redirect_uri, id_token_hint=id_token_hint)

    def verify_token(self, token: str) -> VerifiedClaims:
        return self.claims_from_payload(self._oidc.verify_access_token(token))

    def claims_from_payload(self, payload: dict[str, Any]) -> VerifiedClaims:
        """``map_claims`` plus the host's trust policy, for a payload already
        verified by any means (JWT signature, RFC 7662 introspection, userinfo)."""
        try:
            claims = self.map_claims(payload)
        except ValueError as exc:
            raise TokenInvalid(str(exc)) from exc
        return enforce_trust_policy(claims, claims.trust_domain or self.trust_domain(claims))

    def authorization_endpoint_url(self, issuer: IssuerRef) -> str:
        return self._oidc.policy(issuer.value).authorization_endpoint

    @abstractmethod
    def map_claims(self, payload: dict[str, Any]) -> VerifiedClaims:
        """Translate a verified token payload into ``VerifiedClaims``."""
        raise NotImplementedError
