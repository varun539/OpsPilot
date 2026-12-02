"""Phase 26.3.1a: authenticated, tenant-aware incident creation.

Every database is a temporary file created by the ``migrated_app_db`` fixture
(v0 baseline initializer + explicit v1 migration + explicitly seeded synthetic
tenant). No application database, network service or LLM provider is used.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest import mock

import anyio
import pytest
from conftest import TEST_TENANT_ID, TEST_TENANT_SUBJECT
from fastapi.testclient import TestClient
from mcp.client._memory import InMemoryTransport
from mcp.client.session import ClientSession

from backend.app.auth.config import AuthSettings
from backend.app.auth.dependencies import get_current_principal
from backend.app.auth.models import Principal, TenantContext
from backend.app.incidents.database import ApplicationDatabase
from backend.app.incidents.exceptions import (
    DuplicateRecordError,
    MissingTenantContextError,
    TenantSchemaNotReadyError,
    UnknownTenantError,
)
from backend.app.incidents.persistence import (
    ensure_tenant_schema_ready,
    require_tenant_id,
)
from backend.app.incidents.repository import IncidentRepository
from backend.app.incidents.service import IncidentService
from backend.app.main import create_app
from backend.app.mcp_server import create_dependencies, create_server


def _connect(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(str(path))
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def _incident_rows(path: Path) -> list[sqlite3.Row]:
    connection = _connect(path)
    try:
        return connection.execute(
            "SELECT id, incident_number, tenant_id FROM incidents ORDER BY created_at"
        ).fetchall()
    finally:
        connection.close()


def _dev_settings(**overrides) -> AuthSettings:
    values = {
        "auth_mode": "development",
        "dev_auth_enabled": True,
        "host": "127.0.0.1",
        "dev_tenant_id": TEST_TENANT_ID,
    }
    values.update(overrides)
    return AuthSettings(**values)


def _client(db_path: Path, settings: AuthSettings | None = None) -> TestClient:
    app = create_app(
        db_path=str(db_path),
        checkpoint_db_path=str(db_path.parent / "checkpoints.sqlite"),
        auth_settings=settings or _dev_settings(),
    )
    return TestClient(app)


# ---------------------------------------------------------------------------
# T1 - valid tenant
# ---------------------------------------------------------------------------


def test_valid_tenant_creates_incident_with_authenticated_owner(
    migrated_app_db: Path, tenant_context: TenantContext
) -> None:
    service = IncidentService(db_path=migrated_app_db)

    incident = service.create_incident(title="checkout latency", tenant=tenant_context)

    assert incident.tenant_id == TEST_TENANT_ID
    assert "tenant_id" not in incident.model_dump()
    rows = _incident_rows(migrated_app_db)
    assert len(rows) == 1
    assert rows[0]["id"] == incident.id
    assert rows[0]["tenant_id"] == TEST_TENANT_ID


def test_incident_numbers_stay_globally_unique(
    migrated_app_db: Path, tenant_context: TenantContext
) -> None:
    service = IncidentService(db_path=migrated_app_db)

    first = service.create_incident(title="a", tenant=tenant_context)
    second = service.create_incident(title="b", tenant=tenant_context)

    assert first.incident_number != second.incident_number
    rows = _incident_rows(migrated_app_db)
    assert len({row["incident_number"] for row in rows}) == len(rows)


# ---------------------------------------------------------------------------
# T2 - missing tenant context fails closed before any write
# ---------------------------------------------------------------------------


def test_repository_requires_keyword_only_tenant_id(migrated_app_db: Path) -> None:
    repository = IncidentRepository(ApplicationDatabase(migrated_app_db))

    with pytest.raises(TypeError):
        repository.create_incident(  # type: ignore[call-arg]
            {"title": "x", "severity": "low", "priority": "low"}
        )
    assert _incident_rows(migrated_app_db) == []


@pytest.mark.parametrize("tenant_id", [None, "", "   ", "has space", "../escape", 123])
def test_require_tenant_id_rejects_missing_or_invalid(
    tenant_id: object, migrated_app_db: Path
) -> None:
    repository = IncidentRepository(ApplicationDatabase(migrated_app_db))

    with pytest.raises(MissingTenantContextError):
        repository.create_incident(
            {"title": "x", "severity": "low", "priority": "low"},
            tenant_id=tenant_id,  # type: ignore[arg-type]
        )
    assert _incident_rows(migrated_app_db) == []


@pytest.mark.parametrize(
    "tenant",
    [
        None,
        TenantContext(tenant_id="", actor_subject=TEST_TENANT_SUBJECT),
        TenantContext(tenant_id="bad id", actor_subject=TEST_TENANT_SUBJECT),
        "test-tenant-01",
    ],
)
def test_service_rejects_missing_or_malformed_tenant(
    tenant: object, migrated_app_db: Path
) -> None:
    service = IncidentService(db_path=migrated_app_db)

    with pytest.raises(MissingTenantContextError):
        service.create_incident(title="x", tenant=tenant)  # type: ignore[arg-type]
    assert _incident_rows(migrated_app_db) == []


# ---------------------------------------------------------------------------
# T3 - unknown tenant
# ---------------------------------------------------------------------------


def test_unknown_tenant_is_rejected_and_writes_nothing(migrated_app_db: Path) -> None:
    service = IncidentService(db_path=migrated_app_db)
    unprovisioned = TenantContext(
        tenant_id="tenant-without-row", actor_subject=TEST_TENANT_SUBJECT
    )

    with pytest.raises(UnknownTenantError):
        service.create_incident(title="x", tenant=unprovisioned)
    assert _incident_rows(migrated_app_db) == []


# ---------------------------------------------------------------------------
# T4 - duplicate identifiers
# ---------------------------------------------------------------------------


def test_duplicate_incident_is_translated_and_sanitized(
    migrated_app_db: Path, tenant_context: TenantContext
) -> None:
    service = IncidentService(db_path=migrated_app_db)
    with mock.patch("backend.app.incidents.repository._new_id", return_value="fixed-id"):
        service.create_incident(title="first", tenant=tenant_context)
        with pytest.raises(DuplicateRecordError) as excinfo:
            service.create_incident(title="second", tenant=tenant_context)

    message = str(excinfo.value)
    assert message == "duplicate record"
    assert "conflict:" not in message
    assert len(_incident_rows(migrated_app_db)) == 1


def test_duplicate_http_response_is_sanitized(
    migrated_app_db: Path, tenant_context: TenantContext
) -> None:
    with mock.patch("backend.app.incidents.repository._new_id", return_value="fixed-id"):
        with _client(migrated_app_db) as client:
            assert (
                client.post("/api/v1/incidents", json={"title": "first"}).status_code == 201
            )
            response = client.post("/api/v1/incidents", json={"title": "second"})

    assert response.status_code == 409
    body = response.text
    assert response.json()["error"]["message"] == "duplicate record"
    assert "sqlite" not in body.lower()
    assert "conflict:" not in body
    assert TEST_TENANT_ID not in body


# ---------------------------------------------------------------------------
# T5 - v0 database
# ---------------------------------------------------------------------------


def test_v0_database_is_not_ready_and_stays_v0(tmp_path: Path) -> None:
    db_path = tmp_path / "v0.sqlite"
    database = ApplicationDatabase(db_path)
    database.initialize()

    with pytest.raises(TenantSchemaNotReadyError):
        ensure_tenant_schema_ready(database)
    with pytest.raises(TenantSchemaNotReadyError):
        IncidentService(db_path=db_path).create_incident(
            title="x",
            tenant=TenantContext(tenant_id=TEST_TENANT_ID, actor_subject="t"),
        )

    connection = _connect(db_path)
    try:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(incidents)").fetchall()
        }
    finally:
        connection.close()
    assert "schema_migrations" not in tables
    assert "tenants" not in tables
    assert "tenant_id" not in columns
    connection = _connect(db_path)
    try:
        count = connection.execute("SELECT COUNT(*) FROM incidents").fetchone()[0]
    finally:
        connection.close()
    assert count == 0


# ---------------------------------------------------------------------------
# T6 - API authentication and authorization
# ---------------------------------------------------------------------------


def test_api_uses_verified_tenant_identity(migrated_app_db: Path) -> None:
    with _client(migrated_app_db) as client:
        response = client.post(
            "/api/v1/incidents", json={"title": "api incident", "severity": "high"}
        )

    assert response.status_code == 201
    assert "tenant_id" not in response.json()
    rows = _incident_rows(migrated_app_db)
    assert len(rows) == 1
    assert rows[0]["tenant_id"] == TEST_TENANT_ID


def test_client_supplied_tenant_cannot_override_verified_tenant(
    migrated_app_db: Path,
) -> None:
    with _client(migrated_app_db) as client:
        response = client.post(
            "/api/v1/incidents",
            json={"title": "spoofed", "tenant_id": "other-tenant"},
        )

    assert response.status_code == 422
    assert _incident_rows(migrated_app_db) == []


def test_missing_authenticated_tenant_fails_closed(migrated_app_db: Path) -> None:
    with _client(migrated_app_db, settings=_dev_settings(dev_tenant_id=None)) as client:
        response = client.post("/api/v1/incidents", json={"title": "no tenant"})

    assert response.status_code == 403
    assert response.json()["error"]["message"] == "tenant context required"
    assert _incident_rows(migrated_app_db) == []


def test_existing_role_authorization_still_applies(migrated_app_db: Path) -> None:
    app = create_app(
        db_path=str(migrated_app_db),
        checkpoint_db_path=str(migrated_app_db.parent / "checkpoints.sqlite"),
        auth_settings=_dev_settings(),
    )
    app.dependency_overrides[get_current_principal] = lambda: Principal(
        subject="viewer", roles=["viewer"], tenant_id=TEST_TENANT_ID
    )

    with TestClient(app) as client:
        assert client.post("/api/v1/incidents", json={"title": "nope"}).status_code == 403
    assert _incident_rows(migrated_app_db) == []


# ---------------------------------------------------------------------------
# T7 - MCP fails closed without affecting reads
# ---------------------------------------------------------------------------


def test_mcp_create_incident_fails_closed(migrated_app_db: Path) -> None:
    service = IncidentService(db_path=migrated_app_db)

    async def main() -> None:
        deps = create_dependencies(db_path=str(migrated_app_db), incident_service=service)
        server = create_server(deps)
        with mock.patch.object(
            service,
            "create_incident",
            side_effect=AssertionError("MCP must not reach the service without a tenant"),
        ) as create:
            async with InMemoryTransport(server) as streams:
                read, write = streams
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    created = await session.call_tool("create_incident", {"title": "mcp"})
                    assert created.is_error is True
                    rendered = " ".join(
                        getattr(part, "text", "") for part in created.content
                    )
                    assert "Traceback" not in rendered
                    assert "sqlite" not in rendered.lower()
                    assert TEST_TENANT_ID not in rendered
                    create.assert_not_called()

                    # Phase 26.3.2 Stage 1: reads also fail closed until MCP
                    # carries an authenticated tenant identity.
                    listed = await session.call_tool("list_incidents", {"limit": 10})
                    assert listed.is_error is True

    anyio.run(main)
    assert _incident_rows(migrated_app_db) == []


# ---------------------------------------------------------------------------
# T8 - safe error responses
# ---------------------------------------------------------------------------


def test_unknown_tenant_api_error_is_sanitized(migrated_app_db: Path) -> None:
    settings = _dev_settings(dev_tenant_id="tenant-without-row")
    with _client(migrated_app_db, settings=settings) as client:
        response = client.post("/api/v1/incidents", json={"title": "x"})

    assert response.status_code == 403
    assert response.json()["error"]["message"] == "tenant not provisioned"
    body = response.text.lower()
    assert "tenant-without-row" not in body
    assert "sqlite" not in body
    assert "trigger" not in body
    assert _incident_rows(migrated_app_db) == []


def test_schema_not_ready_api_error_is_sanitized(tmp_path: Path) -> None:
    v0_path = tmp_path / "v0.sqlite"
    ApplicationDatabase(v0_path).initialize()
    # Keep the tenant registry structurally valid so application startup
    # succeeds, but leave the v1 migration unapplied so the request-time
    # readiness probe still reports the schema as not ready.
    connection = sqlite3.connect(str(v0_path))
    try:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS tenants (id TEXT PRIMARY KEY, status TEXT NOT NULL)"
        )
        connection.commit()
    finally:
        connection.close()

    with _client(v0_path) as client:
        response = client.post("/api/v1/incidents", json={"title": "x"})

    assert response.status_code == 503
    assert response.json()["error"]["message"] == "service temporarily unavailable"
    body = response.text.lower()
    assert "sqlite" not in body
    assert "schema_migrations" not in body
    assert "migration" not in body
