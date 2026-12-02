"""Phase 26.3.1b: tenant propagation for all six tenant-owned child writes.

Every database is a temporary, explicitly migrated file from the
``migrated_app_db`` fixture. No application or production database is touched,
and no tenant is ever inferred from a payload, parent row or global default.
"""

from __future__ import annotations

import inspect
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import anyio
import pytest
from conftest import TEST_TENANT_ID, TEST_TENANT_SUBJECT
from fastapi.testclient import TestClient
from mcp.client._memory import InMemoryTransport
from mcp.client.session import ClientSession

from backend.app.auth.models import TenantContext
from backend.app.incidents.database import ApplicationDatabase
from backend.app.incidents.exceptions import (
    ApprovalNotFoundError,
    DatabaseWriteError,
    DuplicateRecordError,
    ImmutableFieldError,
    IncidentNotFoundError,
    InvalidInputError,
    InvestigationNotFoundError,
    MissingTenantContextError,
    TenantBoundaryError,
    UnknownTenantError,
)
from backend.app.incidents.persistence import translate_integrity_error
from backend.app.incidents.repository import IncidentRepository
from backend.app.incidents.service import IncidentService
from backend.app.main import create_app
from backend.app.mcp_server import create_dependencies, create_server
from backend.app.orchestration.schemas import InvestigationStartRequest
from backend.app.orchestration.service import InvestigationOrchestrationService

OTHER_TENANT_ID = "test-tenant-02"


def _context(tenant_id: str = TEST_TENANT_ID) -> TenantContext:
    return TenantContext(tenant_id=tenant_id, actor_subject=TEST_TENANT_SUBJECT)


def _add_tenant(path: Path, tenant_id: str = OTHER_TENANT_ID) -> None:
    connection = sqlite3.connect(str(path))
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(
            "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
            (tenant_id, "active", datetime.now(timezone.utc).isoformat()),
        )
        connection.commit()
    finally:
        connection.close()


