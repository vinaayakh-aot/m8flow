"""The generic provider's realization of the ``OidcClient`` engine hooks.

Everything vendor-shaped comes from each issuer's OpenID Discovery document
(endpoints, signing algorithms, client-auth methods), so no URL is templated
here. The routing key the engine calls ``realm`` is the configured issuer key.

Access-token rules are the hardened ones the gap report asks for (this is a
new provider, so there is no existing behaviour to preserve): the audience
must name a configured API audience, ID tokens are refused, keys are filtered
on ``use``/``alg``, and the discovery ``issuer`` must equal the configured one.
"""
from __future__ import annotations

import base64
import hashlib
import logging
import threading
import time
import uuid
from typing import Any
from urllib.parse import quote, urlencode

import jwt
import requests
from jwt import PyJWK

from m8flow_backend.integrations.auth.base.errors import ProviderUnavailable, TokenInvalid
from m8flow_backend.integrations.auth.base.oidc import JWKS_CACHE_TTL_SECONDS, OidcClient
from m8flow_backend.integrations.auth.oidc.settings import SAFE_ALGORITHMS, IssuerConfig, OidcSettings

logger = logging.getLogger(__name__)

_HTTP_TIMEOUT_SECONDS = 10
_ID_TOKEN_TYPES = frozenset({"id", "id_token", "idtoken"})
_CLIENT_ASSERTION_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"


