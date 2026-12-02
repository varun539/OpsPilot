"""Phase 26.3.2 Stage 0/1: two-tenant incident and ticket read isolation.

Every test uses an explicit, temporary, file-backed, migrated SQLite database
seeded with two real tenants. Nothing here is autouse and no application or
production database is touched.
"""

from __future__ import annotations

import inspect
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import TEST_TENANT_SUBJECT, provision_tenant_database
from fastapi.testclient import TestClient

from backend.app.auth.config import AuthSettings
from backend.app.auth.dependencies import get_current_principal
from backend.app.auth.models import Principal, TenantContext
from backend.app.incidents.database import ApplicationDatabase
from backend.app.incidents.exceptions import (
    ApprovalNotFoundError,
    IncidentNotFoundError,
    InvestigationNotFoundError,
    MissingTenantContextError,
    TicketNotFoundError,
)
from backend.app.incidents.repository import IncidentRepository
from backend.app.incidents.service import IncidentService
from backend.app.main import create_app

TENANT_A = "tenant-a-01"
TENANT_B = "tenant-b-02"


def _context(tenant_id: str) -> TenantContext:
    return TenantContext(tenant_id=tenant_id, actor_subject=TEST_TENANT_SUBJECT)


def _add_tenant(path: Path, tenant_id: str) -> None:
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


@pytest.fixture
def two_tenant_db(tmp_path: Path) -> Path:
    """A migrated database containing both tenant A and tenant B."""
    path = provision_tenant_database(tmp_path / "app.sqlite", tenant_id=TENANT_A)
    _add_tenant(path, TENANT_B)
    return path


@pytest.fixture
def seeded_records(two_tenant_db: Path) -> SimpleNamespace:
    """One incident and one ticket per tenant, created through the service."""
    service = IncidentService(db_path=two_tenant_db)
    tenant_a = _context(TENANT_A)
    tenant_b = _context(TENANT_B)
    incident_a = service.create_incident(
        title="tenant a outage", severity="high", tenant=tenant_a
    )
    ticket_a = service.create_ticket(
        incident_id=incident_a.id, title="a ticket", priority="high", tenant=tenant_a
    )
    incident_b = service.create_incident(
        title="tenant b outage", severity="low", tenant=tenant_b
    )
    ticket_b = service.create_ticket(
        incident_id=incident_b.id, title="b ticket", priority="low", tenant=tenant_b
    )
    return SimpleNamespace(
        path=two_tenant_db,
        service=service,
        tenant_a=tenant_a,
        tenant_b=tenant_b,
        incident_a=incident_a,
        ticket_a=ticket_a,
        incident_b=incident_b,
        ticket_b=ticket_b,
    )


def _client(db_path: Path, *, tenant_id: str | None) -> TestClient:
    settings = AuthSettings(
        auth_mode="development",
        dev_auth_enabled=True,
        host="127.0.0.1",
        dev_tenant_id=tenant_id,
    )
    app = create_app(
        db_path=str(db_path),
        checkpoint_db_path=str(db_path.parent / "checkpoints.sqlite"),
        auth_settings=settings,
    )
    return TestClient(app)


def _body(response):
    body = response.json()
    body["error"].pop("request_id", None)
    return body


# ---------------------------------------------------------------------------
# Incident reads
# ---------------------------------------------------------------------------


def test_tenant_a_reads_its_own_incident(seeded_records: SimpleNamespace) -> None:
    fetched = seeded_records.service.get_incident(
        seeded_records.incident_a.id, tenant=seeded_records.tenant_a
    )
    assert fetched.id == seeded_records.incident_a.id
    assert fetched.title == "tenant a outage"


def test_tenant_a_cannot_read_tenant_b_incident(
    seeded_records: SimpleNamespace,
) -> None:
    with pytest.raises(IncidentNotFoundError):
        seeded_records.service.get_incident(
            seeded_records.incident_b.id, tenant=seeded_records.tenant_a
        )


