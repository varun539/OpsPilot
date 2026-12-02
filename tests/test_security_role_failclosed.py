"""Fail-closed RBAC regression tests (Phase 26.4 security follow-up).

The reported finding was ``has_minimum_role([], "viewer") is True``: the shared
role-ranking helper applied its own ``viewer`` default, so any principal whose
role list happened to be empty silently satisfied viewer authorization.

These tests pin the corrected contract:

- the helper fails closed for empty, unknown and malformed roles;
- the documented ``viewer`` default is established exactly once, in the trusted
  JWT verification path (``normalize_roles``), never in the helper;
- FastAPI and the MCP transport share that one ranking policy.
"""

from __future__ import annotations

import time
from unittest.mock import MagicMock

import jwt
import pytest
from conftest import TEST_TENANT_ID, provision_tenant_database
from fastapi.testclient import TestClient
from mcp.server.auth.provider import AccessToken

from backend.app.auth.config import AuthSettings
from backend.app.auth.dependencies import get_current_principal, has_minimum_role
from backend.app.auth.jwt import JWTVerifier
from backend.app.auth.models import Principal
from backend.app.main import create_app
from backend.app.mcp_server import auth as mcp_auth
from backend.app.mcp_server.auth import require_mcp_role
from backend.app.mcp_server.exceptions import MCPToolError

SECRET = "role-failclosed-test-secret-0123456789"
ISSUER = "https://issuer.example.com/"
AUDIENCE = "opspilot-api"


class FakeProvider:
    model = "fake"

    def generate_structured(
        self,
        *,
        system_instructions,
        user_input,
        output_schema,
        timeout=None,
        max_output_tokens=None,
    ):
        from backend.app.agent.models import InvestigationPlan
        from backend.app.rag.models import InvestigationReport

        if output_schema.__name__ == "InvestigationPlan":
            output = InvestigationPlan(selected_tools=[], rationale="synthetic")
        else:
            output = InvestigationReport(
                summary="s",
                incident_category="x",
                evidence_status="insufficient",
            )
        result = MagicMock()
        result.output = output
        result.usage = None
        result.model = "fake"
        return result


class _SigningKey:
    key = SECRET


class _StaticJWKClient:
    """Stands in for a JWKS endpoint; never performs network access."""

    def get_signing_key_from_jwt(self, token: str) -> _SigningKey:
        return _SigningKey()


def _settings(**overrides) -> AuthSettings:
    values = {
        "auth_mode": "production",
        "issuer": ISSUER,
        "audience": AUDIENCE,
        "jwks_url": "https://issuer.example.com/.well-known/jwks.json",
        "algorithms": ["HS256"],
        "host": "127.0.0.1",
    }
    values.update(overrides)
    return AuthSettings(**values)


def _verifier() -> JWTVerifier:
    verifier = JWTVerifier(_settings())
    verifier._client_instance = lambda: _StaticJWKClient()  # type: ignore[method-assign]
    return verifier


def _token(*, roles=("viewer",), include_roles: bool = True) -> str:
    now = int(time.time())
    claims: dict = {
        "sub": "user-a",
        "iss": ISSUER,
        "aud": AUDIENCE,
        "iat": now,
        "exp": now + 300,
        "tenant_id": TEST_TENANT_ID,
    }
    if include_roles:
        claims["roles"] = roles
    return jwt.encode(claims, SECRET, algorithm="HS256")


def _app(tmp_path):
    settings = AuthSettings(
        auth_mode="development",
        dev_auth_enabled=True,
        host="127.0.0.1",
        dev_tenant_id=TEST_TENANT_ID,
    )
    return create_app(
        db_path=str(provision_tenant_database(tmp_path / "app.sqlite")),
        checkpoint_db_path=str(tmp_path / "checkpoints.sqlite"),
        auth_settings=settings,
        llm_provider=FakeProvider(),
    )


def _as(app, roles: list[str]) -> None:
    app.dependency_overrides[get_current_principal] = lambda: Principal(
        subject="subject-a", roles=list(roles), tenant_id=TEST_TENANT_ID
    )


