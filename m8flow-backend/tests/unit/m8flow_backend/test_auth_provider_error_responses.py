"""An auth-provider error a route doesn't handle becomes a clear response,
not a 500: an unsupported capability is 501, a directory rejection is 400."""
from __future__ import annotations

import pytest
from flask import Flask

from m8flow_backend.helpers.response_helper import handle_api_errors
from m8flow_backend.integrations.auth.base.errors import (
    CapabilityNotSupported,
    DirectoryRequestRejected,
    ProviderUnavailable,
)
from m8flow_backend.startup.error_handlers import register_error_handlers


def _raise(error: Exception):
    def view():
        raise error

    return view


@pytest.fixture
def app():
    app = Flask(__name__)
    register_error_handlers(app)
    app.add_url_rule("/unsupported", "unsupported", _raise(CapabilityNotSupported("directory_admin")))
    app.add_url_rule("/rejected", "rejected", _raise(DirectoryRequestRejected("Password is too weak")))
    app.add_url_rule("/down", "down", _raise(ProviderUnavailable("idp down")))
    app.add_url_rule("/decorated", "decorated", handle_api_errors(_raise(CapabilityNotSupported("group_admin"))))
    app.add_url_rule(
        "/decorated-rejected", "decorated_rejected", handle_api_errors(_raise(DirectoryRequestRejected("taken")))
    )
    return app


def test_an_unsupported_capability_is_501(app):
    response = app.test_client().get("/unsupported")

    assert response.status_code == 501
    assert response.get_json()["error_code"] == "identity_provider_capability_not_supported"


def test_a_directory_rejection_is_400_with_the_provider_message(app):
    response = app.test_client().get("/rejected")

    assert response.status_code == 400
    assert response.get_json() == {
        "error_code": "identity_provider_rejected_request",
        "message": "Password is too weak",
    } | {k: v for k, v in response.get_json().items() if k not in {"error_code", "message"}}


def test_an_unreachable_provider_stays_a_500(app):
    assert app.test_client().get("/down").status_code == 500


def test_handle_api_errors_maps_them_too(app):
    client = app.test_client()

    assert client.get("/decorated").status_code == 501
    rejected = client.get("/decorated-rejected")
    assert rejected.status_code == 400
    assert rejected.get_json()["message"] == "taken"