def test_foreign_and_missing_incident_are_indistinguishable_over_http(
    seeded_records: SimpleNamespace,
) -> None:
    with _client(seeded_records.path, tenant_id=TENANT_A) as client:
        foreign = client.get(f"/api/v1/incidents/{seeded_records.incident_b.id}")
        missing = client.get("/api/v1/incidents/does-not-exist")

    assert foreign.status_code == missing.status_code == 404
    assert _body(foreign) == _body(missing)
    assert TENANT_B not in foreign.text
    assert TENANT_A not in foreign.text


def test_incident_list_is_tenant_scoped(seeded_records: SimpleNamespace) -> None:
    listed = seeded_records.service.list_incidents(tenant=seeded_records.tenant_a)
    assert [item.id for item in listed] == [seeded_records.incident_a.id]


def test_incident_count_is_tenant_scoped(seeded_records: SimpleNamespace) -> None:
    assert seeded_records.service.count_incidents(tenant=seeded_records.tenant_a) == 1
    assert seeded_records.service.count_incidents(tenant=seeded_records.tenant_b) == 1


def test_incident_pagination_and_filters_stay_inside_tenant(
    seeded_records: SimpleNamespace,
) -> None:
    service = seeded_records.service
    for index in range(3):
        service.create_incident(
            title=f"a-{index}", severity="high" if index == 0 else "low",
            tenant=seeded_records.tenant_a,
        )
    service.create_incident(
        title="b-extra", severity="high", tenant=seeded_records.tenant_b
    )

    page = service.list_incidents(tenant=seeded_records.tenant_a, limit=2, offset=0)
    assert len(page) == 2
    assert all(item.title.startswith(("tenant a", "a-")) for item in page)

    high = service.list_incidents(tenant=seeded_records.tenant_a, severity="high")
    assert {item.title for item in high} == {"tenant a outage", "a-0"}
    assert service.count_incidents(tenant=seeded_records.tenant_a) == 4


# ---------------------------------------------------------------------------
# Ticket reads
# ---------------------------------------------------------------------------


def test_tenant_a_reads_its_own_ticket(seeded_records: SimpleNamespace) -> None:
    fetched = seeded_records.service.get_ticket(
        seeded_records.ticket_a.id, tenant=seeded_records.tenant_a
    )
    assert fetched.id == seeded_records.ticket_a.id


def test_tenant_a_cannot_read_tenant_b_ticket(seeded_records: SimpleNamespace) -> None:
    with pytest.raises(TicketNotFoundError):
        seeded_records.service.get_ticket(
            seeded_records.ticket_b.id, tenant=seeded_records.tenant_a
        )


def test_ticket_list_is_tenant_scoped(seeded_records: SimpleNamespace) -> None:
    listed = seeded_records.service.list_tickets(
        seeded_records.incident_a.id, tenant=seeded_records.tenant_a
    )
    assert [item.id for item in listed] == [seeded_records.ticket_a.id]


def test_ticket_count_and_global_list_exclude_other_tenant(
    seeded_records: SimpleNamespace,
) -> None:
    service = seeded_records.service
    assert service.count_tickets(tenant=seeded_records.tenant_a) == 1
    all_tickets = service.list_all_tickets(tenant=seeded_records.tenant_a)
    assert [item.id for item in all_tickets] == [seeded_records.ticket_a.id]


# ---------------------------------------------------------------------------
# Writes and deletes
# ---------------------------------------------------------------------------