def _connect(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(str(path))
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def _counts(path: Path) -> dict[str, int]:
    tables = (
        "tickets",
        "investigations",
        "evidence",
        "approvals",
        "resolutions",
        "incident_events",
    )
    connection = _connect(path)
    try:
        return {
            table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in tables
        }
    finally:
        connection.close()


def _child_tenants(path: Path, table: str) -> list[str]:
    connection = _connect(path)
    try:
        return [
            row["tenant_id"]
            for row in connection.execute(f"SELECT tenant_id FROM {table}").fetchall()
        ]
    finally:
        connection.close()


def _service(path: Path) -> IncidentService:
    return IncidentService(db_path=path)


def _incident(service: IncidentService, tenant: TenantContext) -> object:
    return service.create_incident(title="checkout latency", tenant=tenant)


def _investigation(
    service: IncidentService, incident: object, tenant: TenantContext
) -> object:
    return service.create_investigation(incident_id=incident.id, tenant=tenant)


# ---------------------------------------------------------------------------
# T1 - every child create persists the verified tenant
# ---------------------------------------------------------------------------


def test_ticket_create_persists_verified_tenant(
    migrated_app_db: Path, tenant_context: TenantContext
) -> None:
    service = _service(migrated_app_db)
    incident = _incident(service, tenant_context)

    ticket = service.create_ticket(
        incident_id=incident.id, title="triage", tenant=tenant_context
    )

    assert ticket.tenant_id == TEST_TENANT_ID
    assert "tenant_id" not in ticket.model_dump()
    assert _child_tenants(migrated_app_db, "tickets") == [TEST_TENANT_ID]


def test_investigation_create_persists_verified_tenant(
    migrated_app_db: Path, tenant_context: TenantContext
) -> None:
    service = _service(migrated_app_db)
    incident = _incident(service, tenant_context)

    investigation = _investigation(service, incident, tenant_context)

    assert investigation.tenant_id == TEST_TENANT_ID
    assert "tenant_id" not in investigation.model_dump()
    assert _child_tenants(migrated_app_db, "investigations") == [TEST_TENANT_ID]


def test_evidence_create_persists_verified_tenant(
    migrated_app_db: Path, tenant_context: TenantContext
) -> None:
    service = _service(migrated_app_db)
    incident = _incident(service, tenant_context)
    investigation = _investigation(service, incident, tenant_context)

    evidence = service.store_evidence(
        investigation.id,
        "log",
        source="app.log",
        content={"pattern": "boom"},
        tenant=tenant_context,
    )

    assert _child_tenants(migrated_app_db, "evidence") == [TEST_TENANT_ID]


def test_approval_create_persists_verified_tenant(
    migrated_app_db: Path, tenant_context: TenantContext
) -> None:
    service = _service(migrated_app_db)
    incident = _incident(service, tenant_context)

    approval = service.create_approval(incident_id=incident.id, tenant=tenant_context)

    assert approval.tenant_id == TEST_TENANT_ID
    assert approval.status == "pending"
    assert _child_tenants(migrated_app_db, "approvals") == [TEST_TENANT_ID]


def test_resolution_create_persists_verified_tenant(
    migrated_app_db: Path, tenant_context: TenantContext
) -> None:
    service = _service(migrated_app_db)
    incident = _incident(service, tenant_context)

    resolution = service.record_resolution(
        incident_id=incident.id,
        resolution_summary="restarted the pool",
        tenant=tenant_context,
    )

    assert resolution.tenant_id == TEST_TENANT_ID
    assert resolution.resolution_status == "recorded"
    assert _child_tenants(migrated_app_db, "resolutions") == [TEST_TENANT_ID]


def test_incident_event_create_persists_verified_tenant(
    migrated_app_db: Path, tenant_context: TenantContext
) -> None:
    service = _service(migrated_app_db)
    incident = _incident(service, tenant_context)

    event = service.record_incident_event(
        incident.id, "note_added", actor="operator", tenant=tenant_context
    )

    assert event.tenant_id == TEST_TENANT_ID
    assert _child_tenants(migrated_app_db, "incident_events") == [TEST_TENANT_ID]


# ---------------------------------------------------------------------------
# T2 - the repository contract is mandatory and keyword-only
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "method",
    [
        "create_ticket",
        "create_investigation",
        "create_evidence",
        "create_approval",
        "create_resolution",
        "create_incident_event",
    ],
)
def test_repository_creates_require_keyword_only_tenant_id(
    migrated_app_db: Path, method: str
) -> None:
    repository = IncidentRepository(ApplicationDatabase(migrated_app_db))
    parameter = inspect.signature(getattr(repository, method)).parameters["tenant_id"]

    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is inspect.Parameter.empty


def test_repository_child_create_rejects_missing_tenant(
    migrated_app_db: Path, tenant_context: TenantContext
) -> None:
    service = _service(migrated_app_db)
    incident = _incident(service, tenant_context)
    repository = service.repository

    with pytest.raises(TypeError):
        repository.create_ticket(  # type: ignore[call-arg]
            {"incident_id": incident.id, "title": "x", "priority": "medium"}
        )
    assert _counts(migrated_app_db)["tickets"] == 0


# ---------------------------------------------------------------------------
# T3 - missing tenant fails before SQL for every child write
# ---------------------------------------------------------------------------


def test_service_child_writes_require_tenant_context(
    migrated_app_db: Path, tenant_context: TenantContext
) -> None:
    service = _service(migrated_app_db)
    incident = _incident(service, tenant_context)
    investigation = _investigation(service, incident, tenant_context)
    before = _counts(migrated_app_db)

    with pytest.raises(MissingTenantContextError):
        service.create_ticket(
            {"incident_id": incident.id, "title": "x"}, tenant=None
        )
    with pytest.raises(MissingTenantContextError):
        service.create_investigation({"incident_id": incident.id}, tenant=None)
    with pytest.raises(MissingTenantContextError):
        service.store_evidence(investigation.id, "log", tenant=None)
    with pytest.raises(MissingTenantContextError):
        service.create_approval({"incident_id": incident.id}, tenant=None)
    with pytest.raises(MissingTenantContextError):
        service.record_resolution(
            {"incident_id": incident.id, "resolution_summary": "fixed"}, tenant=None
        )
    with pytest.raises(MissingTenantContextError):
        service.record_incident_event(incident.id, "note_added", tenant=None)

    assert _counts(migrated_app_db) == before


