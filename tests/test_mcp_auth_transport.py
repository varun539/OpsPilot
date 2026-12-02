"""Authenticated MCP transport tests (Phase 26.3.2 Stage 5).

The server under test is the real MCPServer wrapped in the SDK's stateful
StreamableHTTP app, with the SDK authentication middleware and the OpsPilot
JWT verifier adapter. Requests travel through httpx2's ASGI transport, so the
session manager, bearer authentication, per-request auth context and tenant
scoping are all exercised for real.

Signing uses a synthetic local HMAC key: no JWKS endpoint is contacted.
"""

from __future__ import annotations

import contextlib
import logging
import sqlite3
import time
from pathlib import Path

import anyio
import httpx2
import jwt
import pytest
from conftest import TEST_TENANT_ID, provision_tenant_database
from mcp.client._memory import InMemoryTransport
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.auth.provider import AccessToken

from backend.app.auth.config import AuthSettings
from backend.app.auth.models import Principal, TenantContext
from backend.app.auth.jwt import JWTVerifier
from backend.app.incidents import IncidentService
from backend.app.mcp_server import (
    JWTTokenVerifierAdapter,
    MCPTransportConfig,
    create_dependencies,
    create_server,
    create_streamable_http_app,
)
from backend.app.mcp_server.auth import (
    AUTHENTICATION_REQUIRED,
    get_mcp_auth_context,
)
from backend.app.mcp_server.exceptions import MCPToolError

SECRET = "phase26-synthetic-mcp-signing-secret-0123456789"
ISSUER = "https://issuer.example.com/"
AUDIENCE = "opspilot-api"
RESOURCE_URL = "http://127.0.0.1:8000/mcp"
BASE_URL = "http://testserver"
MCP_URL = f"{BASE_URL}/mcp"

TENANT_A = TEST_TENANT_ID
TENANT_B = "test-tenant-02"


def _run(coro):
    if hasattr(coro, "__await__"):
        async def _wrapper():
            return await coro
        return anyio.run(_wrapper)
    return anyio.run(coro)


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


def _verifier(settings: AuthSettings | None = None) -> JWTVerifier:
    verifier = JWTVerifier(settings or _settings())
    verifier._client_instance = lambda: _StaticJWKClient()  # type: ignore[method-assign]
    return verifier


def _claims(*, tenant: str | None, roles: list[str] | None = None, subject: str = "user-a", **overrides):
    now = int(time.time())
    claims: dict = {
        "sub": subject,
        "iss": ISSUER,
        "aud": AUDIENCE,
        "iat": now,
        "exp": now + 300,
        "roles": roles if roles is not None else ["viewer"],
    }
    if tenant is not None:
        claims["tenant_id"] = tenant
    claims.update(overrides)
    return claims


def _token(claims: dict, *, secret: str = SECRET, algorithm: str = "HS256") -> str:
    return jwt.encode(claims, secret, algorithm=algorithm)


def _config(**overrides) -> MCPTransportConfig:
    values = {
        "transport": "streamable-http",
        "host": "127.0.0.1",
        "port": 8000,
        "path": "/mcp",
        "resource_server_url": RESOURCE_URL,
        "allowed_hosts": ("testserver", "127.0.0.1:8000", "localhost:8000"),
        "allowed_origins": ("http://testserver", "http://127.0.0.1:8000"),
        "json_response": False,
    }
    values.update(overrides)
    return MCPTransportConfig(**values)


def _seed_tenant(db_path: Path, tenant_id: str) -> None:
    connection = sqlite3.connect(str(db_path))
    try:
        exists = connection.execute(
            "SELECT 1 FROM tenants WHERE id = ?", (tenant_id,)
        ).fetchone()
        if exists is None:
            connection.execute(
                "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
                (tenant_id, "active", "2026-01-01T00:00:00+00:00"),
            )
            connection.commit()
    finally:
        connection.close()