def test_tenant_a_cannot_update_tenant_b_ticket(
    seeded_records: SimpleNamespace,
) -> None:
    repository = seeded_records.service.repository
    assert (
        repository.update_ticket(
            seeded_records.ticket_b.id,
            {"title": "hijacked"},
            tenant_id=TENANT_A,
        )
        is None
    )
    with pytest.raises(TicketNotFoundError):
        seeded_records.service.update_ticket(
            seeded_records.ticket_b.id,
            {"title": "hijacked"},
            tenant=seeded_records.tenant_a,
        )

    # Tenant B's record is untouched.
    assert (
        seeded_records.service.get_ticket(
            seeded_records.ticket_b.id, tenant=seeded_records.tenant_b
        ).title
        == "b ticket"
    )


def test_tenant_a_cannot_delete_tenant_b_incident(
    seeded_records: SimpleNamespace,
) -> None:
    repository = seeded_records.service.repository
    assert (
        repository.delete_incident(seeded_records.incident_b.id, tenant_id=TENANT_A)
        is False
    )
    with pytest.raises(IncidentNotFoundError):
        seeded_records.service.delete_incident(
            seeded_records.incident_b.id, tenant=seeded_records.tenant_a
        )

    # Tenant B's incident and ticket still exist.
    assert (
        seeded_records.service.get_incident(
            seeded_records.incident_b.id, tenant=seeded_records.tenant_b
        ).id
        == seeded_records.incident_b.id
    )
    assert (
        seeded_records.service.get_ticket(
            seeded_records.ticket_b.id, tenant=seeded_records.tenant_b
        ).id
        == seeded_records.ticket_b.id
    )


def test_tenant_a_can_update_and_delete_its_own_records(
    seeded_records: SimpleNamespace,
) -> None:
    service = seeded_records.service
    updated = service.update_ticket(
        seeded_records.ticket_a.id,
        {"title": "triaged"},
        tenant=seeded_records.tenant_a,
    )
    assert updated.title == "triaged"

    disposable = service.create_incident(
        title="delete me", tenant=seeded_records.tenant_a
    )
    assert service.delete_incident(disposable.id, tenant=seeded_records.tenant_a) is True
    with pytest.raises(IncidentNotFoundError):
        service.get_incident(disposable.id, tenant=seeded_records.tenant_a)


# ---------------------------------------------------------------------------
# HTTP surface
# ---------------------------------------------------------------------------


def test_http_lists_are_tenant_scoped(seeded_records: SimpleNamespace) -> None:
    with _client(seeded_records.path, tenant_id=TENANT_B) as client:
        incidents = client.get("/api/v1/incidents")
        tickets = client.get("/api/v1/tickets")

    assert incidents.status_code == 200
    assert [item["id"] for item in incidents.json()] == [
        seeded_records.incident_b.id
    ]
    assert tickets.status_code == 200
    assert [item["id"] for item in tickets.json()] == [seeded_records.ticket_b.id]


def test_http_cross_tenant_ticket_access_is_not_found(
    seeded_records: SimpleNamespace,
) -> None:
    with _client(seeded_records.path, tenant_id=TENANT_A) as client:
        fetched = client.get(f"/api/v1/tickets/{seeded_records.ticket_b.id}")
        patched = client.patch(
            f"/api/v1/tickets/{seeded_records.ticket_b.id}",
            json={"title": "hijacked"},
        )
        closed = client.post(f"/api/v1/tickets/{seeded_records.ticket_b.id}/close")

    assert fetched.status_code == 404
    assert patched.status_code == 404
    assert closed.status_code == 404
    for response in (fetched, patched, closed):
        assert TENANT_B not in response.text
        assert "sqlite" not in response.text.lower()
        assert "Traceback" not in response.text


def test_http_foreign_ticket_update_leaves_row_unchanged(
    seeded_records: SimpleNamespace,
) -> None:
    with _client(seeded_records.path, tenant_id=TENANT_A) as client:
        client.patch(
            f"/api/v1/tickets/{seeded_records.ticket_b.id}",
            json={"title": "hijacked"},
        )
    with _client(seeded_records.path, tenant_id=TENANT_B) as client:
        fetched = client.get(f"/api/v1/tickets/{seeded_records.ticket_b.id}")
    assert fetched.status_code == 200
    assert fetched.json()["title"] == "b ticket"