def test_service_has_no_ambient_tenant_state(
    migrated_app_db: Path, tenant_context: TenantContext
) -> None:
    service = _service(migrated_app_db)
    incident = _incident(service, tenant_context)

    assert not hasattr(service, "tenant_id")
    assert not hasattr(service, "tenant")

    # A client-supplied tenant in the payload is dropped; the verified context
    # still owns the row and the payload cannot override it.
    ticket = service.create_ticket(
        {"incident_id": incident.id, "title": "x", "tenant_id": OTHER_TENANT_ID},
        tenant=tenant_context,
    )
    assert ticket.tenant_id == TEST_TENANT_ID
    assert _child_tenants(migrated_app_db, "tickets") == [TEST_TENANT_ID]


# ---------------------------------------------------------------------------
# T4 - a foreign-tenant parent is indistinguishable from a missing parent
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "method",
    [
        "create_ticket",
        "create_investigation",
        "create_approval",
        "record_resolution",
        "record_incident_event",
    ],
)
def test_foreign_tenant_incident_is_not_found(
    migrated_app_db: Path, tenant_context: TenantContext, method: str
) -> None:
    _add_tenant(migrated_app_db)
    service = _service(migrated_app_db)
    incident = _incident(service, tenant_context)
    before = _counts(migrated_app_db)
    other = _context(OTHER_TENANT_ID)
    calls = {
        "create_ticket": lambda: service.create_ticket(
            {"incident_id": incident.id, "title": "x"}, tenant=other
        ),
        "create_investigation": lambda: service.create_investigation(
            {"incident_id": incident.id}, tenant=other
        ),
        "create_approval": lambda: service.create_approval(
            {"incident_id": incident.id}, tenant=other
        ),
        "record_resolution": lambda: service.record_resolution(
            {"incident_id": incident.id, "resolution_summary": "fixed"},
            tenant=other,
        ),
        "record_incident_event": lambda: service.record_incident_event(
            incident.id, "note_added", tenant=other
        ),
    }

    with pytest.raises(IncidentNotFoundError) as excinfo:
        calls[method]()

    assert str(excinfo.value) == f"incident not found: {incident.id}"
    assert _counts(migrated_app_db) == before


def test_foreign_tenant_investigation_evidence_is_not_found(
    migrated_app_db: Path, tenant_context: TenantContext
) -> None:
    _add_tenant(migrated_app_db)
    service = _service(migrated_app_db)
    incident = _incident(service, tenant_context)
    investigation = _investigation(service, incident, tenant_context)
    before = _counts(migrated_app_db)

    with pytest.raises(InvestigationNotFoundError):
        service.store_evidence(
            investigation.id, "log", tenant=_context(OTHER_TENANT_ID)
        )
    assert _counts(migrated_app_db) == before


def test_foreign_tenant_approval_decision_is_not_found(
    migrated_app_db: Path, tenant_context: TenantContext
) -> None:
    _add_tenant(migrated_app_db)
    service = _service(migrated_app_db)
    incident = _incident(service, tenant_context)
    approval = service.create_approval(incident_id=incident.id, tenant=tenant_context)

    with pytest.raises(ApprovalNotFoundError):
        service.record_approval(
            approval.id, "approved", tenant=_context(OTHER_TENANT_ID)
        )
    assert service.get_approval(approval.id, tenant=tenant_context).status == "pending"