def _access_token(*, roles) -> AccessToken:
    return AccessToken(
        token="synthetic",
        client_id=f"{TEST_TENANT_ID}:user-a",
        scopes=[],
        expires_at=None,
        resource=None,
        subject="user-a",
        claims={
            "opspilot_principal": {
                "subject": "user-a",
                "roles": roles,
                "scopes": [],
                "tenant_id": TEST_TENANT_ID,
            }
        },
    )


# 1. Empty roles cannot pass viewer authorization.
def test_empty_role_list_cannot_pass_viewer_authorization(tmp_path) -> None:
    assert has_minimum_role([], "viewer") is False

    app = _app(tmp_path)
    _as(app, [])
    with TestClient(app) as client:
        assert client.get("/api/v1/incidents").status_code == 403


# 2. Empty roles cannot pass operator authorization.
def test_empty_role_list_cannot_pass_operator_authorization(tmp_path) -> None:
    assert has_minimum_role([], "operator") is False

    app = _app(tmp_path)
    _as(app, [])
    with TestClient(app) as client:
        response = client.post("/api/v1/incidents", json={"title": "t"})
    assert response.status_code == 403


# 3. Empty roles cannot pass admin authorization.
def test_empty_role_list_cannot_pass_admin_authorization() -> None:
    assert has_minimum_role([], "admin") is False
    assert has_minimum_role((), "admin") is False


# 4. A valid viewer keeps viewer-level reads.
def test_valid_viewer_can_read_viewer_routes(tmp_path) -> None:
    assert has_minimum_role(["viewer"], "viewer") is True

    app = _app(tmp_path)
    _as(app, ["viewer"])
    with TestClient(app) as client:
        assert client.get("/api/v1/incidents").status_code == 200


# 5. A viewer cannot perform operator mutations.
def test_viewer_cannot_perform_operator_mutations(tmp_path) -> None:
    app = _app(tmp_path)
    _as(app, ["viewer"])
    with TestClient(app) as client:
        response = client.post("/api/v1/incidents", json={"title": "t"})
    assert response.status_code == 403


# 6. A valid operator keeps operator permissions (and inherited reads).
def test_valid_operator_retains_operator_permissions(tmp_path) -> None:
    assert has_minimum_role(["operator"], "viewer") is True
    assert has_minimum_role(["operator"], "operator") is True
    assert has_minimum_role(["operator"], "admin") is False

    app = _app(tmp_path)
    _as(app, ["operator"])
    with TestClient(app) as client:
        assert client.post("/api/v1/incidents", json={"title": "op"}).status_code == 201
        assert client.get("/api/v1/incidents").status_code == 200


# 7. A valid admin keeps admin and inherited permissions.
def test_valid_admin_retains_admin_permissions(tmp_path) -> None:
    assert has_minimum_role(["admin"], "viewer") is True
    assert has_minimum_role(["admin"], "operator") is True
    assert has_minimum_role(["admin"], "admin") is True

    app = _app(tmp_path)
    _as(app, ["admin"])
    with TestClient(app) as client:
        assert client.post("/api/v1/incidents", json={"title": "admin"}).status_code == 201
        assert client.get("/api/v1/incidents").status_code == 200


# 8. Unknown roles fail closed.
def test_unknown_roles_fail_closed(tmp_path) -> None:
    assert has_minimum_role(["superuser"], "viewer") is False
    # An unrecognized requirement is never satisfiable, even by an admin.
    assert has_minimum_role(["admin"], "superuser") is False

    app = _app(tmp_path)
    _as(app, ["superuser"])
    with TestClient(app) as client:
        assert client.get("/api/v1/incidents").status_code == 403


