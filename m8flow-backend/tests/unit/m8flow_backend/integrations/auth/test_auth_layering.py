"""Architecture ratchet for the auth seam's package layering, plus the
provider registry.

Layers: ``base`` (port, engine, neutral models) <- ``core`` (flows) <-
adapters. ``base`` imports neither ``core`` nor any adapter, and an adapter
imports another adapter only where ``_BUILDS_ON`` says it does, so a new
provider can never quietly depend on Keycloak. Adapters are discovered (every
sub-package other than the layers below), so a new one is checked without
editing this file.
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


#: Sub-packages that are layers, not adapters. ``testing`` holds harnesses
#: and fakes for tests; no production layer may import it.
_LAYERS = ("base", "core", "testing")

#: The adapters each adapter may import. auth0 builds on the generic oidc
#: provider, never on Keycloak.
_BUILDS_ON = {"auth0": {"oidc"}}


def _adapters() -> tuple[str, ...]:
    return tuple(
        sorted(
            path.name
            for path in _AUTH.iterdir()
            if path.is_dir() and (path / "__init__.py").exists() and path.name not in _LAYERS
        )
    )


def _forbidden_for(package: str) -> tuple[str, ...]:
    if package == "base":
        names = ("core", "testing", *_adapters())
    elif package == "core":
        names = ("testing", *_adapters())
    else:
        names = ("testing", *(a for a in _adapters() if a != package and a not in _BUILDS_ON.get(package, set())))
    return tuple(f"{_PKG}.{name}" for name in names)


def test_adapter_discovery_finds_the_builtin_providers():
    assert set(factory.BUILTIN_PROVIDERS) <= set(_adapters())


@pytest.mark.parametrize("package", ["base", "core", *_adapters()])
def test_auth_packages_respect_the_layering(package):
    forbidden = _forbidden_for(package)
    violations = sorted(
        f"{name} imports {module}"
        for name, module in _imports(package)
        if any(module == f or module.startswith(f"{f}.") for f in forbidden)
    )
    assert violations == []


@pytest.mark.parametrize("host_package", ["m8flow_backend.auth", "m8flow_backend.routes"])
def test_the_auth_seam_never_imports_host_auth_or_routes(host_package):
    """Imports point into the seam only: host code calls the seam, never the
    other way round."""
    violations = sorted(
        f"{name} imports {module}"
        for name, module in _imports(".")
        if module == host_package or module.startswith(f"{host_package}.")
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
