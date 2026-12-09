"""Regression tests for the API documentation exposure gate.

``/docs``, ``/redoc`` and ``/openapi.json`` publish the complete API surface,
so they are opt-in and never served in production. These tests build the
application explicitly and inject every authentication value, so they do not
depend on the developer's environment.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.app.auth.config import AuthSettings
from backend.app.main import create_app

DOC_ROUTES = ("/docs", "/redoc", "/openapi.json")


def _auth_settings(
    auth_mode: str,
    *,
    host: str = "127.0.0.1",
    dev_auth_enabled: bool = False,
) -> AuthSettings:
    return AuthSettings(
        host=host,
        auth_mode=auth_mode,
        dev_auth_enabled=dev_auth_enabled,
        issuer="https://auth.example.com/realms/opspilot",
        audience="opspilot-api",
        jwks_url="https://auth.example.com/realms/opspilot/protocol/openid-connect/certs",
        roles_claim="roles",
        tenant_claim="tenant_id",
        dev_tenant_id=None,
        cors_origins=[],
        allow_http_jwks=False,
    )


def _build_app(
    tmp_path,
    auth_mode: str,
    *,
    enable_api_docs: bool | None = None,
    host: str = "127.0.0.1",
) -> FastAPI:
    return create_app(
        db_path=str(tmp_path / "app.sqlite"),
        auth_settings=_auth_settings(auth_mode, host=host),
        orchestration_service=None,
        enable_api_docs=enable_api_docs,
    )


def _assert_routes_hidden(app: FastAPI) -> None:
    client = TestClient(app)
    for route in DOC_ROUTES:
        response = client.get(route)
        assert response.status_code == 404, f"{route} must not be served"
    assert app.openapi_url is None


def test_production_hides_all_documentation_routes(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OPSPILOT_ENABLE_API_DOCS", raising=False)

    app = _build_app(tmp_path, "production")

    _assert_routes_hidden(app)


def test_production_honors_explicit_false(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPSPILOT_ENABLE_API_DOCS", "false")

    app = _build_app(tmp_path, "production")

    _assert_routes_hidden(app)


@pytest.mark.parametrize("value", ["true", "1", "yes", "on"])
def test_production_flag_cannot_enable_documentation(
    tmp_path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    # A production process must never publish its API surface, even when the
    # opt-in flag is set or passed programmatically.
    monkeypatch.setenv("OPSPILOT_ENABLE_API_DOCS", value)

    env_app = _build_app(tmp_path, "production")
    kwarg_app = _build_app(tmp_path, "production", enable_api_docs=True)

    _assert_routes_hidden(env_app)
    _assert_routes_hidden(kwarg_app)


def test_missing_setting_fails_closed(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OPSPILOT_ENABLE_API_DOCS", raising=False)

    production_app = _build_app(tmp_path, "production")
    development_app = _build_app(tmp_path, "development")

    _assert_routes_hidden(production_app)
    _assert_routes_hidden(development_app)


@pytest.mark.parametrize("value", ["maybe", "ture", "2", "yes please"])
def test_malformed_setting_fails_closed(
    tmp_path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    # A typo or a mangled shell expansion must not enable the routes, and it
    # must not crash application construction either.
    monkeypatch.setenv("OPSPILOT_ENABLE_API_DOCS", value)

    app = _build_app(tmp_path, "development")

    _assert_routes_hidden(app)


def test_surrounding_whitespace_is_tolerated(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPSPILOT_ENABLE_API_DOCS", "  true  ")

    app = _build_app(tmp_path, "development")

    assert app.openapi_url == "/openapi.json"
    assert TestClient(app).get("/docs").status_code == 200


def test_explicit_development_opt_in_serves_documentation(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPSPILOT_ENABLE_API_DOCS", "true")

    app = _build_app(tmp_path, "development")
    client = TestClient(app)

    assert app.openapi_url == "/openapi.json"
    assert client.get("/docs").status_code == 200
    assert client.get("/redoc").status_code == 200
    schema = client.get("/openapi.json")
    assert schema.status_code == 200
    assert schema.json()["info"]["title"] == "OpsPilot API"


def test_development_on_a_public_address_fails_closed(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Development mode is only a safe opt-in on a loopback bind.
    monkeypatch.setenv("OPSPILOT_ENABLE_API_DOCS", "true")

    app = _build_app(tmp_path, "development", host="0.0.0.0")

    _assert_routes_hidden(app)


def test_development_false_setting_is_honored(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPSPILOT_ENABLE_API_DOCS", "false")

    app = _build_app(tmp_path, "development")

    _assert_routes_hidden(app)