class GenericOidcClient(OidcClient):
    untrusted_issuer_message = "Token issuer is not a configured OIDC issuer"

    def __init__(self, settings: OidcSettings) -> None:
        super().__init__()
        self._settings = settings
        self._discovery_lock = threading.Lock()
        self._discovery: dict[str, tuple[float, dict[str, Any]]] = {}
        self._introspection_lock = threading.Lock()
        self._introspection: dict[str, tuple[float, dict[str, Any]]] = {}

    # --- issuer resolution --------------------------------------------------

    def config(self, realm: str) -> IssuerConfig:
        """The issuer for a routing key; an unknown key falls back to the
        default issuer, so a client-supplied identifier is never echoed into
        an IdP URL."""
        return self._settings.issuer_by_key(realm) or self._settings.default_issuer

    def realm_from_issuer(self, issuer: str) -> str | None:
        config = self._settings.resolve(issuer)
        return config.key if config is not None else None

    def issuer_is_allowed(self, issuer: str, *, realm: str) -> bool:
        config = self._settings.issuer_by_key(realm)
        return config is not None and config.matches(issuer)

    # --- discovery ----------------------------------------------------------

    def discovery_url(self, realm: str) -> str:
        return self.config(realm).discovery_document_url()

    def discovery(self, realm: str) -> dict[str, Any]:
        config = self.config(realm)
        now = time.monotonic()
        with self._discovery_lock:
            cached = self._discovery.get(config.key)
            if cached is not None and cached[0] > now:
                return cached[1]
        try:
            response = requests.get(config.discovery_document_url(), timeout=_HTTP_TIMEOUT_SECONDS)
            response.raise_for_status()
            document = response.json()
        except Exception as exc:
            raise ProviderUnavailable(f"Could not fetch OpenID discovery for issuer {config.key!r}") from exc
        if not isinstance(document, dict):
            raise ProviderUnavailable(f"OpenID discovery for issuer {config.key!r} is malformed")
        # OIDC Discovery §4.3: the document's issuer must equal the configured one.
        if document.get("issuer") != config.issuer:
            raise ProviderUnavailable(
                f"OpenID discovery issuer {document.get('issuer')!r} does not match configured {config.issuer!r}"
            )
        with self._discovery_lock:
            self._discovery[config.key] = (now + JWKS_CACHE_TTL_SECONDS, document)
        return document

    def _endpoint(self, realm: str, name: str, *, required: bool = True) -> str | None:
        value = self.discovery(realm).get(name)
        if isinstance(value, str) and value:
            return value
        if required:
            raise ProviderUnavailable(f"OpenID discovery for issuer {realm!r} omitted {name}")
        return None

    def token_url(self, realm: str) -> str:
        return self._endpoint(realm, "token_endpoint")

    def authorization_endpoint(self, realm: str) -> str:
        return self._endpoint(realm, "authorization_endpoint")

    def logout_endpoint(self, realm: str) -> str:
        return self._endpoint(realm, "end_session_endpoint", required=False) or ""

    def reset_cache(self) -> None:
        super().reset_cache()
        with self._discovery_lock:
            self._discovery.clear()
        with self._introspection_lock:
            self._introspection.clear()

    # --- authorization / logout --------------------------------------------

    def build_authorization_url(self, *, realm: str, redirect_uri: str, state: str, prompt: str | None = None) -> str:
        config = self.config(realm)
        params: dict[str, str] = {
            "client_id": config.client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(config.scopes),
            "state": state,
        }
        if prompt:
            params["prompt"] = prompt
        for key, value in config.authorize_params.items():
            params.setdefault(key, value)
        return f"{self.authorization_endpoint(realm)}?{urlencode(params)}"

    def build_logout_url(self, *, realm: str, redirect_uri: str | None = None, id_token_hint: str | None = None) -> str:
        """RP-Initiated Logout when the issuer advertises an end-session
        endpoint; otherwise local-only logout (back to ``redirect_uri``)."""
        endpoint = self.logout_endpoint(realm)
        if not endpoint:
            return redirect_uri or "/"
        params: dict[str, str] = {"client_id": self.config(realm).client_id}
        if id_token_hint:
            params["id_token_hint"] = id_token_hint
        if redirect_uri:
            params["post_logout_redirect_uri"] = redirect_uri
        return f"{endpoint}?{urlencode(params)}"

    # --- client authentication ----------------------------------------------

    def client_id(self) -> str:
        return self._settings.default_issuer.client_id

    def client_id_for(self, realm: str) -> str:
        return self.config(realm).client_id

    def client_auth_params(self) -> dict[str, str]:
        return self.client_auth_for(self._settings.default_issuer.key)[0]

    def client_auth_method(self, realm: str) -> str:
        config = self.config(realm)
        if config.client_auth:
            return config.client_auth
        advertised = self.discovery(realm).get("token_endpoint_auth_methods_supported")
        # OIDC Discovery: absent means client_secret_basic.
        if not isinstance(advertised, list) or not advertised or "client_secret_basic" in advertised:
            return "client_secret_basic"
        if "client_secret_post" in advertised:
            return "client_secret_post"
        if "private_key_jwt" in advertised and config.private_key_path:
            return "private_key_jwt"
        raise ProviderUnavailable(f"No supported client authentication method for issuer {realm!r}: {advertised}")

    def client_auth_for(self, realm: str) -> tuple[dict[str, str], dict[str, str]]:
        config = self.config(realm)
        method = self.client_auth_method(realm)
        if method == "client_secret_basic":
            # RFC 6749 §2.3.1: form-urlencode both parts before base64.
            raw = f"{quote(config.client_id, safe='')}:{quote(config.client_secret, safe='')}"
            return {}, {"Authorization": "Basic " + base64.b64encode(raw.encode()).decode()}
        if method == "client_secret_post":
            return {"client_id": config.client_id, "client_secret": config.client_secret}, {}
        return {
            "client_id": config.client_id,
            "client_assertion_type": _CLIENT_ASSERTION_TYPE,
            "client_assertion": self._client_assertion(config, audience=self.token_url(realm)),
        }, {}

    @staticmethod
    def _client_assertion(config: IssuerConfig, *, audience: str) -> str:
        """RFC 7523 ``private_key_jwt`` assertion with a ``kid`` header (Entra
        certificate credentials and most IdPs need it to pick the key)."""
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.serialization import load_pem_private_key

        with open(config.private_key_path or "", "rb") as handle:
            private_key = load_pem_private_key(handle.read(), password=None)
        algorithm = "ES256" if isinstance(private_key, ec.EllipticCurvePrivateKey) else "RS256"
        now = int(time.time())
        headers = {"kid": config.private_key_id} if config.private_key_id else {}
        return jwt.encode(
            {
                "iss": config.client_id,
                "sub": config.client_id,
                "aud": audience,
                "jti": uuid.uuid4().hex,
                "iat": now,
                "exp": now + 60,
            },
            private_key,
            algorithm=algorithm,
            headers=headers,
        )

    # --- access-token validation (jwt strategy) ------------------------------

    def supported_algorithms(self, realm: str) -> tuple[str, ...]:
        config = self.config(realm)
        # Always load discovery first: it enforces the issuer-equality check
        # before any key from this issuer is trusted.
        document = self.discovery(realm)
        if config.algorithms:
            return config.algorithms
        advertised = document.get("id_token_signing_alg_values_supported")
        if isinstance(advertised, list):
            allowed = tuple(alg for alg in advertised if alg in SAFE_ALGORITHMS)
            if allowed:
                return allowed
        return ("RS256",)

    def leeway_seconds(self, realm: str) -> int:
        return self.config(realm).leeway_seconds

    def signing_key(self, jwks: dict[str, Any], kid: str | None, alg: str):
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
            except (jwt.PyJWTError, ValueError, TypeError):
                continue
        return None

    def audience_is_allowed(self, payload: dict[str, Any]) -> bool:
        typ = payload.get("typ")
        if isinstance(typ, str) and typ.strip().lower() in _ID_TOKEN_TYPES:
            return False
        config = self._settings.resolve(payload.get("iss"))
        if config is None:
            return False
        aud = payload.get("aud")
        audiences = [aud] if isinstance(aud, str) else [a for a in aud if isinstance(a, str)] if isinstance(aud, list) else []
        return bool(set(audiences) & set(config.accepted_audiences))

    # --- access-token validation (introspection strategy) -------------------

    def introspect(self, token: str, config: IssuerConfig) -> dict[str, Any]:
        """RFC 7662 introspection, cached by token hash until the earlier of
        the token's ``exp`` and ``introspection_cache_seconds``."""
        cache_key = hashlib.sha256(f"{config.key}\0{token}".encode()).hexdigest()
        now = time.time()
        with self._introspection_lock:
            cached = self._introspection.get(cache_key)
            if cached is not None and cached[0] > now:
                return dict(cached[1])
        endpoint = self._endpoint(config.key, "introspection_endpoint")
        fields, headers = self.client_auth_for(config.key)
        try:
            response = requests.post(
                endpoint,
                data={"token": token, "token_type_hint": "access_token", **fields},
                headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json", **headers},
                timeout=_HTTP_TIMEOUT_SECONDS,
            )
        except requests.RequestException as exc:
            raise ProviderUnavailable("Token introspection request failed") from exc
        if response.status_code >= 500:
            raise ProviderUnavailable(f"Token introspection failed with HTTP {response.status_code}")
        if not response.ok:
            raise TokenInvalid("Token introspection was rejected")
        try:
            payload = response.json()
        except ValueError as exc:
            raise TokenInvalid("Token introspection returned non-JSON") from exc
        payload = self._check_introspection(payload, config, now=now)
        exp = payload.get("exp")
        expires_at = min(float(exp) if isinstance(exp, (int, float)) else now, now + config.introspection_cache_seconds)
        if expires_at > now:
            with self._introspection_lock:
                self._prune(now)
                self._introspection[cache_key] = (expires_at, dict(payload))
        return payload

    def _check_introspection(self, payload: Any, config: IssuerConfig, *, now: float) -> dict[str, Any]:
        if not isinstance(payload, dict) or payload.get("active") is not True:
            raise TokenInvalid("Token is not active")
        iss = payload.get("iss")
        if iss is not None and not config.matches(iss):
            raise TokenInvalid(self.untrusted_issuer_message)
        exp = payload.get("exp")
        if isinstance(exp, (int, float)) and exp + config.leeway_seconds < now:
            raise TokenInvalid("Token has expired")
        aud = payload.get("aud")
        audiences = {aud} if isinstance(aud, str) else {a for a in aud if isinstance(a, str)} if isinstance(aud, list) else set()
        if not (audiences & set(config.accepted_audiences)) and payload.get("client_id") != config.client_id:
            raise TokenInvalid("Token audience does not match the configured client")
        payload = dict(payload)
        payload.setdefault("iss", config.issuer)
        if not payload.get("sub"):
            raise TokenInvalid("Token introspection response has no sub")
        return payload

    def _prune(self, now: float) -> None:
        for key in [k for k, (expires, _) in self._introspection.items() if expires <= now]:
            del self._introspection[key]
