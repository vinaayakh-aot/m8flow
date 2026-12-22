"""A small Auth0 Management API v2 client.

It gets a ``client_credentials`` token for the Management API, caches it until
shortly before expiry, pages list endpoints, and retries a rate-limited call
(``429``) once after ``Retry-After``. Each client keeps one pooled
``requests.Session``, so calls reuse a kept-alive connection instead of a new
TCP + TLS handshake each. Every call goes through ``_send``, so tests can
install a fake in one place.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any
from urllib.parse import quote

import requests

from m8flow_backend.integrations.auth.base.errors import ProviderUnavailable

logger = logging.getLogger(__name__)

_TIMEOUT_SECONDS = 15
_TOKEN_EXPIRY_MARGIN_SECONDS = 60
_MAX_RETRY_AFTER_SECONDS = 5
_PAGE_SIZE = 50


def _send(session: requests.Session, method: str, url: str, **kwargs: Any) -> requests.Response:
    """Every Management API HTTP request (tests replace this function)."""
    return session.request(method, url, **kwargs)


class ManagementApiError(ProviderUnavailable):
    def __init__(self, message: str, *, status: int | None = None, detail: str = "") -> None:
        super().__init__(message)
        self.status = status
        #: Auth0's own error message, without the request line.
        self.detail = detail


class Auth0ManagementClient:
    def __init__(self, *, base_url: str, token_url: str, audience: str, client_id: str, client_secret: str) -> None:
        self._base_url = base_url.rstrip("/")
        self._token_url = token_url
        self._audience = audience
        self._client_id = client_id
        self._client_secret = client_secret
        self._token: str | None = None
        self._token_expires_at = 0.0
        self._lock = threading.Lock()
        # One connection pool per client, shared by its concurrent lookups
        # (urllib3's pool is thread-safe; the Management API sets no cookies).
        self._http = requests.Session()

    @staticmethod
    def segment(value: str) -> str:
        """One URL path segment (Auth0 ids contain ``|``)."""
        return quote(str(value), safe="")

    # --- token ----------------------------------------------------------

    def _access_token(self) -> str:
        with self._lock:
            if self._token and time.monotonic() < self._token_expires_at:
                return self._token
            response = _send(
                self._http,
                "POST",
                self._token_url,
                json={
                    "grant_type": "client_credentials",
                    "client_id": self._client_id,
                    "client_secret": self._client_secret,
                    "audience": self._audience,
                },
                timeout=_TIMEOUT_SECONDS,
            )
            if response.status_code != 200:
                raise ManagementApiError(
                    f"Auth0 Management API token request failed ({response.status_code})", status=response.status_code
                )
            payload = response.json()
            token = payload.get("access_token")
            if not isinstance(token, str) or not token:
                raise ManagementApiError("Auth0 Management API token response has no access_token")
            expires_in = int(payload.get("expires_in") or 300)
            self._token = token
            self._token_expires_at = time.monotonic() + max(expires_in - _TOKEN_EXPIRY_MARGIN_SECONDS, 1)
            return token

    # --- calls ----------------------------------------------------------

    def call(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
        allow_404: bool = False,
    ) -> Any:
        url = f"{self._base_url}/{path.lstrip('/')}"
        for attempt in (1, 2):
            response = _send(
                self._http,
                method,
                url,
                params=params,
                json=json,
                headers={"Authorization": f"Bearer {self._access_token()}"},
                timeout=_TIMEOUT_SECONDS,
            )
            if response.status_code == 429 and attempt == 1:
                retry_after = _retry_after_seconds(response)
                logger.warning("Auth0 Management API rate-limited %s %s; retrying in %ss", method, path, retry_after)
                time.sleep(retry_after)
                continue
            break
        if response.status_code == 404 and allow_404:
            return None
        if response.status_code == 401:
            with self._lock:
                self._token = None
        if response.status_code >= 400:
            detail = _error_text(response)
            raise ManagementApiError(
                f"Auth0 Management API {method} {path} failed ({response.status_code}): {detail}",
                status=response.status_code,
                detail=detail,
            )
        if response.status_code == 204 or not response.content:
            return None
        return response.json()

    def get(self, path: str, *, params: dict[str, Any] | None = None, allow_404: bool = False) -> Any:
        return self.call("GET", path, params=params, allow_404=allow_404)

    def post(self, path: str, json: Any = None) -> Any:
        return self.call("POST", path, json=json)

    def patch(self, path: str, json: Any) -> Any:
        return self.call("PATCH", path, json=json)

    def put(self, path: str, json: Any) -> Any:
        return self.call("PUT", path, json=json)

    def delete(self, path: str, json: Any = None, *, allow_404: bool = False) -> Any:
        return self.call("DELETE", path, json=json, allow_404=allow_404)

    def paginate(self, path: str, *, key: str, params: dict[str, Any] | None = None, limit: int | None = None) -> list[Any]:
        """Every item of a paged list endpoint (``page``/``per_page`` with
        ``include_totals``), stopping at ``limit`` items when given."""
        items: list[Any] = []
        page = 0
        while True:
            query = {**(params or {}), "page": page, "per_page": _PAGE_SIZE, "include_totals": "true"}
            payload = self.get(path, params=query)
            batch = payload.get(key, []) if isinstance(payload, dict) else (payload or [])
            items.extend(batch)
            total = payload.get("total") if isinstance(payload, dict) else None
            if limit is not None and len(items) >= limit:
                return items[:limit]
            if not batch or len(batch) < _PAGE_SIZE or (isinstance(total, int) and len(items) >= total):
                return items
            page += 1


def _retry_after_seconds(response: requests.Response) -> float:
    try:
        value = float(response.headers.get("Retry-After") or 1)
    except ValueError:
        value = 1.0
    return min(max(value, 0.0), _MAX_RETRY_AFTER_SECONDS)


def _error_text(response: requests.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return response.text[:200]
    if isinstance(payload, dict):
        return str(payload.get("message") or payload.get("error_description") or payload.get("error") or "")[:200]
    return ""
