from __future__ import annotations

from pathlib import Path

import pytest
from conftest import provision_tenant_database

from backend.app.auth.models import TenantContext
from backend.app.incidents import IncidentService
from backend.app.incidents.database import ApplicationDatabase
from backend.app.incidents.exceptions import (
    IncidentNotFoundError,
    InvalidInputError,
    InvalidStateTransitionError,
)


def make_service(tmp_path: Path) -> IncidentService:
    db = tmp_path / "app.sqlite"
    return IncidentService(db_path=db)


def make_tenant_service(tmp_path: Path) -> IncidentService:
    """A service over a migrated database with one explicitly seeded tenant."""
    return IncidentService(db_path=provision_tenant_database(tmp_path / "app.sqlite"))


def test_database_initializes(tmp_path: Path) -> None:
    db_path = tmp_path / "app.sqlite"
    db = ApplicationDatabase(db_path)
    db.initialize()
    assert db_path.exists()
    conn = db.connect()
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()}
    conn.close()
    assert "incidents" in tables
    assert "tickets" in tables


def test_foreign_keys_enforced(
    tmp_path: Path, tenant_context: TenantContext
) -> None:
    service = make_service(tmp_path)
    with pytest.raises(Exception):
        service.create_ticket(
            title="t", incident_id="missing", tenant=tenant_context
        )


def test_incident_create_and_get(
    tmp_path: Path, tenant_context: TenantContext
) -> None:
    service = make_tenant_service(tmp_path)
    incident = service.create_incident(
        title="boom", severity="high", tenant=tenant_context
    )
    assert incident.title == "boom"
    fetched = service.get_incident(incident.id, tenant=tenant_context)
    assert fetched.id == incident.id
    assert fetched.incident_number.startswith("INC-")


def test_unique_incident_numbers(tmp_path: Path, tenant_context: TenantContext) -> None:
    service = make_tenant_service(tmp_path)
    first = service.create_incident(title="a", tenant=tenant_context)
    second = service.create_incident(title="b", tenant=tenant_context)
    assert first.incident_number != second.incident_number


def test_invalid_severity(tmp_path: Path, tenant_context: TenantContext) -> None:
    service = make_tenant_service(tmp_path)
    with pytest.raises(InvalidInputError):
        service.create_incident(
            title="x", severity="bogus", tenant=tenant_context
        )


def test_list_filter_pagination(tmp_path: Path, tenant_context: TenantContext) -> None:
    service = make_tenant_service(tmp_path)
    for i in range(5):
        service.create_incident(
            title=f"i{i}",
            severity="high" if i % 2 else "low",
            tenant=tenant_context,
        )
    highs = service.list_incidents(severity="high", tenant=tenant_context)
    assert len(highs) == 2
    page = service.list_incidents(limit=2, offset=0, tenant=tenant_context)
    assert len(page) == 2


def test_status_transition_valid(tmp_path: Path, tenant_context: TenantContext) -> None:
    service = make_tenant_service(tmp_path)
    incident = service.create_incident(title="x", tenant=tenant_context)
    updated = service.transition_incident(
        incident.id, "investigating", tenant=tenant_context
    )
    assert updated.status == "investigating"


def test_status_transition_invalid(tmp_path: Path, tenant_context: TenantContext) -> None:
    service = make_tenant_service(tmp_path)
    incident = service.create_incident(title="x", tenant=tenant_context)
    with pytest.raises(InvalidStateTransitionError):
        service.transition_incident(
            incident.id, "resolved", tenant=tenant_context
        )


def test_resolve_and_reopen(tmp_path: Path, tenant_context: TenantContext) -> None:
    service = make_tenant_service(tmp_path)
    incident = service.create_incident(title="x", tenant=tenant_context)
    service.transition_incident(
        incident.id, "investigating", tenant=tenant_context
    )
    resolution = service.resolve_incident(
        incident.id, "fixed", tenant=tenant_context, resolved_by="alice"
    )
    assert resolution.resolution_summary == "fixed"
    fetched = service.get_incident(incident.id, tenant=tenant_context)
    assert fetched.status == "resolved"
    reopened = service.reopen_incident(incident.id, tenant=tenant_context)
    assert reopened.status == "reopened"
    assert service.list_resolutions(incident.id, tenant=tenant_context)


def test_reopen_preserves_resolutions(
    tmp_path: Path, tenant_context: TenantContext
) -> None:
    service = make_tenant_service(tmp_path)
    incident = service.create_incident(title="x", tenant=tenant_context)
    service.transition_incident(
        incident.id, "investigating", tenant=tenant_context
    )
    service.resolve_incident(incident.id, "first fix", tenant=tenant_context)
    service.reopen_incident(incident.id, tenant=tenant_context)
    assert len(service.list_resolutions(incident.id, tenant=tenant_context)) == 1


def test_ticket_lifecycle(tmp_path: Path, tenant_context: TenantContext) -> None:
    service = make_tenant_service(tmp_path)
    incident = service.create_incident(title="x", tenant=tenant_context)
    ticket = service.create_ticket(
        incident_id=incident.id, title="ticket", priority="high", tenant=tenant_context
    )
    assert ticket.incident_id == incident.id
    updated = service.update_ticket(
        ticket.id, status="in_progress", tenant=tenant_context
    )
    assert updated.status == "in_progress"
    closed = service.close_ticket(ticket.id, tenant=tenant_context)
    assert closed.status == "closed"


def test_ticket_invalid_incident(tmp_path: Path, tenant_context: TenantContext) -> None:
    service = make_tenant_service(tmp_path)
    with pytest.raises(IncidentNotFoundError):
        service.create_ticket(incident_id="nope", title="t", tenant=tenant_context)