def test_token_without_tenant_identity_cannot_reach_data_routes(
    seeded_records: SimpleNamespace,
) -> None:
    with _client(seeded_records.path, tenant_id=None) as client:
        for path in (
            "/api/v1/incidents",
            f"/api/v1/incidents/{seeded_records.incident_a.id}",
            "/api/v1/tickets",
            f"/api/v1/tickets/{seeded_records.ticket_a.id}",
            "/api/v1/dashboard/stats",
        ):
            response = client.get(path)
            assert response.status_code == 403, path
            assert response.json()["error"]["message"] == "tenant context required"


def test_existing_role_based_authorization_still_applies(
    seeded_records: SimpleNamespace,
) -> None:
    app = create_app(
        db_path=str(seeded_records.path),
        checkpoint_db_path=str(seeded_records.path.parent / "checkpoints.sqlite"),
        auth_settings=AuthSettings(
            auth_mode="development",
            dev_auth_enabled=True,
            host="127.0.0.1",
            dev_tenant_id=TENANT_A,
        ),
    )
    app.dependency_overrides[get_current_principal] = lambda: Principal(
        subject="viewer", roles=["viewer"], tenant_id=TENANT_A
    )
    with TestClient(app) as client:
        assert client.get("/api/v1/incidents").status_code == 200
        assert client.get("/api/v1/tickets").status_code == 200
        assert (
            client.patch(
                f"/api/v1/tickets/{seeded_records.ticket_a.id}",
                json={"title": "blocked"},
            ).status_code
            == 403
        )
        assert client.post("/api/v1/incidents", json={"title": "no"}).status_code == 403


def test_global_dashboard_reads_are_tenant_scoped(
    seeded_records: SimpleNamespace,
) -> None:
    # Stage 4 restores dashboard aggregates and the global approval queue; both
    # now return tenant-local values instead of failing closed.
    with _client(seeded_records.path, tenant_id=TENANT_A) as client:
        stats = client.get("/api/v1/dashboard/stats")
        approvals = client.get("/api/v1/approvals")
        assert stats.status_code == 200
        assert stats.json()["total_incidents"] == 1
        assert stats.json()["total_tickets"] == 1
        assert approvals.status_code == 200
        assert approvals.json() == []
        for response in (stats, approvals):
            assert TENANT_B not in response.text
            assert seeded_records.incident_b.id not in response.text
            assert "select" not in response.text.lower()