# ---------------------------------------------------------------------------
# T5 - optional investigation must match tenant *and* incident
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("method", ["create_approval", "record_resolution"])
def test_investigation_from_another_incident_is_rejected(
    migrated_app_db: Path, tenant_context: TenantContext, method: str
) -> None:
    service = _service(migrated_app_db)
    incident = _incident(service, tenant_context)
    other_incident = service.create_incident(title="other", tenant=tenant_context)
    investigation = _investigation(service, other_incident, tenant_context)
    before = _counts(migrated_app_db)

    payload: dict[str, object] = {
        "incident_id": incident.id,
        "investigation_id": investigation.id,
    }
    if method == "record_resolution":
        payload["resolution_summary"] = "fixed"

    with pytest.raises(InvalidInputError):
        getattr(service, method)(payload, tenant=tenant_context)
    assert _counts(migrated_app_db) == before


@pytest.mark.parametrize("method", ["create_approval", "record_resolution"])
def test_foreign_tenant_investigation_is_not_found(
    migrated_app_db: Path, tenant_context: TenantContext, method: str
) -> None:
    _add_tenant(migrated_app_db)
    service = _service(migrated_app_db)
    incident = _incident(service, tenant_context)
    foreign_incident = _incident(service, _context(OTHER_TENANT_ID))
    foreign_investigation = _investigation(
        service, foreign_incident, _context(OTHER_TENANT_ID)
    )
    before = _counts(migrated_app_db)

    payload: dict[str, object] = {
        "incident_id": incident.id,
        "investigation_id": foreign_investigation.id,
    }
    if method == "record_resolution":
        payload["resolution_summary"] = "fixed"

    with pytest.raises(InvestigationNotFoundError):
        getattr(service, method)(payload, tenant=tenant_context)
    assert _counts(migrated_app_db) == before


# ---------------------------------------------------------------------------
# T6 - direct writes and updates cannot cross the tenant boundary
# ---------------------------------------------------------------------------


def test_repository_child_insert_with_foreign_tenant_is_a_boundary_error(
    migrated_app_db: Path, tenant_context: TenantContext
) -> None:
    _add_tenant(migrated_app_db)
    service = _service(migrated_app_db)
    incident = _incident(service, tenant_context)
    repository = service.repository

    with pytest.raises(TenantBoundaryError):
        repository.create_ticket(
            {"incident_id": incident.id, "title": "x", "priority": "medium"},
            tenant_id=OTHER_TENANT_ID,
        )
    assert _counts(migrated_app_db)["tickets"] == 0


def test_scoped_investigation_update_ignores_foreign_tenant(
    migrated_app_db: Path, tenant_context: TenantContext
) -> None:
    _add_tenant(migrated_app_db)
    service = _service(migrated_app_db)
    incident = _incident(service, tenant_context)
    investigation = _investigation(service, incident, tenant_context)
    repository = service.repository

    assert (
        repository.update_investigation(
            investigation.id, {"summary": "hijacked"}, tenant_id=OTHER_TENANT_ID
        )
        is None
    )
    assert service.get_investigation(investigation.id, tenant=tenant_context).summary is None

    with pytest.raises(InvestigationNotFoundError):
        service.update_investigation(
            investigation.id,
            {"summary": "also hijacked"},
            tenant=_context(OTHER_TENANT_ID),
        )
    assert service.get_investigation(investigation.id, tenant=tenant_context).summary is None


def test_scoped_incident_update_ignores_foreign_tenant(
    migrated_app_db: Path, tenant_context: TenantContext
) -> None:
    _add_tenant(migrated_app_db)
    service = _service(migrated_app_db)
    incident = _incident(service, tenant_context)

    assert (
        service.repository.update_incident(
            incident.id, {"title": "hijacked"}, tenant_id=OTHER_TENANT_ID
        )
        is None
    )
    assert (
        service.get_incident(incident.id, tenant=tenant_context).title
        == "checkout latency"
    )