def _prepare(tmp_path: Path):
    """Two tenants with one incident each, in one migrated temporary database."""
    db_path = provision_tenant_database(tmp_path / "app.sqlite", tenant_id=TENANT_A)
    _seed_tenant(db_path, TENANT_B)
    service = IncidentService(db_path=db_path)
    incident_a = service.create_incident(
        title="tenant-a-only incident",
        tenant=TenantContext(tenant_id=TENANT_A, actor_subject="seed-a"),
    )
    incident_b = service.create_incident(
        title="tenant-b-only incident",
        tenant=TenantContext(tenant_id=TENANT_B, actor_subject="seed-b"),
    )
    return db_path, service, incident_a, incident_b


@contextlib.asynccontextmanager
async def _mcp_session(app, token: str | None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url=BASE_URL, headers=headers
    ) as client:
        async with streamable_http_client(MCP_URL, http_client=client) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                yield session


@contextlib.asynccontextmanager
async def _app(tmp_path: Path):
    db_path, service, incident_a, incident_b = _prepare(tmp_path)
    deps = create_dependencies(
        db_path=str(db_path),
        incident_service=service,
        transport_mode="streamable-http",
    )
    settings = _settings()
    server = create_server(
        deps,
        transport_config=_config(),
        auth_settings=settings,
        jwt_verifier=_verifier(settings),
    )
    app = create_streamable_http_app(server, _config())
    async with app.router.lifespan_context(app):
        yield app, service, incident_a, incident_b


def _text(result) -> str:
    return " ".join(getattr(part, "text", "") for part in result.content)


async def _initialize_request(client: httpx2.AsyncClient, token: str) -> httpx2.Response:
    return await client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "t20-harness", "version": "1"},
            },
        },
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
        },
    )


# T1
def test_t01_unauthenticated_request_is_rejected(tmp_path: Path) -> None:
    async def main():
        async with _app(tmp_path) as (app, _service, _a, _b):
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), base_url=BASE_URL
            ) as client:
                for headers in ({}, {"Authorization": "Bearer"}, {"Authorization": "Bearer  "}):
                    response = await client.post(
                        "/mcp",
                        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                        headers={"Accept": "application/json, text/event-stream", **headers},
                    )
                    assert response.status_code == 401
                    assert SECRET not in response.text
                    assert "Bearer" not in response.text

    _run(main)


# T2
@pytest.mark.parametrize(
    "token",
    ["", "not-a-jwt", "a.b", "....", "eyJhbGciOiJIUzI1NiJ9.not-base64.signature"],
)
def test_t02_malformed_tokens_are_rejected(tmp_path: Path, token: str) -> None:
    async def main():
        async with _app(tmp_path) as (app, _service, _a, _b):
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), base_url=BASE_URL
            ) as client:
                response = await client.post(
                    "/mcp",
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                    headers={
                        "Accept": "application/json, text/event-stream",
                        "Authorization": f"Bearer {token}",
                    },
                )
                assert response.status_code == 401

    _run(main)


# T3
def test_t03_invalid_signature_issuer_audience_and_expiry_are_rejected(tmp_path: Path) -> None:
    now = int(time.time())
    bad_tokens = {
        "signature": _token(_claims(tenant=TENANT_A), secret="a-different-synthetic-signing-key-0123456789"),
        "issuer": _token(_claims(tenant=TENANT_A, iss="https://attacker.example/")),
        "audience": _token(_claims(tenant=TENANT_A, aud="another-api")),
        "expired": _token(_claims(tenant=TENANT_A, iat=now - 600, exp=now - 60)),
        "not_yet_valid": _token(_claims(tenant=TENANT_A, nbf=now + 600, exp=now + 900)),
    }

    async def main():
        async with _app(tmp_path) as (app, _service, _a, _b):
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), base_url=BASE_URL
            ) as client:
                for label, token in bad_tokens.items():
                    response = await _initialize_request(client, token)
                    assert response.status_code == 401, label

    _run(main)