# ---------------------------------------------------------------------------
# Contract shape
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "method",
    [
        "get_incident",
        "get_incident_by_number",
        "list_incidents",
        "count_incidents",
        "update_incident",
        "delete_incident",
        "get_ticket",
        "list_tickets",
        "list_all_tickets",
        "count_tickets",
        "update_ticket",
        # Phase 26.3.2 Stage 2: investigation-related reads.
        "get_investigation",
        "list_investigations",
        "list_all_investigations",
        "count_investigations",
        "group_investigations_by",
        "list_evidence",
        "get_approval",
        "list_approvals",
        "count_approvals",
        "list_resolutions",
        "list_incident_events",
    ],
)
def test_repository_methods_require_keyword_only_tenant_id(
    two_tenant_db: Path, method: str
) -> None:
    repository = IncidentRepository(ApplicationDatabase(two_tenant_db))
    parameter = inspect.signature(getattr(repository, method)).parameters["tenant_id"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is inspect.Parameter.empty


def test_service_methods_fail_closed_without_tenant(
    seeded_records: SimpleNamespace,
) -> None:
    service = seeded_records.service
    with pytest.raises(MissingTenantContextError):
        service.get_incident(seeded_records.incident_a.id, tenant=None)
    with pytest.raises(MissingTenantContextError):
        service.list_incidents(tenant=None)
    with pytest.raises(MissingTenantContextError):
        service.get_ticket(seeded_records.ticket_a.id, tenant=None)
    with pytest.raises(MissingTenantContextError):
        service.delete_incident(seeded_records.incident_a.id, tenant=None)


# ---------------------------------------------------------------------------
# Phase 26.3.2 Stage 2: investigation, evidence, approval, resolution, event
# ---------------------------------------------------------------------------


@pytest.fixture
def seeded_investigations(
    two_tenant_db: Path,
) -> SimpleNamespace:
    """One investigation graph per tenant in the same migrated database."""
    service = IncidentService(db_path=two_tenant_db)
    tenant_a = _context(TENANT_A)
    tenant_b = _context(TENANT_B)

    incident_a = service.create_incident(title="a outage", tenant=tenant_a)
    incident_b = service.create_incident(title="b outage", tenant=tenant_b)
    investigation_a = service.create_investigation(
        incident_id=incident_a.id, tenant=tenant_a
    )
    investigation_b = service.create_investigation(
        incident_id=incident_b.id, tenant=tenant_b
    )
    evidence_a = service.store_evidence(
        investigation_a.id,
        "diagnostic",
        tenant=tenant_a,
        source="tool-a",
        content={"owner": "a"},
    )
    evidence_b = service.store_evidence(
        investigation_b.id,
        "diagnostic",
        tenant=tenant_b,
        source="tool-b",
        content={"owner": "b"},
    )
    approval_a = service.create_approval(
        incident_id=incident_a.id,
        investigation_id=investigation_a.id,
        tenant=tenant_a,
    )
    approval_b = service.create_approval(
        incident_id=incident_b.id,
        investigation_id=investigation_b.id,
        tenant=tenant_b,
    )
    resolution_a = service.record_resolution(
        incident_id=incident_a.id,
        investigation_id=investigation_a.id,
        resolution_summary="a resolved",
        tenant=tenant_a,
    )
    resolution_b = service.record_resolution(
        incident_id=incident_b.id,
        investigation_id=investigation_b.id,
        resolution_summary="b resolved",
        tenant=tenant_b,
    )
    event_a = service.record_incident_event(
        incident_a.id, "note", tenant=tenant_a, metadata={"owner": "a"}
    )
    event_b = service.record_incident_event(
        incident_b.id, "note", tenant=tenant_b, metadata={"owner": "b"}
    )
    return SimpleNamespace(
        path=two_tenant_db,
        service=service,
        tenant_a=tenant_a,
        tenant_b=tenant_b,
        incident_a=incident_a,
        incident_b=incident_b,
        investigation_a=investigation_a,
        investigation_b=investigation_b,
        evidence_a=evidence_a,
        evidence_b=evidence_b,
        approval_a=approval_a,
        approval_b=approval_b,
        resolution_a=resolution_a,
        resolution_b=resolution_b,
        event_a=event_a,
        event_b=event_b,
    )


def test_tenant_a_reads_its_own_investigation_graph(
    seeded_investigations: SimpleNamespace,
) -> None:
    # T1 + T13: same-tenant reads keep working across the graph.
    data = seeded_investigations
    service = data.service
    investigation = service.get_investigation(
        data.investigation_a.id, tenant=data.tenant_a
    )
    assert investigation.id == data.investigation_a.id
    assert [item.id for item in service.list_evidence(
        data.investigation_a.id, tenant=data.tenant_a
    )] == [data.evidence_a.id]
    assert service.get_approval(
        data.approval_a.id, tenant=data.tenant_a
    ).id == data.approval_a.id
    assert [item.id for item in service.list_resolutions(
        data.incident_a.id, tenant=data.tenant_a
    )] == [data.resolution_a.id]
    assert [item.id for item in service.list_incident_events(
        data.incident_a.id, tenant=data.tenant_a
    )] == [data.event_a.id]


def test_tenant_a_cannot_read_tenant_b_investigation_graph(
    seeded_investigations: SimpleNamespace,
) -> None:
    # T2, T6, T7, T9, T10 at the service and repository boundary.
    data = seeded_investigations
    service = data.service
    repository = service.repository

    with pytest.raises(InvestigationNotFoundError):
        service.get_investigation(data.investigation_b.id, tenant=data.tenant_a)
    assert repository.get_investigation(
        data.investigation_b.id, tenant_id=TENANT_A
    ) is None

    with pytest.raises(InvestigationNotFoundError):
        service.list_evidence(data.investigation_b.id, tenant=data.tenant_a)
    assert repository.list_evidence(
        data.investigation_b.id, tenant_id=TENANT_A
    ) == []

    with pytest.raises(ApprovalNotFoundError):
        service.get_approval(data.approval_b.id, tenant=data.tenant_a)
    assert repository.get_approval(
        data.approval_b.id, tenant_id=TENANT_A
    ) is None

    # A foreign parent is a not-found incident, and the child read stays empty.
    with pytest.raises(IncidentNotFoundError):
        service.list_resolutions(data.incident_b.id, tenant=data.tenant_a)
    assert repository.list_resolutions(
        data.incident_b.id, tenant_id=TENANT_A
    ) == []

    with pytest.raises(IncidentNotFoundError):
        service.list_incident_events(data.incident_b.id, tenant=data.tenant_a)
    assert repository.list_incident_events(
        data.incident_b.id, tenant_id=TENANT_A
    ) == []

    # Tenant B's graph is untouched and still readable by B.
    assert service.get_investigation(
        data.investigation_b.id, tenant=data.tenant_b
    ).id == data.investigation_b.id


def test_investigation_lists_and_counts_are_tenant_scoped(
    seeded_investigations: SimpleNamespace,
) -> None:
    # T3 + T4.
    data = seeded_investigations
    service = data.service
    assert [item.id for item in service.list_investigations(
        data.incident_a.id, tenant=data.tenant_a
    )] == [data.investigation_a.id]
    assert [item.id for item in service.list_all_investigations(
        tenant=data.tenant_a
    )] == [data.investigation_a.id]
    assert service.count_investigations(tenant=data.tenant_a) == 1
    assert service.count_investigations(tenant=data.tenant_b) == 1



def test_investigation_breakdown_excludes_other_tenant(
    seeded_investigations: SimpleNamespace,
) -> None:
    # T5: scope precedes GROUP BY.
    data = seeded_investigations
    assert data.service.investigation_breakdown(
        "status", tenant=data.tenant_a
    ) == {"started": 1}


def test_approval_lists_and_counts_are_tenant_scoped(
    seeded_investigations: SimpleNamespace,
) -> None:
    # T8 + T14: incident/investigation filters are checked on both sides.
    data = seeded_investigations
    service = data.service
    assert [item.id for item in service.list_approvals(
        tenant=data.tenant_a
    )] == [data.approval_a.id]
    assert service.count_approvals(tenant=data.tenant_a) == 1

    # A and B relationships cannot be combined.
    assert service.repository.list_approvals(
        tenant_id=TENANT_A,
        incident_id=data.incident_b.id,
        investigation_id=data.investigation_b.id,
    ) == []
    assert service.repository.list_approvals(
        tenant_id=TENANT_A,
        incident_id=data.incident_a.id,
        investigation_id=data.investigation_b.id,
    ) == []
    assert [item.id for item in service.list_approvals(
        tenant=data.tenant_a,
        incident_id=data.incident_a.id,
        investigation_id=data.investigation_a.id,
    )] == [data.approval_a.id]


def test_foreign_and_missing_investigation_responses_are_identical(
    seeded_investigations: SimpleNamespace,
) -> None:
    # T11 + T12.
    data = seeded_investigations
    with _client(data.path, tenant_id=TENANT_A) as client:
        foreign = client.get(f"/api/v1/investigations/{data.investigation_b.id}")
        missing = client.get("/api/v1/investigations/does-not-exist")
        foreign_evidence = client.get(
            f"/api/v1/investigations/{data.investigation_b.id}/evidence"
        )
        missing_evidence = client.get(
            "/api/v1/investigations/does-not-exist/evidence"
        )
        foreign_approval = client.get(
            f"/api/v1/investigations/{data.investigation_b.id}/approval"
        )
        missing_approval = client.get(
            "/api/v1/investigations/does-not-exist/approval"
        )
        for child in ("investigations", "approvals", "resolutions", "history"):
            foreign_child = client.get(
                f"/api/v1/incidents/{data.incident_b.id}/{child}"
            )
            missing_child = client.get(
                f"/api/v1/incidents/does-not-exist/{child}"
            )
            assert foreign_child.status_code == missing_child.status_code == 404
            assert _body(foreign_child) == _body(missing_child)

    assert foreign.status_code == missing.status_code == 404
    assert _body(foreign) == _body(missing)
    assert foreign_evidence.status_code == missing_evidence.status_code == 404
    assert _body(foreign_evidence) == _body(missing_evidence)
    assert foreign_approval.status_code == missing_approval.status_code == 404
    assert _body(foreign_approval) == _body(missing_approval)


def test_history_and_joined_reads_never_contain_foreign_rows(
    seeded_investigations: SimpleNamespace,
) -> None:
    # T17 + T18.
    data = seeded_investigations
    history = data.service.get_incident_history(
        data.incident_a.id, tenant=data.tenant_a
    )
    assert [item.id for item in history["investigations"]] == [
        data.investigation_a.id
    ]
    assert [item.id for item in history["approvals"]] == [data.approval_a.id]
    assert [item.id for item in history["resolutions"]] == [data.resolution_a.id]
    assert [item.id for item in history["events"]] == [data.event_a.id]

    with _client(data.path, tenant_id=TENANT_A) as client:
        responses = [
            client.get(f"/api/v1/incidents/{data.incident_a.id}/history"),
            client.get(f"/api/v1/incidents/{data.incident_a.id}/investigations"),
            client.get(f"/api/v1/investigations/{data.investigation_a.id}/evidence"),
            client.get("/api/v1/investigations"),
        ]
        listed = client.get("/api/v1/investigations")

    for response in responses:
        assert response.status_code == 200
        for leaked in (TENANT_A, TENANT_B, data.investigation_b.id):
            assert leaked not in response.text
        lowered = response.text.lower()
        assert "sqlite" not in lowered
        assert "select " not in lowered
        assert "traceback" not in lowered
    assert [item["id"] for item in listed.json()] == [data.investigation_a.id]


def test_investigation_service_methods_require_tenant_context(
    seeded_investigations: SimpleNamespace,
) -> None:
    # T16.
    data = seeded_investigations
    service = data.service
    calls = [
        lambda: service.get_investigation(data.investigation_a.id, tenant=None),
        lambda: service.list_investigations(data.incident_a.id, tenant=None),
        lambda: service.list_all_investigations(tenant=None),
        lambda: service.count_investigations(tenant=None),
        lambda: service.investigation_breakdown("status", tenant=None),
        lambda: service.list_evidence(data.investigation_a.id, tenant=None),
        lambda: service.get_approval(data.approval_a.id, tenant=None),
        lambda: service.list_approvals(tenant=None),
        lambda: service.count_approvals(tenant=None),
        lambda: service.list_resolutions(data.incident_a.id, tenant=None),
        lambda: service.list_incident_events(data.incident_a.id, tenant=None),
        lambda: service.get_incident_history(data.incident_a.id, tenant=None),
        lambda: service.has_active_investigation(data.incident_a.id, tenant=None),
    ]
    for call in calls:
        with pytest.raises(MissingTenantContextError):
            call()