# ---------------------------------------------------------------------------
# T7 - integrity errors map to the exact contract exception
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "message,expected",
    [
        ("conflict: primary key already exists", DuplicateRecordError),
        ("conflict: unique value already exists", DuplicateRecordError),
        ("unknown tenant", UnknownTenantError),
        ("tenant mismatch: tickets -> incidents", TenantBoundaryError),
        ("tenant mismatch: evidence -> investigations", TenantBoundaryError),
        ("tenant_id is required", DatabaseWriteError),
        ("tenant_id is immutable", ImmutableFieldError),
        ("incident_id is immutable", ImmutableFieldError),
        ("tenant identity is immutable", ImmutableFieldError),
        ("FOREIGN KEY constraint failed", DatabaseWriteError),
        ("CHECK constraint failed: status", DatabaseWriteError),
        ("some unexpected integrity failure", DatabaseWriteError),
    ],
)
def test_integrity_error_classification(
    message: str, expected: type[Exception]
) -> None:
    with pytest.raises(expected):
        translate_integrity_error(sqlite3.IntegrityError(message), "test")


def test_generic_foreign_key_is_not_reported_as_unknown_tenant() -> None:
    with pytest.raises(DatabaseWriteError) as excinfo:
        translate_integrity_error(
            sqlite3.IntegrityError("FOREIGN KEY constraint failed"), "test"
        )
    assert not isinstance(excinfo.value, UnknownTenantError)


# ---------------------------------------------------------------------------
# T8 - HTTP callers use require_tenant, never a payload value
# ---------------------------------------------------------------------------


def _dev_settings(**overrides: object):
    from backend.app.auth.config import AuthSettings

    values = {
        "auth_mode": "development",
        "dev_auth_enabled": True,
        "host": "127.0.0.1",
        "dev_tenant_id": TEST_TENANT_ID,
    }
    values.update(overrides)
    return AuthSettings(**values)


def _client(db_path: Path, **overrides: object) -> TestClient:
    app = create_app(
        db_path=str(db_path),
        checkpoint_db_path=str(db_path.parent / "checkpoints.sqlite"),
        auth_settings=_dev_settings(**overrides),
    )
    return TestClient(app)


def _seed_incident(path: Path, tenant_context: TenantContext) -> object:
    return _incident(_service(path), tenant_context)


def test_ticket_api_uses_verified_tenant(
    migrated_app_db: Path, tenant_context: TenantContext
) -> None:
    incident = _seed_incident(migrated_app_db, tenant_context)
    with _client(migrated_app_db) as client:
        response = client.post(
            f"/api/v1/incidents/{incident.id}/tickets",
            json={"title": "api ticket", "tenant_id": OTHER_TENANT_ID},
        )

    assert response.status_code == 422
    assert OTHER_TENANT_ID not in response.text
    assert _counts(migrated_app_db)["tickets"] == 0


def test_ticket_api_without_tenant_fails_closed(
    migrated_app_db: Path, tenant_context: TenantContext
) -> None:
    incident = _seed_incident(migrated_app_db, tenant_context)
    with _client(migrated_app_db, dev_tenant_id=None) as client:
        response = client.post(
            f"/api/v1/incidents/{incident.id}/tickets", json={"title": "no tenant"}
        )

    assert response.status_code == 403
    assert response.json()["error"]["message"] == "tenant context required"
    assert _counts(migrated_app_db)["tickets"] == 0


def test_ticket_api_persists_verified_tenant(
    migrated_app_db: Path, tenant_context: TenantContext
) -> None:
    incident = _seed_incident(migrated_app_db, tenant_context)
    with _client(migrated_app_db) as client:
        response = client.post(
            f"/api/v1/incidents/{incident.id}/tickets", json={"title": "api ticket"}
        )

    assert response.status_code == 201
    assert "tenant_id" not in response.json()
    assert _child_tenants(migrated_app_db, "tickets") == [TEST_TENANT_ID]