# T4
def test_t04_token_without_tenant_claim_fails_closed_for_tenant_tools(tmp_path: Path) -> None:
    token = _token(_claims(tenant=None))

    async def main():
        async with _app(tmp_path) as (app, _service, _a, _b):
            async with _mcp_session(app, token) as session:
                result = await session.call_tool("list_incidents", {})
                assert result.is_error is True
                assert "tenant context required" in _text(result)
                assert TENANT_A not in _text(result)

                # Diagnostics never touch tenant-owned storage, so a verified
                # principal without a tenant may still use them.
                diagnostic = await session.call_tool(
                    "analyze_logs", {"log_text": "ERROR boom"}
                )
                assert diagnostic.is_error is False

    _run(main)


# T5
def test_t05_malformed_tenant_claim_rejects_token(tmp_path: Path) -> None:
    tokens = [
        _token(_claims(tenant=tenant))
        for tenant in ("bad tenant", "../etc", "x" * 65, "", 42)
    ]

    async def main():
        async with _app(tmp_path) as (app, _service, _a, _b):
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), base_url=BASE_URL
            ) as client:
                for token in tokens:
                    response = await _initialize_request(client, token)
                    assert response.status_code == 401

    _run(main)


# T6
def test_t06_viewer_reads_only_own_tenant_records(tmp_path: Path) -> None:
    token_a = _token(_claims(tenant=TENANT_A))

    async def main():
        async with _app(tmp_path) as (app, _service, incident_a, _incident_b):
            async with _mcp_session(app, token_a) as session:
                fetched = await session.call_tool("get_incident", {"incident_id": incident_a.id})
                assert fetched.is_error is False
                assert fetched.structured_content["title"] == "tenant-a-only incident"

                listed = await session.call_tool("list_incidents", {})
                assert listed.is_error is False
                titles = [item["title"] for item in listed.structured_content["incidents"]]
                assert titles == ["tenant-a-only incident"]
                assert "tenant-b-only incident" not in titles

                history = await session.call_tool(
                    "get_incident_history", {"incident_id": incident_a.id}
                )
                assert history.is_error is False
                assert history.structured_content["incident"]["id"] == incident_a.id

    _run(main)


# T7
def test_t07_viewer_cannot_write(tmp_path: Path) -> None:
    token = _token(_claims(tenant=TENANT_A, roles=["viewer"]))

    async def main():
        async with _app(tmp_path) as (app, service, incident_a, _b):
            async with _mcp_session(app, token) as session:
                create = await session.call_tool("create_incident", {"title": "denied"})
                assert create.is_error is True
                assert "insufficient permissions" in _text(create)

                ticket = await session.call_tool(
                    "create_ticket", {"incident_id": incident_a.id, "title": "denied"}
                )
                assert ticket.is_error is True
                assert "insufficient permissions" in _text(ticket)

            # Nothing was written by the denied calls.
            assert service.list_incidents(
                tenant=TenantContext(tenant_id=TENANT_A, actor_subject="check")
            )[0].id == incident_a.id
            assert len(
                service.list_incidents(
                    tenant=TenantContext(tenant_id=TENANT_A, actor_subject="check")
                )
            ) == 1

    _run(main)


# T8
def test_t08_operator_can_create_incident_and_ticket(tmp_path: Path) -> None:
    token = _token(_claims(tenant=TENANT_A, roles=["operator"]))

    async def main():
        async with _app(tmp_path) as (app, service, _incident_a, _b):
            async with _mcp_session(app, token) as session:
                created = await session.call_tool(
                    "create_incident", {"title": "operator created", "severity": "high"}
                )
                assert created.is_error is False
                incident_id = created.structured_content["id"]
                assert "tenant_id" not in created.structured_content

                ticket = await session.call_tool(
                    "create_ticket",
                    {"incident_id": incident_id, "title": "follow up", "priority": "high"},
                )
                assert ticket.is_error is False
                assert ticket.structured_content["incident_id"] == incident_id
                assert "tenant_id" not in ticket.structured_content

            tenant = TenantContext(tenant_id=TENANT_A, actor_subject="check")
            assert len(service.list_tickets(incident_id, tenant=tenant)) == 1

    _run(main)


