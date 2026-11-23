"""Architecture ratchet for the auth seam's package layering, plus the
provider registry.

Layers: ``base`` (port, engine, neutral models) <- ``core`` (flows) <-
adapters (``keycloak``, ``oidc``). ``base`` imports neither ``core`` nor any
adapter, and adapters never import each other, so a second provider can
never quietly depend on Keycloak.
"""
from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

from m8flow_backend.integrations.auth import factory
from m8flow_backend.integrations.auth.base.errors import AuthProviderError

_AUTH = Path(factory.__file__).resolve().parent
_PKG = "m8flow_backend.integrations.auth"


def _imports(package: str) -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for path in (_AUTH / package).rglob("*.py"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                found.add((path.name, node.module))
            elif isinstance(node, ast.Import):
                found.update((path.name, alias.name) for alias in node.names)
    return found


@pytest.mark.parametrize(
    ("package", "forbidden"),
    [
        ("base", (f"{_PKG}.core", f"{_PKG}.keycloak", f"{_PKG}.oidc", f"{_PKG}.auth0")),
        ("core", (f"{_PKG}.keycloak", f"{_PKG}.oidc", f"{_PKG}.auth0")),
        ("oidc", (f"{_PKG}.keycloak", f"{_PKG}.auth0")),
        ("keycloak", (f"{_PKG}.oidc", f"{_PKG}.auth0")),
        # auth0 builds on the generic oidc provider, never on Keycloak.
        ("auth0", (f"{_PKG}.keycloak",)),
    ],
)
def test_auth_packages_respect_the_layering(package, forbidden):
    violations = sorted(
        f"{name} imports {module}" for name, module in _imports(package) if module.startswith(forbidden)
    )
    assert violations == []


@pytest.mark.parametrize(("name", "expected"), [("oidc", "OidcProvider"), ("auth0", "Auth0Provider")])
def test_selecting_a_non_keycloak_provider_never_imports_the_keycloak_adapter(tmp_path, name, expected):
    script = (
        "import os, sys\n"
        f"os.environ.update({{'M8FLOW_BACKEND_ENV': 'unit_testing', 'M8FLOW_AUTH_PROVIDER': '{name}',"
        " 'M8FLOW_OIDC_ISSUER': 'https://idp.example/', 'M8FLOW_OIDC_CLIENT_ID': 'c'})\n"
        "from m8flow_backend.integrations.auth import get_auth_provider\n"
        "provider = get_auth_provider()\n"
        "print(type(provider).__name__)\n"
        "print(any(m.startswith('m8flow_backend.integrations.auth.keycloak') for m in sys.modules))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, cwd=tmp_path, timeout=120, check=False
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == [expected, "False"]


def test_builtin_providers_are_keycloak_oidc_and_auth0():
    assert sorted(factory.BUILTIN_PROVIDERS) == ["auth0", "keycloak", "oidc"]
    assert factory.DEFAULT_AUTH_PROVIDER == "keycloak"


class _EntryPoint:
    def __init__(self, name, loaded=None, error=None):
        self.name = name
        self._loaded = loaded
        self._error = error

    def load(self):
        if self._error:
            raise self._error
        return self._loaded


def test_entry_point_providers_are_registered_but_cannot_replace_builtins(monkeypatch):
    def plugin_factory(settings):
        raise AssertionError("not built in this test")

    def hijack(settings):
        raise AssertionError("a plug-in must not replace a built-in")

    points = [
        _EntryPoint("MyIdP", plugin_factory),
        _EntryPoint("keycloak", hijack),
        _EntryPoint("broken", error=ImportError("missing dependency")),
    ]
    monkeypatch.setattr("importlib.metadata.entry_points", lambda group: points if group == factory.AUTH_PROVIDER_ENTRY_POINT_GROUP else [])
    monkeypatch.setattr(factory, "_registry", {})
    monkeypatch.setattr(factory, "_builtins_registered", type(factory._builtins_registered)())

    factory._ensure_builtins()

    assert factory._registry["myidp"] is plugin_factory
    assert factory._registry["keycloak"] is factory.BUILTIN_PROVIDERS["keycloak"]
    assert "broken" not in factory._registry


def test_unknown_provider_lists_the_registered_names(monkeypatch):
    monkeypatch.setenv("M8FLOW_AUTH_PROVIDER", "nope")
    factory.reset_auth_provider()

    with pytest.raises(AuthProviderError, match="Registered: .*keycloak.*oidc"):
        factory.get_auth_provider()
