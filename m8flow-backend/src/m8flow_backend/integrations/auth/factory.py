"""Resolve the active ``AuthProvider`` from configuration.

Selection key: ``M8FLOW_AUTH_PROVIDER`` (default ``keycloak``). Built-ins:
``keycloak``, ``oidc`` (any OpenID Connect provider, configured by env
vars only) and ``auth0`` (Auth0 Organizations as tenants). Another implementation registers with ``register_auth_provider``
or ships an ``m8flow.auth_providers`` entry point; call sites keep using
``get_auth_provider()``.

The process holds one instance (lazy singleton). Request-time code and
non-request bootstrap both need the provider, and today's Keycloak access is
already process-global env-driven functions — a Flask app-context accessor
would force an app context on paths that don't have one. Tests call
``reset_auth_provider()``.

Registered factories receive the neutral ``AuthSettings`` envelope (see
``integrations.auth.settings``), not raw environment access — they convert
it into their own typed settings before constructing. ``get_auth_provider()``
itself stays zero-arg: it resolves ``AuthSettings.from_env()`` internally, so
none of this module's ~20 existing call sites change.
"""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable

from m8flow_backend.integrations.auth.base.errors import AuthProviderError
from m8flow_backend.integrations.auth.base.provider import AuthProvider
from m8flow_backend.integrations.auth.settings import AUTH_PROVIDER_ENV, DEFAULT_AUTH_PROVIDER, AuthSettings

__all__ = [
    "AUTH_PROVIDER_ENV",
    "DEFAULT_AUTH_PROVIDER",
    "get_auth_provider",
    "register_auth_provider",
    "reset_auth_provider",
]

logger = logging.getLogger(__name__)

_registry: dict[str, Callable[[AuthSettings], AuthProvider]] = {}
_instance: AuthProvider | None = None
_lock = threading.Lock()
# Process-wide "done once" flag; an Event avoids rebinding a module global.
_builtins_registered = threading.Event()


def register_auth_provider(name: str, factory: Callable[[AuthSettings], AuthProvider]) -> None:
    """Register (or replace) a provider factory under ``name``. ``factory``
    receives the neutral ``AuthSettings`` envelope and converts it into its
    own typed settings before constructing the provider."""
    key = name.strip().lower()
    if not key:
        raise AuthProviderError("Auth provider name must be non-empty")
    _registry[key] = factory


def reset_auth_provider() -> None:
    """Drop the cached instance so the next ``get_auth_provider()`` rebuilds it.

    Also clears Keycloak's process-global settings cache when the Keycloak
    package is importable, so a rebuilt provider can ``configure()`` cleanly.
    """
    global _instance
    with _lock:
        _instance = None
    try:
        from m8flow_backend.integrations.auth.keycloak.settings import reset_keycloak_settings

        reset_keycloak_settings()
    except ImportError:
        # Keycloak adapter not installed: no settings cache to reset.
        pass


def get_auth_provider() -> AuthProvider:
    """Return the process-wide active provider, creating it on first use."""
    global _instance
    if _instance is not None:
        return _instance
    with _lock:
        if _instance is None:
            _instance = _build_auth_provider()
        return _instance


#: Entry-point group an out-of-tree package uses to ship a provider without
#: editing this file: ``[project.entry-points."m8flow.auth_providers"]``
#: ``myidp = "my_pkg.provider:build"`` where ``build(settings: AuthSettings)``
#: returns an ``AuthProvider``. Built-in names cannot be overridden this way.
AUTH_PROVIDER_ENTRY_POINT_GROUP = "m8flow.auth_providers"


def _build_keycloak_provider(settings: AuthSettings) -> AuthProvider:
    from m8flow_backend.integrations.auth.keycloak.provider import KeycloakAuthProvider
    from m8flow_backend.integrations.auth.keycloak.settings import KeycloakSettings

    return KeycloakAuthProvider(KeycloakSettings.from_env(settings.raw))


def _build_oidc_provider(settings: AuthSettings) -> AuthProvider:
    from m8flow_backend.integrations.auth.oidc.provider import OidcProvider
    from m8flow_backend.integrations.auth.oidc.settings import OidcSettings

    return OidcProvider(OidcSettings.from_env(settings.raw))


def _build_auth0_provider(settings: AuthSettings) -> AuthProvider:
    from m8flow_backend.integrations.auth.auth0.provider import Auth0Provider
    from m8flow_backend.integrations.auth.auth0.settings import Auth0Settings

    return Auth0Provider(Auth0Settings.from_env(settings.raw))


#: Built-in providers. Each factory imports its adapter lazily, so selecting
#: one never imports another (``M8FLOW_AUTH_PROVIDER=oidc`` never loads Keycloak).
BUILTIN_PROVIDERS: dict[str, Callable[[AuthSettings], AuthProvider]] = {
    DEFAULT_AUTH_PROVIDER: _build_keycloak_provider,
    "oidc": _build_oidc_provider,
    "auth0": _build_auth0_provider,
}


def _register_entry_point_providers() -> None:
    from importlib.metadata import entry_points

    for entry_point in entry_points(group=AUTH_PROVIDER_ENTRY_POINT_GROUP):
        name = entry_point.name.strip().lower()
        if not name or name in BUILTIN_PROVIDERS or name in _registry:
            continue
        try:
            factory = entry_point.load()
        except Exception:
            logger.warning("auth provider entry point %r failed to load", entry_point.name, exc_info=True)
            continue
        register_auth_provider(name, factory)


def _ensure_builtins() -> None:
    if _builtins_registered.is_set():
        return
    for name, factory in BUILTIN_PROVIDERS.items():
        _registry[name] = factory  # as before: built-ins win over earlier registrations
    _register_entry_point_providers()
    _builtins_registered.set()


def _build_auth_provider() -> AuthProvider:
    _ensure_builtins()
    settings = AuthSettings.from_env()
    factory = _registry.get(settings.provider)
    if factory is None:
        known = ", ".join(sorted(_registry)) or "(none)"
        raise AuthProviderError(f"Unknown auth provider {settings.provider!r}. Registered: {known}")
    return factory(settings)