# T9
def test_t09_cross_tenant_read_is_indistinguishable_from_missing(tmp_path: Path) -> None:
    token_b = _token(_claims(tenant=TENANT_B, subject="user-b"))

    async def main():
        async with _app(tmp_path) as (app, _service, incident_a, incident_b):
            async with _mcp_session(app, token_b) as session:
                fetched = await session.call_tool("get_incident", {"incident_id": incident_a.id})
                assert fetched.is_error is True
                assert "record not found" in _text(fetched)
                body = fetched.model_dump_json()
                assert incident_a.id not in body
                assert "tenant-a-only incident" not in body
                assert TENANT_A not in body

                missing = await session.call_tool("get_incident", {"incident_id": "missing"})
                assert missing.is_error is True
                assert _text(missing) == _text(fetched)

                own = await session.call_tool("get_incident", {"incident_id": incident_b.id})
                assert own.is_error is False

    _run(main)


# T10
def test_t10_cross_tenant_list_surface_is_empty(tmp_path: Path) -> None:
    token_b = _token(_claims(tenant=TENANT_B, subject="user-b"))

    async def main():
        async with _app(tmp_path) as (app, _service, _a, _b):
            async with _mcp_session(app, token_b) as session:
                listed = await session.call_tool("list_incidents", {"limit": 100})
                assert listed.is_error is False
                assert [item["title"] for item in listed.structured_content["incidents"]] == [
                    "tenant-b-only incident"
                ]

    _run(main)


# T11
def test_t11_session_cannot_be_reused_with_another_tenants_token(tmp_path: Path) -> None:
    token_a = _token(_claims(tenant=TENANT_A))
    token_b = _token(_claims(tenant=TENANT_B, subject="user-b"))

    async def main():
        async with _app(tmp_path) as (app, _service, _a, _b):
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), base_url=BASE_URL
            ) as client:
                opened = await _initialize_request(client, token_a)
                assert opened.status_code == 200
                session_id = opened.headers["mcp-session-id"]

                reuse = await client.post(
                    "/mcp",
                    json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                    headers={
                        "Authorization": f"Bearer {token_b}",
                        "mcp-session-id": session_id,
                        "Accept": "application/json, text/event-stream",
                    },
                )
                assert reuse.status_code == 404
                assert "Session not found" in reuse.text
                assert token_b not in reuse.text

                # The owning credential still works.
                own = await client.post(
                    "/mcp",
                    json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                    headers={
                        "Authorization": f"Bearer {token_a}",
                        "mcp-session-id": session_id,
                        "Accept": "application/json, text/event-stream",
                    },
                )
                assert own.status_code in {200, 202}

    _run(main)


# T12
def test_t12_concurrent_tenants_do_not_cross_contaminate(tmp_path: Path) -> None:
    token_a = _token(_claims(tenant=TENANT_A, subject="same-subject"))
    token_b = _token(_claims(tenant=TENANT_B, subject="same-subject"))
    seen: dict[str, set[str]] = {"a": set(), "b": set()}

    async def main():
        async with _app(tmp_path) as (app, _service, _a, _b):
            async def drain(token: str, key: str) -> None:
                async with _mcp_session(app, token) as session:
                    for _ in range(5):
                        result = await session.call_tool("list_incidents", {"limit": 100})
                        assert result.is_error is False
                        for item in result.structured_content["incidents"]:
                            seen[key].add(item["title"])

            async with anyio.create_task_group() as group:
                group.start_soon(drain, token_a, "a")
                group.start_soon(drain, token_b, "b")

    _run(main)
    assert seen["a"] == {"tenant-a-only incident"}
    assert seen["b"] == {"tenant-b-only incident"}