def test_multiple_investigations(tmp_path: Path, tenant_context: TenantContext) -> None:
    service = make_tenant_service(tmp_path)
    incident = service.create_incident(title="x", tenant=tenant_context)
    first = service.create_investigation(incident_id=incident.id, tenant=tenant_context)
    second = service.create_investigation(incident_id=incident.id, tenant=tenant_context)
    assert first.id != second.id
    assert len(service.list_investigations(incident.id, tenant=tenant_context)) == 2


def test_persist_report(tmp_path: Path, tenant_context: TenantContext) -> None:
    service = make_tenant_service(tmp_path)
    incident = service.create_incident(title="x", tenant=tenant_context)
    investigation = service.create_investigation(incident_id=incident.id, tenant=tenant_context)
    report = {"summary": "done", "root_cause_hypotheses": [{"title": "db"}]}
    updated = service.persist_investigation_report(
        investigation.id, report, tenant=tenant_context
    )
    assert updated.status == "completed"
    fetched = service.get_investigation(investigation.id, tenant=tenant_context)
    assert fetched.report["summary"] == "done"
    assert fetched.suspected_root_cause == "db"


def test_store_and_get_evidence(
    tmp_path: Path, tenant_context: TenantContext
) -> None:
    service = make_tenant_service(tmp_path)
    incident = service.create_incident(title="x", tenant=tenant_context)
    investigation = service.create_investigation(incident_id=incident.id, tenant=tenant_context)
    ev = service.store_evidence(
        investigation.id, "log", source="logs", content={"pattern": "boom"}, tenant=tenant_context
    )
    assert ev.evidence_type == "log"
    items = service.list_evidence(investigation.id, tenant=tenant_context)
    assert len(items) == 1
    assert items[0].content["pattern"] == "boom"


def test_approval_flow(tmp_path: Path, tenant_context: TenantContext) -> None:
    service = make_tenant_service(tmp_path)
    incident = service.create_incident(title="x", tenant=tenant_context)
    investigation = service.create_investigation(incident_id=incident.id, tenant=tenant_context)
    approval = service.create_approval(
        incident_id=incident.id, investigation_id=investigation.id, tenant=tenant_context
    )
    assert approval.status == "pending"
    approved = service.record_approval(
        approval.id, "approved", tenant=tenant_context, decided_by="alice", reason="ok"
    )
    assert approved.status == "approved"
    assert approved.decided_by == "alice"
    with pytest.raises(InvalidStateTransitionError):
        service.record_approval(approval.id, "rejected", tenant=tenant_context)


def test_resolution_history(tmp_path: Path, tenant_context: TenantContext) -> None:
    service = make_tenant_service(tmp_path)
    incident = service.create_incident(title="x", tenant=tenant_context)
    service.transition_incident(
        incident.id, "investigating", tenant=tenant_context
    )
    service.record_resolution(incident_id=incident.id, resolution_summary="r1", tenant=tenant_context)
    service.record_resolution(incident_id=incident.id, resolution_summary="r2", tenant=tenant_context)
    items = service.list_resolutions(incident.id, tenant=tenant_context)
    assert len(items) == 2


def test_incident_history(tmp_path: Path, tenant_context: TenantContext) -> None:
    service = make_tenant_service(tmp_path)
    incident = service.create_incident(title="x", tenant=tenant_context)
    history = service.get_incident_history(incident.id, tenant=tenant_context)
    assert history["incident"].id == incident.id
    assert isinstance(history["tickets"], list)


def test_reinitialization_preserves_records(
    tmp_path: Path, tenant_context: TenantContext
) -> None:
    db_path = provision_tenant_database(tmp_path / "app.sqlite")
    service = IncidentService(db_path=db_path)
    incident = service.create_incident(title="x", tenant=tenant_context)
    service2 = IncidentService(db_path=db_path)
    assert service2.get_incident(incident.id, tenant=tenant_context).title == "x"


def test_database_separate_from_checkpoint(
    tmp_path: Path, tenant_context: TenantContext
) -> None:
    app_db = provision_tenant_database(tmp_path / "app.sqlite")
    checkpoint_db = tmp_path / "checkpoint.sqlite"
    assert app_db != checkpoint_db
    service = IncidentService(db_path=app_db)
    service.create_incident(title="x", tenant=tenant_context)
    assert checkpoint_db.exists() is False


def test_invalid_transition_ticket(
    tmp_path: Path, tenant_context: TenantContext
) -> None:
    service = make_tenant_service(tmp_path)
    incident = service.create_incident(title="x", tenant=tenant_context)
    ticket = service.create_ticket(incident_id=incident.id, title="t", tenant=tenant_context)
    service.close_ticket(ticket.id, tenant=tenant_context)
    with pytest.raises(InvalidStateTransitionError):
        service.update_ticket(
            ticket.id, status="in_progress", tenant=tenant_context
        )


def test_update_incident_fields(
    tmp_path: Path, tenant_context: TenantContext
) -> None:
    service = make_tenant_service(tmp_path)
    incident = service.create_incident(title="x", tenant=tenant_context)
    updated = service.update_incident(
        incident.id, title="y", severity="low", tenant=tenant_context
    )
    assert updated.title == "y"
    assert updated.severity == "low"


def test_get_missing_incident(
    tmp_path: Path, tenant_context: TenantContext
) -> None:
    service = make_tenant_service(tmp_path)
    with pytest.raises(IncidentNotFoundError):
        service.get_incident("missing", tenant=tenant_context)
