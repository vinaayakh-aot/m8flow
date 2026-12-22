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
from urllib.parse import quote

import jwt
import requests

from m8flow_backend.integrations.auth.base.errors import ProviderUnavailable, TokenInvalid
from m8flow_backend.integrations.auth.base.oidc import JWKS_CACHE_TTL_SECONDS, IssuerPolicy, OidcClient
from m8flow_backend.integrations.auth.oidc.settings import SAFE_ALGORITHMS, IssuerConfig, OidcSettings

logger = logging.getLogger(__name__)

_HTTP_TIMEOUT_SECONDS = 10
_ID_TOKEN_TYPES = frozenset({"id", "id_token", "idtoken"})
#: Claims only an ID token carries (OIDC Core §2, §3.1.3.6, §3.3.2.11).
_ID_TOKEN_ONLY_CLAIMS = ("nonce", "at_hash", "c_hash", "s_hash")
_USERINFO_CACHE_SECONDS = 300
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

    def issuer_key(self, issuer: str) -> str | None:
        config = self._settings.resolve(issuer)
        return config.key if config is not None else None

    # --- discovery ----------------------------------------------------------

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

    def reset_cache(self) -> None:
        super().reset_cache()
        with self._discovery_lock:
            self._discovery.clear()
        with self._introspection_lock:
            self._introspection.clear()

    # --- policy ---------------------------------------------------------------

    def policy(self, key: str) -> IssuerPolicy:
        """The issuer's policy, built from its (cached, issuer-checked)
        discovery document. Every engine operation goes through here, so no
        endpoint or key is used before discovery has been validated."""
        config = self.config(key)
        document = self.discovery(config.key)
        internal = _internal_rewriter(config)

        def endpoint(name: str, *, required: bool = True, back_channel: bool = True) -> str | None:
            value = document.get(name)
            if isinstance(value, str) and value:
                return internal(value) if back_channel else value
            if required:
                raise ProviderUnavailable(f"OpenID discovery for issuer {config.key!r} omitted {name}")
            return None

        return IssuerPolicy(
            key=config.key,
            client_id=config.client_id,
            authorization_endpoint=endpoint("authorization_endpoint", back_channel=False) or "",
            token_endpoint=endpoint("token_endpoint") or "",
            end_session_endpoint=(
                endpoint("end_session_endpoint", required=False, back_channel=False)
                or config.end_session_endpoint
                or ""
            ),
            jwks_uri=endpoint("jwks_uri"),
            introspection_endpoint=endpoint("introspection_endpoint", required=False),
            userinfo_endpoint=endpoint("userinfo_endpoint", required=False),
            revocation_endpoint=endpoint("revocation_endpoint", required=False),
            scopes=self._scopes(config, document),
            authorize_params=dict(config.authorize_params),
            logout_params={"client_id": config.client_id},
            algorithms=self._algorithms(config, document),
            leeway_seconds=config.leeway_seconds,
            strict_keys=True,
            jwks_refetch_cooldown=config.jwks_refetch_cooldown_seconds,
            # Negotiated per call, so a client-auth problem never blocks token checks.
            client_auth=lambda url: self._client_auth(config, self._client_auth_method(config, document), url),
            internal_url=internal,
        )

    @staticmethod
    def _scopes(config: IssuerConfig, document: dict[str, Any]) -> tuple[str, ...]:
        scopes = list(config.scopes)
        if "openid" not in scopes:
            scopes.insert(0, "openid")
        # A refresh token needs offline_access at Okta, Entra and Auth0.
        advertised = document.get("scopes_supported")
        if (
            config.request_offline_access
            and isinstance(advertised, list)
            and "offline_access" in advertised
            and "offline_access" not in scopes
        ):
            scopes.append("offline_access")
        return tuple(scopes)

    @staticmethod
    def _algorithms(config: IssuerConfig, document: dict[str, Any]) -> tuple[str, ...]:
        if config.algorithms:
            return config.algorithms
        advertised = document.get("id_token_signing_alg_values_supported")
        if isinstance(advertised, list):
            allowed = tuple(alg for alg in advertised if alg in SAFE_ALGORITHMS)
            if allowed:
                return allowed
        return ("RS256",)

    # --- client authentication ----------------------------------------------

    def client_auth_method(self, realm: str) -> str:
        config = self.config(realm)
        return self._client_auth_method(config, self.discovery(config.key))

    @staticmethod
    def _client_auth_method(config: IssuerConfig, document: dict[str, Any]) -> str:
        if config.client_auth:
            return config.client_auth
        advertised = document.get("token_endpoint_auth_methods_supported")
        if not config.client_secret and not config.private_key_path:
            # A public client (RFC 6749 §2.1): client_id only, PKCE required.
            return "none"
        # OIDC Discovery: absent means client_secret_basic.
        if not isinstance(advertised, list) or not advertised or "client_secret_basic" in advertised:
            return "client_secret_basic"
        if "client_secret_post" in advertised:
            return "client_secret_post"
        if "private_key_jwt" in advertised and config.private_key_path:
            return "private_key_jwt"
        raise ProviderUnavailable(f"No supported client authentication method for issuer {config.key!r}: {advertised}")

    def _client_auth(self, config: IssuerConfig, method: str, endpoint: str) -> tuple[dict[str, str], dict[str, str]]:
        if method == "none":
            return {"client_id": config.client_id}, {}
        if method == "client_secret_basic":
            # RFC 6749 §2.3.1: form-urlencode both parts before base64.
            raw = f"{quote(config.client_id, safe='')}:{quote(config.client_secret, safe='')}"
            return {}, {"Authorization": "Basic " + base64.b64encode(raw.encode()).decode()}
        if method == "client_secret_post":
            return {"client_id": config.client_id, "client_secret": config.client_secret}, {}
        return {
            "client_id": config.client_id,
            "client_assertion_type": _CLIENT_ASSERTION_TYPE,
            "client_assertion": self._client_assertion(config, audience=endpoint),
        }, {}

    def client_auth_for(self, realm: str) -> tuple[dict[str, str], dict[str, str]]:
        policy = self.policy(realm)
        return policy.client_auth(policy.token_endpoint)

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

    def audience_is_allowed(self, payload: dict[str, Any]) -> bool:
        if looks_like_id_token(payload):
            return False
        config = self._settings.resolve(payload.get("iss"))
        if config is None:
            return False
        aud = payload.get("aud")
        audiences = [aud] if isinstance(aud, str) else [a for a in aud if isinstance(a, str)] if isinstance(aud, list) else []
        if set(audiences) & set(config.accepted_audiences):
            return True
        # Cognito-style access tokens name the client in ``client_id`` and
        # carry no ``aud``; accepted only when the issuer opts in.
        return (
            config.accept_client_id_claim
            and not audiences
            and payload.get("client_id") == config.client_id
        )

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
        policy = self.policy(config.key)
        endpoint = policy.introspection_endpoint
        if not endpoint:
            raise ProviderUnavailable(f"OpenID discovery for issuer {config.key!r} omitted introspection_endpoint")
        fields, headers = policy.client_auth(endpoint)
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

    # --- access-token validation (userinfo strategy) ------------------------

    def validate_with_userinfo(self, token: str, config: IssuerConfig) -> dict[str, Any]:
        """Check an opaque access token by calling ``tokeninfo_endpoint``
        (which must name this client in ``aud``/``azp``) and then userinfo,
        cached by token hash like introspection."""
        cache_key = hashlib.sha256(f"userinfo\0{config.key}\0{token}".encode()).hexdigest()
        now = time.time()
        with self._introspection_lock:
            cached = self._introspection.get(cache_key)
            if cached is not None and cached[0] > now:
                return dict(cached[1])
        info = self._tokeninfo(token, config, now=now)
        payload = dict(self.userinfo(realm=config.key, access_token=token))
        if info.get("sub") is not None and info.get("sub") != payload.get("sub"):
            raise TokenInvalid("userinfo subject does not match the token")
        payload["iss"] = config.issuer
        exp = info.get("exp")
        expires_at = min(float(exp) if isinstance(exp, (int, float)) else now, now + config.introspection_cache_seconds)
        if expires_at > now:
            with self._introspection_lock:
                self._prune(now)
                self._introspection[cache_key] = (expires_at, dict(payload))
        return payload

    def _tokeninfo(self, token: str, config: IssuerConfig, *, now: float) -> dict[str, Any]:
        try:
            response = requests.get(
                config.tokeninfo_endpoint or "",
                params={"access_token": token},
                timeout=_HTTP_TIMEOUT_SECONDS,
            )
        except requests.RequestException as exc:
            raise ProviderUnavailable("tokeninfo request failed") from exc
        if response.status_code >= 500:
            raise ProviderUnavailable(f"tokeninfo failed with HTTP {response.status_code}")
        if not response.ok:
            raise TokenInvalid("Token is not active")
        try:
            info = response.json()
        except ValueError as exc:
            raise TokenInvalid("tokeninfo returned non-JSON") from exc
        if not isinstance(info, dict):
            raise TokenInvalid("tokeninfo returned an unexpected payload")
        for name in ("exp", "expires_in"):
            if isinstance(info.get(name), str) and info[name].isdigit():
                info[name] = int(info[name])
        if not isinstance(info.get("exp"), int) and isinstance(info.get("expires_in"), int):
            info["exp"] = int(now) + info["expires_in"]
        exp = info.get("exp")
        if isinstance(exp, (int, float)) and exp + config.leeway_seconds < now:
            raise TokenInvalid("Token has expired")
        accepted = {*config.accepted_audiences, config.client_id}
        if info.get("aud") not in accepted and info.get("azp") not in accepted:
            raise TokenInvalid("Token audience does not match the configured client")
        return info

    def enrich_from_userinfo(self, payload: dict[str, Any], token: str, config: IssuerConfig) -> dict[str, Any]:
        """``payload`` with missing claims filled from userinfo. The userinfo
        ``sub`` must match (OIDC Core §5.3.2); token claims always win."""
        sub = payload.get("sub")
        cache_key = hashlib.sha256(f"enrich\0{config.key}\0{sub}".encode()).hexdigest()
        now = time.time()
        with self._introspection_lock:
            cached = self._introspection.get(cache_key)
        if cached is not None and cached[0] > now:
            extra = cached[1]
        else:
            try:
                extra = self.userinfo(realm=config.key, access_token=token)
            except (TokenInvalid, ProviderUnavailable):
                logger.warning("userinfo enrichment failed for issuer %s", config.key, exc_info=True)
                return payload
            if extra.get("sub") != sub:
                logger.warning("userinfo enrichment ignored: subject mismatch for issuer %s", config.key)
                return payload
            with self._introspection_lock:
                self._prune(now)
                self._introspection[cache_key] = (now + _USERINFO_CACHE_SECONDS, dict(extra))
        return {**{k: v for k, v in extra.items() if k not in ("iss", "aud", "exp", "iat")}, **payload}

    def _prune(self, now: float) -> None:
        for key in [k for k, (expires, _) in self._introspection.items() if expires <= now]:
            del self._introspection[key]


def looks_like_id_token(payload: dict[str, Any]) -> bool:
    """Whether a verified JWT is an ID token presented as a bearer token.

    No single claim marks an ID token at every IdP, so several signals are
    combined: Keycloak's ``typ: ID``, Cognito's ``token_use: id``, and the
    claims only ID tokens carry. m8flow always sends a ``nonce`` when this
    provider signs a user in, so its own ID tokens always carry one."""
    typ = payload.get("typ")
    if isinstance(typ, str) and typ.strip().lower() in _ID_TOKEN_TYPES:
        return True
    if payload.get("token_use") == "id":
        return True
    return any(claim in payload for claim in _ID_TOKEN_ONLY_CLAIMS)


def _internal_rewriter(config: IssuerConfig):
    """Rewrite a public URL from discovery onto ``config.internal_base_url``
    for back-channel calls (an IdP container reached by another host name)."""
    internal = (config.internal_base_url or "").rstrip("/")
    public = config.public_origin()
    if not internal or not public:
        return lambda url: url

    def rewrite(url: str) -> str:
        if url == public or url.startswith(public + "/"):
            return internal + url[len(public):]
        return url

    return rewrite