def test_investigation_start_api_without_tenant_fails_closed(
    migrated_app_db: Path, tenant_context: TenantContext
) -> None:
    incident = _seed_incident(migrated_app_db, tenant_context)
    with _client(migrated_app_db, dev_tenant_id=None) as client:
        response = client.post(
            f"/api/v1/incidents/{incident.id}/investigations", json={"question": "why?"}
        )

    assert response.status_code == 403
    assert _counts(migrated_app_db)["investigations"] == 0


# ---------------------------------------------------------------------------
# T9 - MCP child writes fail closed; reads still work
# ---------------------------------------------------------------------------


def test_mcp_create_ticket_fails_closed(
    migrated_app_db: Path, tenant_context: TenantContext
) -> None:
    service = _service(migrated_app_db)
    incident = _incident(service, tenant_context)

    async def main() -> None:
        deps = create_dependencies(
            db_path=str(migrated_app_db), incident_service=service
        )
        server = create_server(deps)
        with mock.patch.object(
            service,
            "create_ticket",
            side_effect=AssertionError("MCP must not write without a tenant"),
        ) as create:
            async with InMemoryTransport(server) as streams:
                read, write = streams
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    created = await session.call_tool(
                        "create_ticket",
                        {"incident_id": incident.id, "title": "mcp"},
                    )
                    assert created.is_error is True
                    rendered = " ".join(
                        getattr(part, "text", "") for part in created.content
                    )
                    assert "Traceback" not in rendered
                    assert "sqlite" not in rendered.lower()
                    assert TEST_TENANT_ID not in rendered
                    create.assert_not_called()

                    listed = await session.call_tool(
                        "list_incident_tickets", {"incident_id": incident.id}
                    )
                    # Phase 26.3.2 Stage 1: MCP reads fail closed without an
                    # authenticated tenant transport.
                    assert listed.is_error is True

    anyio.run(main)
    assert _counts(migrated_app_db)["tickets"] == 0


# ---------------------------------------------------------------------------
# T10 - orchestration keeps tenant authority through approval/resume
# ---------------------------------------------------------------------------


def test_orchestration_approval_cannot_switch_tenants(
    migrated_app_db: Path, tenant_context: TenantContext
) -> None:
    _add_tenant(migrated_app_db)
    service = _service(migrated_app_db)
    incident = _incident(service, tenant_context)
    investigation = service.create_investigation(
        incident_id=incident.id, status="running", tenant=tenant_context
    )
    service.update_investigation(
        investigation.id,
        {"workflow_status": "awaiting_approval"},
        tenant=tenant_context,
    )
    orchestration = InvestigationOrchestrationService(
        incident_service=service, in_memory=True
    )
    try:
        with pytest.raises(InvestigationNotFoundError):
            orchestration.approve_investigation(
                investigation.id, "approved", tenant=_context(OTHER_TENANT_ID)
            )
        assert service.get_investigation(investigation.id, tenant=tenant_context).workflow_status == (
            "awaiting_approval"
        )

        with pytest.raises(MissingTenantContextError):
            orchestration.approve_investigation(
                investigation.id, "approved", tenant=None
            )
        assert service.get_investigation(investigation.id, tenant=tenant_context).workflow_status == (
            "awaiting_approval"
        )
    finally:
        orchestration.close()


def test_orchestration_without_tenant_cannot_start_investigation(
    migrated_app_db: Path, tenant_context: TenantContext
) -> None:
    service = _service(migrated_app_db)
    incident = _incident(service, tenant_context)
    orchestration = InvestigationOrchestrationService(
        incident_service=service, in_memory=True
    )
    try:
        with pytest.raises(TypeError):
            orchestration.start_investigation(  # type: ignore[call-arg]
                incident.id, InvestigationStartRequest()
            )
        with pytest.raises(MissingTenantContextError):
            orchestration.start_investigation(
                incident.id, InvestigationStartRequest(), tenant=None
            )
    finally:
        orchestration.close()
    assert _counts(migrated_app_db)["investigations"] == 0
