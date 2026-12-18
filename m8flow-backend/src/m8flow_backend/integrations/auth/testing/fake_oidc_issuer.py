"""In-process fake OpenID Connect issuer for tests.

Serves discovery, JWKS, token (authorization_code + refresh_token), RFC 7662
introspection and end-session, through drop-in ``get``/``post`` callables a
test installs over ``requests.get``/``requests.post``. URLs can be laid out
like Auth0, Entra ID, Okta or Keycloak, and tokens signed with RS256 or ES256,
so any OIDC-engine provider is exercised without any network.

Per-user claims come from ``claims_for(username)``, called every time a token
is minted, so a refresh reflects state a test (or a fake admin API) changed
since login. ``internal_base`` serves the same issuer at a second, back-channel
base URL, as a containerized IdP does.

Usage::

    issuer = FakeOidcIssuer("https://tenant.auth0.example/", shape="auth0")
    monkeypatch.setattr("requests.get", issuer.get)
    monkeypatch.setattr("requests.post", issuer.post)
"""
from __future__ import annotations

import base64
import json
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote

import jwt
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from jwt.algorithms import ECAlgorithm, RSAAlgorithm


class _Response:
    def __init__(self, payload: Any, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code
        self.ok = 200 <= status_code < 300
        self.text = json.dumps(payload)

    def raise_for_status(self) -> None:
        if not self.ok:
            import requests

            raise requests.HTTPError(f"http {self.status_code}")

    def json(self) -> Any:
        return self._payload


#: Path layouts per shape, so no URL looks like Keycloak's /realms/<x>/protocol/...
_PATHS = {
    "auth0": {"authorize": "authorize", "token": "oauth/token", "jwks": ".well-known/jwks.json",
              "introspect": "oauth/introspect", "logout": "oidc/logout"},
    "entra": {"authorize": "oauth2/v2.0/authorize", "token": "oauth2/v2.0/token", "jwks": "discovery/v2.0/keys",
              "introspect": "oauth2/v2.0/introspect", "logout": "oauth2/v2.0/logout"},
    "okta": {"authorize": "v1/authorize", "token": "v1/token", "jwks": "v1/keys",
             "introspect": "v1/introspect", "logout": "v1/logout"},
    "keycloak": {"authorize": "protocol/openid-connect/auth", "token": "protocol/openid-connect/token",
                 "jwks": "protocol/openid-connect/certs", "introspect": "protocol/openid-connect/token/introspect",
                 "logout": "protocol/openid-connect/logout"},
}


@dataclass
class FakeOidcIssuer:
    issuer: str
    shape: str = "okta"
    client_id: str = "m8flow-client"
    client_secret: str = "m8flow-secret"
    audience: str = "https://api.m8flow.example"
    algorithm: str = "RS256"
    #: Advertised ``token_endpoint_auth_methods_supported`` (None = omitted).
    auth_methods: list[str] | None = field(default_factory=lambda: ["client_secret_basic", "client_secret_post"])
    end_session: bool = True
    introspection: bool = True
    #: Public key to accept for ``private_key_jwt`` client assertions.
    client_assertion_key: Any = None
    #: Claims added to every user token (e.g. roles, org_id, tid, groups).
    extra_claims: dict[str, Any] = field(default_factory=dict)
    #: Claims for one user, read at every mint (so refresh re-reads them).
    claims_for: Callable[[str], dict[str, Any]] | None = None
    #: A second base URL serving the same issuer (back-channel fetches).
    internal_base: str | None = None
    discovery_issuer_override: str | None = None
    calls: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.base = self.issuer.rstrip("/")
        if self.algorithm.startswith("ES"):
            self._private_key = ec.generate_private_key(ec.SECP256R1())
            jwk = json.loads(ECAlgorithm.to_jwk(self._private_key.public_key()))
        else:
            self._private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            jwk = json.loads(RSAAlgorithm.to_jwk(self._private_key.public_key()))
        jwk.update({"kid": "fake-kid-1", "use": "sig", "alg": self.algorithm})
        self.jwks = {"keys": [jwk]}
        self._codes: dict[str, str] = {}
        self._refresh: dict[str, str] = {}
        self._opaque: dict[str, dict[str, Any]] = {}
        self._revoked: set[str] = set()

    # --- URLs -----------------------------------------------------------------

    def url(self, name: str) -> str:
        return f"{self.base}/{_PATHS[self.shape][name]}"

    @property
    def discovery_url(self) -> str:
        return f"{self.base}/.well-known/openid-configuration"

    def discovery_document(self) -> dict[str, Any]:
        document: dict[str, Any] = {
            "issuer": self.discovery_issuer_override or self.issuer,
            "authorization_endpoint": self.url("authorize"),
            "token_endpoint": self.url("token"),
            "jwks_uri": self.url("jwks"),
            "id_token_signing_alg_values_supported": [self.algorithm],
            "response_types_supported": ["code"],
            "code_challenge_methods_supported": ["S256"],
        }
        if self.auth_methods is not None:
            document["token_endpoint_auth_methods_supported"] = list(self.auth_methods)
        if self.end_session:
            document["end_session_endpoint"] = self.url("logout")
        if self.introspection:
            document["introspection_endpoint"] = self.url("introspect")
        return document

    # --- token minting (also used directly by tests) -------------------------

    def sign(self, claims: dict[str, Any], *, kid: str = "fake-kid-1", key: Any = None, algorithm: str | None = None) -> str:
        return jwt.encode(claims, key or self._private_key, algorithm=algorithm or self.algorithm, headers={"kid": kid})

    def access_token(self, username: str, **overrides: Any) -> str:
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": self.issuer,
            "sub": f"sub-{username}",
            "aud": [self.audience],
            "azp": self.client_id,
            "iat": now,
            "exp": now + 3600,
            "jti": secrets.token_hex(8),
            "preferred_username": username,
            "email": f"{username}@example.test",
            **self.extra_claims,
            **self._user_claims(username),
        }
        claims.update(overrides)
        return self.sign({k: v for k, v in claims.items() if v is not None})

    def id_token(self, username: str, **overrides: Any) -> str:
        return self.access_token(username, aud=self.client_id, typ="ID", nonce="n", **overrides)

    def opaque_token(self, username: str, *, active: bool = True, **overrides: Any) -> str:
        token = secrets.token_urlsafe(24)
        now = int(time.time())
        self._opaque[token] = {
            "active": active,
            "iss": self.issuer,
            "sub": f"sub-{username}",
            "client_id": self.client_id,
            "aud": self.audience,
            "exp": now + 3600,
            "username": username,
            "preferred_username": username,
            **self.extra_claims,
            **self._user_claims(username),
            **overrides,
        }
        return token

    def _user_claims(self, username: str) -> dict[str, Any]:
        return dict(self.claims_for(username)) if self.claims_for is not None else {}

    def revoke(self, token: str) -> None:
        self._revoked.add(token)

    def issue_code(self, username: str) -> str:
        code = secrets.token_urlsafe(12)
        self._codes[code] = username
        return code

    # --- HTTP ----------------------------------------------------------------

    def _public(self, url: str) -> str:
        internal = (self.internal_base or "").rstrip("/")
        return self.base + url[len(internal):] if internal and url.startswith(internal + "/") else url

    def get(self, url: str, timeout: Any = None, **kwargs: Any) -> _Response:
        url = self._public(url)
        self.calls.append({"method": "GET", "url": url})
        if url == self.discovery_url:
            return _Response(self.discovery_document())
        if url == self.url("jwks"):
            return _Response(self.jwks)
        return _Response({"error": "not_found"}, 404)

    def post(self, url: str, data: Any = None, headers: Any = None, timeout: Any = None, **kwargs: Any) -> _Response:
        url = self._public(url)
        form = dict(data or {})
        headers = dict(headers or {})
        self.calls.append({"method": "POST", "url": url, "data": form, "headers": headers})
        if url == self.url("token"):
            if not self._client_authenticated(form, headers, audience=url):
                return _Response({"error": "invalid_client"}, 401)
            return self._token(form)
        if url == self.url("introspect") and self.introspection:
            if not self._client_authenticated(form, headers, audience=url):
                return _Response({"error": "invalid_client"}, 401)
            token = form.get("token", "")
            entry = self._opaque.get(token)
            if entry is None or token in self._revoked:
                return _Response({"active": False})
            return _Response(dict(entry))
        return _Response({"error": "not_found"}, 404)

    def _client_authenticated(self, form: dict[str, str], headers: dict[str, str], *, audience: str) -> bool:
        authorization = headers.get("Authorization", "")
        if authorization.startswith("Basic "):
            user, _, password = base64.b64decode(authorization[6:]).decode().partition(":")
            return unquote(user) == self.client_id and unquote(password) == self.client_secret
        if form.get("client_assertion_type") == "urn:ietf:params:oauth:client-assertion-type:jwt-bearer":
            if self.client_assertion_key is None:
                return False
            try:
                claims = jwt.decode(
                    form.get("client_assertion", ""),
                    self.client_assertion_key,
                    algorithms=["RS256", "ES256"],
                    audience=audience,
                )
            except jwt.PyJWTError:
                return False
            return claims.get("iss") == claims.get("sub") == self.client_id
        return form.get("client_id") == self.client_id and form.get("client_secret") == self.client_secret

    def _token(self, form: dict[str, str]) -> _Response:
        grant = form.get("grant_type")
        if grant == "authorization_code":
            username = self._codes.pop(form.get("code", ""), None)
        elif grant == "refresh_token":
            username = self._refresh.get(form.get("refresh_token", ""))
        else:
            return _Response({"error": "unsupported_grant_type"}, 400)
        if username is None:
            return _Response({"error": "invalid_grant"}, 400)
        refresh = secrets.token_urlsafe(16)
        self._refresh[refresh] = username
        return _Response(
            {
                "access_token": self.access_token(username),
                "id_token": self.id_token(username),
                "refresh_token": refresh,
                "token_type": "Bearer",
                "expires_in": 3600,
            }
        )