# 9. Malformed role claims fail closed.
@pytest.mark.parametrize(
    "malformed",
    [
        12345,
        None,
        # An unrecognized dict shape must not be flattened into role grants: a
        # department or group literally named "admin" is not a role claim.
        {"department": "admin"},
        {"unexpected": {"nested": "admin"}},
    ],
)
def test_malformed_role_claims_fail_closed(malformed) -> None:
    principal = _verifier().verify(_token(roles=malformed))
    # Malformed claims never grant more than the documented least-privilege
    # default, and never satisfy anything above it.
    assert principal.roles == ["viewer"]
    assert has_minimum_role(principal.roles, "viewer") is True
    assert has_minimum_role(principal.roles, "operator") is False
    assert has_minimum_role(principal.roles, "admin") is False


def test_mixed_role_list_grants_only_explicitly_named_roles() -> None:
    # Non-string entries are dropped; they can never synthesize a role. The
    # "admin" here is asserted verbatim by the signed token, not inferred.
    principal = _verifier().verify(_token(roles=["admin", 7]))
    assert principal.roles == ["admin"]

    principal = _verifier().verify(_token(roles=[7, None, {"x": 1}]))
    assert principal.roles == ["viewer"]
    assert has_minimum_role(principal.roles, "operator") is False


def test_malformed_mcp_principal_claims_fail_closed(monkeypatch) -> None:
    monkeypatch.setattr(mcp_auth, "get_access_token", lambda: _access_token(roles="viewer"))
    with pytest.raises(MCPToolError):
        require_mcp_role("viewer")


# 10. Missing role claims cannot escalate privileges.
def test_missing_role_claim_cannot_escalate(tmp_path) -> None:
    principal = _verifier().verify(_token(include_roles=False))
    assert principal.roles == ["viewer"]
    assert has_minimum_role(principal.roles, "viewer") is True
    assert has_minimum_role(principal.roles, "operator") is False
    assert has_minimum_role(principal.roles, "admin") is False

    app = _app(tmp_path)
    app.dependency_overrides[get_current_principal] = lambda: principal
    with TestClient(app) as client:
        assert client.get("/api/v1/incidents").status_code == 200
        assert client.post("/api/v1/incidents", json={"title": "t"}).status_code == 403


def test_missing_mcp_principal_claims_fail_closed(monkeypatch) -> None:
    token = AccessToken(
        token="synthetic",
        client_id="client",
        scopes=[],
        expires_at=None,
        resource=None,
        subject="user-a",
        claims={},
    )
    monkeypatch.setattr(mcp_auth, "get_access_token", lambda: token)
    with pytest.raises(MCPToolError):
        require_mcp_role("viewer")


# 11. FastAPI and MCP apply identical role-ranking behaviour.
@pytest.mark.parametrize(
    ("roles", "minimum", "expected"),
    [
        ([], "viewer", False),
        ([], "operator", False),
        (["viewer"], "viewer", True),
        (["viewer"], "operator", False),
        (["operator"], "viewer", True),
        (["operator"], "admin", False),
        (["admin"], "admin", True),
        (["unknown"], "viewer", False),
    ],
)
def test_api_and_mcp_share_role_ranking(monkeypatch, roles, minimum, expected) -> None:
    assert has_minimum_role(roles, minimum) is expected

    monkeypatch.setattr(mcp_auth, "get_access_token", lambda: _access_token(roles=roles))
    if expected:
        context = require_mcp_role(minimum)
        assert context is not None
        assert context.principal.roles == roles
    else:
        with pytest.raises(MCPToolError):
            require_mcp_role(minimum)


# 12. The documented viewer default is established in trusted verification only.
def test_viewer_default_originates_in_trusted_verification_path() -> None:
    principal = _verifier().verify(_token(include_roles=False))
    assert principal.roles == ["viewer"]
    # The helper itself never invents the role.
    assert has_minimum_role([], "viewer") is False


def test_roleless_principal_is_denied_across_api_and_mcp(tmp_path, monkeypatch) -> None:
    app = _app(tmp_path)
    _as(app, [])
    with TestClient(app) as client:
        assert client.get("/api/v1/incidents").status_code == 403
        assert client.post("/api/v1/incidents", json={"title": "t"}).status_code == 403

    monkeypatch.setattr(mcp_auth, "get_access_token", lambda: _access_token(roles=[]))
    with pytest.raises(MCPToolError):
        require_mcp_role("viewer")