# T13
def test_t13_tenant_id_argument_cannot_select_tenant(tmp_path: Path) -> None:
    token_b = _token(_claims(tenant=TENANT_B, subject="user-b"))

    async def main():
        async with _app(tmp_path) as (app, _service, _a, _b):
            async with _mcp_session(app, token_b) as session:
                smuggled = await session.call_tool(
                    "list_incidents", {"tenant_id": TENANT_A, "limit": 100}
                )
                if smuggled.is_error:
                    assert "tenant-a-only incident" not in smuggled.model_dump_json()
                else:
                    titles = [
                        item["title"] for item in smuggled.structured_content["incidents"]
                    ]
                    assert titles == ["tenant-b-only incident"]

    _run(main)


# T14
def test_t14_stdio_tenant_tools_fail_closed(tmp_path: Path) -> None:
    db_path, service, incident_a, _b = _prepare(tmp_path)

    async def main():
        deps = create_dependencies(
            db_path=str(db_path), incident_service=service, transport_mode="stdio"
        )
        server = create_server(deps)
        async with InMemoryTransport(server) as streams:
            read, write = streams
            async with ClientSession(read, write) as session:
                await session.initialize()
                for name, arguments in (
                    ("get_incident", {"incident_id": incident_a.id}),
                    ("list_incidents", {}),
                    ("create_incident", {"title": "nope"}),
                    ("get_incident_history", {"incident_id": incident_a.id}),
                ):
                    result = await session.call_tool(name, arguments)
                    assert result.is_error is True, name
                    text = _text(result)
                    assert (
                        "tenant context required" in text
                        or "authentication required" in text
                    ), name
                    assert "tenant-a-only incident" not in text, name

    _run(main)


# T15
def test_t15_stdio_diagnostics_remain_available(tmp_path: Path) -> None:
    async def main():
        deps = create_dependencies(db_path=str(tmp_path / "app.sqlite"))
        server = create_server(deps)
        async with InMemoryTransport(server) as streams:
            read, write = streams
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool("analyze_logs", {"log_text": "ERROR boom"})
                assert result.is_error is False
                assert result.structured_content["tool_name"] == "log_analyzer"

    _run(main)


# T16
def test_t16_knowledge_base_search_fails_closed_with_viewer_token(tmp_path: Path) -> None:
    token = _token(_claims(tenant=TENANT_A))

    async def main():
        async with _app(tmp_path) as (app, _service, _a, _b):
            async with _mcp_session(app, token) as session:
                result = await session.call_tool(
                    "search_knowledge_base", {"query": "database pool", "top_k": 3}
                )
                assert result.is_error is True
                assert "knowledge base search unavailable" in _text(result)
                assert result.structured_content is None

    _run(main)


# T17
def test_t17_authenticated_diagnostics_operate_on_supplied_data(tmp_path: Path) -> None:
    token = _token(_claims(tenant=TENANT_A))

    async def main():
        async with _app(tmp_path) as (app, _service, _a, _b):
            async with _mcp_session(app, token) as session:
                result = await session.call_tool(
                    "analyze_logs", {"log_text": "ERROR payment failed\nINFO ok"}
                )
                assert result.is_error is False
                payload = result.model_dump_json()
                assert "tenant-a-only incident" not in payload
                assert TENANT_A not in payload
                assert TENANT_B not in payload

    _run(main)


# T18
def test_t18_failures_do_not_disclose_sensitive_material(tmp_path: Path) -> None:
    token = _token(_claims(tenant=TENANT_A, roles=["viewer"]))
    token_b = _token(_claims(tenant=TENANT_B, subject="user-b"))

    async def main():
        async with _app(tmp_path) as (app, _service, incident_a, _b):
            async with _mcp_session(app, token) as session:
                denied = await session.call_tool("create_incident", {"title": "x"})
                body = denied.model_dump_json()
                for material in (
                    token,
                    TENANT_B,
                    "sqlite",
                    "opspilot_app",
                    "Traceback",
                    "SELECT",
                    "/app/",
                ):
                    assert material not in body, material

            async with _mcp_session(app, token_b) as session:
                foreign = await session.call_tool(
                    "get_incident", {"incident_id": incident_a.id}
                )
                body = foreign.model_dump_json()
                for material in (token_b, TENANT_A, incident_a.id, "SELECT", "sqlite"):
                    assert material not in body, material

    _run(main)


# T19
def test_t19_logs_never_contain_tokens_or_authorization_headers(
    tmp_path: Path, caplog
) -> None:
    token = _token(_claims(tenant=TENANT_A))
    bad = token[:-4] + "AAAA"

    async def main():
        async with _app(tmp_path) as (app, _service, _a, _b):
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), base_url=BASE_URL
            ) as client:
                await _initialize_request(client, bad)
            async with _mcp_session(app, token) as session:
                await session.call_tool("list_incidents", {})

    caplog.set_level(logging.DEBUG)
    _run(main)
    logs = "\n".join(record.getMessage() for record in caplog.records)
    assert token not in logs
    assert bad not in logs
    assert "Authorization" not in logs


# T20
@pytest.mark.parametrize(
    "config, settings, expected",
    [
        (
            _config(transport="stdio"),
            _settings(),
            "StreamableHTTP app requires the streamable-http transport",
        ),
        (
            _config(),
            AuthSettings(auth_mode="production", host="127.0.0.1"),
            "OPSPILOT_AUTH_ISSUER",
        ),
        (
            _config(resource_server_url=None),
            _settings(),
            "OPSPILOT_MCP_RESOURCE_SERVER_URL",
        ),
        (
            _config(resource_server_url="http://mcp.example.com/mcp"),
            _settings(),
            "https outside loopback",
        ),
        (
            _config(host="0.0.0.0"),
            _settings(),
            "wildcard bind",
        ),
        (
            _config(host="mcp.example.com"),
            _settings(),
            "loopback or private interface",
        ),
    ],
)
def test_t20_settings_fail_closed(config, settings, expected) -> None:
    if config.transport == "stdio":
        server = create_server(
            create_dependencies(db_path=":memory:"), transport_config=config
        )
        with pytest.raises(RuntimeError) as excinfo:
            create_streamable_http_app(server, config)
        assert expected in str(excinfo.value)
        return

    with pytest.raises(RuntimeError) as excinfo:
        create_server(
            create_dependencies(
                db_path=":memory:", transport_mode=config.transport
            ),
            transport_config=config,
            auth_settings=settings,
        )
    assert expected in str(excinfo.value)


def test_t20b_identity_adapter_rejects_unverified_token_objects() -> None:
    forged = AccessToken(
        token="forged",
        client_id="forged",
        scopes=[],
        subject="forged",
        claims={"iss": ISSUER},
    )
    from mcp.server.auth.middleware import auth_context

    reset = auth_context.auth_context_var.set(
        auth_context.AuthenticatedUser(forged)  # type: ignore[attr-defined]
    )
    try:
        with pytest.raises(MCPToolError) as excinfo:
            get_mcp_auth_context()
        assert AUTHENTICATION_REQUIRED in str(excinfo.value)
    finally:
        auth_context.auth_context_var.reset(reset)


def test_t20c_adapter_uses_canonical_verifier_and_tenant_session_identity() -> None:
    settings = _settings()
    adapter = JWTTokenVerifierAdapter(_verifier(settings), resource_server_url=RESOURCE_URL)
    record = _run(
        adapter.verify_token(_token(_claims(tenant=TENANT_A, subject="shared-subject")))
    )
    assert record is not None
    assert record.client_id == f"{TENANT_A}:shared-subject"
    assert record.subject == "shared-subject"
    principal = Principal(subject="shared-subject", roles=["viewer"], tenant_id=TENANT_A)
    assert principal.tenant_id == TENANT_A
    assert _run(adapter.verify_token(_token(_claims(tenant=TENANT_A), secret="wrong"))) is None
