"""Phase 26.3.2 Stage 4: two-tenant dashboard and approval-queue isolation.

Every test uses an explicit, temporary, file-backed, migrated SQLite database
seeded with three real tenants (A, B and an empty C). Nothing here is autouse
and no application or production database is touched.

Coverage map:
    T1  tenant A statistics contain only A's values
    T2  tenant B statistics contain only B's values
    T3  tenant A incident breakdown excludes B
    T4  tenant A investigation breakdown excludes B
    T5  tenant A ticket counts exclude B
    T6  tenant A approval counts exclude B
    T7  tenant A approval queue includes only A's approvals
    T8  tenant A dashboard investigation list includes only A's
    T9  approval joins cannot combine a foreign incident or investigation
    T10 missing tenant context receives 403 before any database access
    T11 empty tenants receive zero/empty aggregates
    T12 pagination and filters remain tenant-local
    T13 same-tenant results preserve the existing API response shapes
    T14 no tenant IDs, SQL text or raw exceptions appear in responses
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import TEST_TENANT_SUBJECT, provision_tenant_database
from fastapi.testclient import TestClient

from backend.app.api.schemas import DashboardStats
from backend.app.auth.config import AuthSettings
from backend.app.auth.models import TenantContext
from backend.app.incidents.exceptions import MissingTenantContextError
from backend.app.incidents.service import IncidentService
from backend.app.main import create_app

TENANT_A = "dashboard-tenant-a"
TENANT_B = "dashboard-tenant-b"
TENANT_C = "dashboard-tenant-c"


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


def _breakdown(payload: list[dict[str, object]]) -> dict[str, int]:
    return {str(item["name"]): int(item["count"]) for item in payload}  # type: ignore[arg-type]


@pytest.fixture
def seeded(tmp_path: Path) -> SimpleNamespace:
    """Three tenants with deliberately different aggregate shapes."""
    path = provision_tenant_database(tmp_path / "app.sqlite", tenant_id=TENANT_A)
    _add_tenant(path, TENANT_B)
    _add_tenant(path, TENANT_C)
    service = IncidentService(db_path=path)
    tenant_a = _context(TENANT_A)
    tenant_b = _context(TENANT_B)

    # Tenant A: three incidents, two tickets, two investigations, two approvals.
    a_open = service.create_incident(
        title="a open", severity="critical", status="open", tenant=tenant_a
    )
    a_investigating = service.create_incident(
        title="a investigating", severity="high", status="investigating", tenant=tenant_a
    )
    a_resolved = service.create_incident(
        title="a resolved", severity="low", status="resolved", tenant=tenant_a
    )
    a_ticket_open = service.create_ticket(
        incident_id=a_open.id, title="a open ticket", priority="high", tenant=tenant_a
    )
    a_ticket_closed = service.create_ticket(
        incident_id=a_investigating.id,
        title="a closed ticket",
        priority="low",
        tenant=tenant_a,
    )
    service.update_ticket(a_ticket_closed.id, status="closed", tenant=tenant_a)
    a_inv_completed = service.create_investigation(
        incident_id=a_open.id, workflow_status="completed", tenant=tenant_a
    )
    a_inv_failed = service.create_investigation(
        incident_id=a_investigating.id, workflow_status="failed", tenant=tenant_a
    )
    a_approval_pending = service.create_approval(
        incident_id=a_open.id, investigation_id=a_inv_completed.id, tenant=tenant_a
    )
    a_approval_approved = service.create_approval(
        incident_id=a_investigating.id,
        investigation_id=a_inv_failed.id,
        tenant=tenant_a,
    )
    service.record_approval(
        a_approval_approved.id,
        "approved",
        tenant=tenant_a,
        decided_by="reviewer-a",
        reason="tenant a decision only",
    )

    # Tenant B: one of each, different values.
    b_incident = service.create_incident(
        title="b open", severity="critical", status="open", tenant=tenant_b
    )
    b_ticket = service.create_ticket(
        incident_id=b_incident.id, title="b ticket", priority="high", tenant=tenant_b
    )
    b_inv = service.create_investigation(
        incident_id=b_incident.id, workflow_status="running", tenant=tenant_b
    )
    b_approval = service.create_approval(
        incident_id=b_incident.id, investigation_id=b_inv.id, tenant=tenant_b
    )

    return SimpleNamespace(
        path=path,
        service=service,
        tenant_a=tenant_a,
        tenant_b=tenant_b,
        tenant_c=_context(TENANT_C),
        a_open=a_open,
        a_investigating=a_investigating,
        a_resolved=a_resolved,
        a_ticket_open=a_ticket_open,
        a_ticket_closed=a_ticket_closed,
        a_inv_completed=a_inv_completed,
        a_inv_failed=a_inv_failed,
        a_approval_pending=a_approval_pending,
        a_approval_approved=a_approval_approved,
        b_incident=b_incident,
        b_ticket=b_ticket,
        b_inv=b_inv,
        b_approval=b_approval,
    )


# ---------------------------------------------------------------------------
# T1 / T2 - statistics
# ---------------------------------------------------------------------------


def test_t1_tenant_a_statistics_contain_only_a_values(seeded: SimpleNamespace) -> None:
    with _client(seeded.path, tenant_id=TENANT_A) as client:
        response = client.get("/api/v1/dashboard/stats")
    assert response.status_code == 200
    body = response.json()
    assert body["total_incidents"] == 3
    assert body["open_incidents"] == 1
    assert body["investigating_incidents"] == 1
    assert body["resolved_incidents"] == 1
    assert body["total_tickets"] == 2
    assert body["open_tickets"] == 1
    assert body["total_investigations"] == 2
    assert body["completed_investigations"] == 1
    assert body["failed_investigations"] == 1
    assert body["pending_approvals"] == 1


def test_t2_tenant_b_statistics_contain_only_b_values(seeded: SimpleNamespace) -> None:
    with _client(seeded.path, tenant_id=TENANT_B) as client:
        response = client.get("/api/v1/dashboard/stats")
    assert response.status_code == 200
    body = response.json()
    assert body["total_incidents"] == 1
    assert body["open_incidents"] == 1
    assert body["investigating_incidents"] == 0
    assert body["resolved_incidents"] == 0
    assert body["total_tickets"] == 1
    assert body["open_tickets"] == 1
    assert body["total_investigations"] == 1
    assert body["completed_investigations"] == 0
    assert body["failed_investigations"] == 0
    assert body["pending_approvals"] == 1


# ---------------------------------------------------------------------------
# T3 - T6 - individual aggregates
# ---------------------------------------------------------------------------


def test_t3_tenant_a_incident_breakdown_excludes_b(seeded: SimpleNamespace) -> None:
    with _client(seeded.path, tenant_id=TENANT_A) as client:
        body = client.get("/api/v1/dashboard/stats").json()
    assert _breakdown(body["incidents_by_severity"]) == {
        "critical": 1,
        "high": 1,
        "low": 1,
    }
    assert _breakdown(body["incidents_by_status"]) == {
        "open": 1,
        "investigating": 1,
        "resolved": 1,
    }
    # B also has a critical incident; a merged aggregate would report two.
    assert "critical" in _breakdown(body["incidents_by_severity"])
    assert sum(_breakdown(body["incidents_by_severity"]).values()) == 3


def test_t4_tenant_a_investigation_breakdown_excludes_b(
    seeded: SimpleNamespace,
) -> None:
    with _client(seeded.path, tenant_id=TENANT_A) as client:
        body = client.get("/api/v1/dashboard/stats").json()
    assert _breakdown(body["investigations_by_workflow_status"]) == {
        "completed": 1,
        "failed": 1,
    }
    assert "running" not in _breakdown(body["investigations_by_workflow_status"])
    assert seeded.service.investigation_breakdown(
        "workflow_status", tenant=seeded.tenant_a
    ) == {"completed": 1, "failed": 1}
    assert seeded.service.investigation_breakdown(
        "workflow_status", tenant=seeded.tenant_b
    ) == {"running": 1}


def test_t5_tenant_a_ticket_counts_exclude_b(seeded: SimpleNamespace) -> None:
    assert seeded.service.count_tickets(tenant=seeded.tenant_a) == 2
    assert seeded.service.count_tickets(tenant=seeded.tenant_b) == 1
    with _client(seeded.path, tenant_id=TENANT_A) as client:
        body = client.get("/api/v1/dashboard/stats").json()
    assert body["total_tickets"] == 2
    assert body["open_tickets"] == 1


def test_t6_tenant_a_approval_counts_exclude_b(seeded: SimpleNamespace) -> None:
    assert seeded.service.count_approvals(tenant=seeded.tenant_a) == 2
    assert seeded.service.count_approvals(
        status="approved", tenant=seeded.tenant_a
    ) == 1
    assert seeded.service.count_approvals(tenant=seeded.tenant_b) == 1
    with _client(seeded.path, tenant_id=TENANT_A) as client:
        body = client.get("/api/v1/dashboard/stats").json()
    assert body["pending_approvals"] == 1


# ---------------------------------------------------------------------------
# T7 / T8 - queue and investigation listing
# ---------------------------------------------------------------------------


def test_t7_tenant_a_approval_queue_includes_only_a_approvals(
    seeded: SimpleNamespace,
) -> None:
    with _client(seeded.path, tenant_id=TENANT_A) as client:
        response = client.get("/api/v1/approvals")
    assert response.status_code == 200
    approval_ids = {item["approval"]["id"] for item in response.json()}
    assert approval_ids == {
        seeded.a_approval_pending.id,
        seeded.a_approval_approved.id,
    }
    assert seeded.b_approval.id not in response.text
    assert seeded.b_incident.id not in response.text
    assert seeded.b_inv.id not in response.text


def test_t8_tenant_a_investigation_list_includes_only_a(seeded: SimpleNamespace) -> None:
    with _client(seeded.path, tenant_id=TENANT_A) as client:
        response = client.get("/api/v1/investigations")
    assert response.status_code == 200
    ids = {item["id"] for item in response.json()}
    assert ids == {seeded.a_inv_completed.id, seeded.a_inv_failed.id}
    assert seeded.b_inv.id not in response.text


# ---------------------------------------------------------------------------
# T9 - join safety
# ---------------------------------------------------------------------------


def test_t9_approval_joins_cannot_combine_foreign_parents(
    seeded: SimpleNamespace,
) -> None:
    """Even with the consistency triggers removed, no foreign parent is joined.

    The migration normally rejects these rows outright; dropping the insert
    trigger in this temporary database lets the test prove the query layer is
    independently safe rather than relying on the schema alone.
    """
    corrupt_incident = "corrupt-approval-incident"
    corrupt_investigation = "corrupt-approval-investigation"
    now = datetime.now(timezone.utc).isoformat()
    connection = sqlite3.connect(str(seeded.path))
    try:
        connection.execute("DROP TRIGGER IF EXISTS trg_approvals_tenant_insert")
        connection.execute(
            "INSERT INTO approvals (id, incident_id, investigation_id, approval_type, "
            "status, requested_at, decided_at, decided_by, decision_reason, created_at, "
            "tenant_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                corrupt_incident,
                seeded.b_incident.id,
                None,
                "human_review",
                "pending",
                now,
                None,
                None,
                None,
                now,
                TENANT_A,
            ),
        )
        connection.execute(
            "INSERT INTO approvals (id, incident_id, investigation_id, approval_type, "
            "status, requested_at, decided_at, decided_by, decision_reason, created_at, "
            "tenant_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                corrupt_investigation,
                seeded.a_open.id,
                seeded.b_inv.id,
                "human_review",
                "pending",
                now,
                None,
                None,
                "foreign parent reason",
                now,
                TENANT_A,
            ),
        )
        connection.commit()
    finally:
        connection.close()

    with _client(seeded.path, tenant_id=TENANT_A) as client:
        response = client.get("/api/v1/approvals")
    assert response.status_code == 200
    approval_ids = {item["approval"]["id"] for item in response.json()}
    assert corrupt_incident not in approval_ids
    assert corrupt_investigation not in approval_ids
    assert seeded.b_incident.id not in response.text
    assert seeded.b_inv.id not in response.text
    assert "foreign parent reason" not in response.text


# ---------------------------------------------------------------------------
# T10 - missing tenant context
# ---------------------------------------------------------------------------


def test_t10_missing_tenant_context_is_forbidden_before_database_access(
    seeded: SimpleNamespace,
) -> None:
    with _client(seeded.path, tenant_id=None) as client:
        for path in (
            "/api/v1/dashboard/stats",
            "/api/v1/approvals",
            "/api/v1/investigations",
        ):
            response = client.get(path)
            assert response.status_code == 403
            assert response.json()["error"]["code"] == "forbidden"

    with pytest.raises(MissingTenantContextError):
        seeded.service.dashboard_stats(tenant=None)  # type: ignore[arg-type]
    with pytest.raises(MissingTenantContextError):
        seeded.service.incident_breakdown("status", tenant=None)  # type: ignore[arg-type]
    with pytest.raises(MissingTenantContextError):
        seeded.service.approval_queue(tenant=None)  # type: ignore[arg-type]
    # The repository requires an explicit keyword-only tenant.
    with pytest.raises(TypeError):
        seeded.service.repository.group_incidents_by("status")  # type: ignore[call-arg]
    with pytest.raises(MissingTenantContextError):
        seeded.service.repository.group_incidents_by("status", tenant_id="")
    with pytest.raises(ValueError):
        seeded.service.repository.group_incidents_by(
            "status; DROP TABLE incidents", tenant_id=TENANT_A
        )


# ---------------------------------------------------------------------------
# T11 - empty tenant
# ---------------------------------------------------------------------------


def test_t11_empty_tenant_receives_zero_and_empty_aggregates(
    seeded: SimpleNamespace,
) -> None:
    with _client(seeded.path, tenant_id=TENANT_C) as client:
        stats = client.get("/api/v1/dashboard/stats")
        approvals = client.get("/api/v1/approvals")
        investigations = client.get("/api/v1/investigations")
    assert stats.status_code == 200
    body = stats.json()
    for key in (
        "total_incidents",
        "open_incidents",
        "investigating_incidents",
        "awaiting_approval_incidents",
        "resolved_incidents",
        "total_tickets",
        "open_tickets",
        "total_investigations",
        "pending_approvals",
        "completed_investigations",
        "failed_investigations",
    ):
        assert body[key] == 0
    assert body["incidents_by_severity"] == []
    assert body["incidents_by_status"] == []
    assert body["investigations_by_workflow_status"] == []
    assert approvals.status_code == 200 and approvals.json() == []
    assert investigations.status_code == 200 and investigations.json() == []


# ---------------------------------------------------------------------------
# T12 - pagination and filters
# ---------------------------------------------------------------------------


def test_t12_pagination_and_filters_remain_tenant_local(
    seeded: SimpleNamespace,
) -> None:
    with _client(seeded.path, tenant_id=TENANT_A) as client:
        first = client.get("/api/v1/approvals", params={"limit": 1, "offset": 0})
        second = client.get("/api/v1/approvals", params={"limit": 1, "offset": 1})
        approved = client.get("/api/v1/approvals", params={"status": "approved"})
        completed = client.get(
            "/api/v1/investigations", params={"workflow_status": "completed"}
        )
        foreign_parent = client.get(
            "/api/v1/investigations", params={"incident_id": seeded.b_incident.id}
        )

    first_ids = {item["approval"]["id"] for item in first.json()}
    second_ids = {item["approval"]["id"] for item in second.json()}
    assert len(first_ids) == 1 and len(second_ids) == 1
    assert first_ids.isdisjoint(second_ids)
    assert first_ids | second_ids == {
        seeded.a_approval_pending.id,
        seeded.a_approval_approved.id,
    }
    assert [item["approval"]["id"] for item in approved.json()] == [
        seeded.a_approval_approved.id
    ]
    assert [item["id"] for item in completed.json()] == [seeded.a_inv_completed.id]
    # A filter naming another tenant's incident must not reveal it.
    assert foreign_parent.status_code == 404
    assert foreign_parent.json()["error"]["code"] == "not_found"


# ---------------------------------------------------------------------------
# T13 - response shapes
# ---------------------------------------------------------------------------


def test_t13_same_tenant_results_preserve_api_shapes(seeded: SimpleNamespace) -> None:
    with _client(seeded.path, tenant_id=TENANT_A) as client:
        stats = client.get("/api/v1/dashboard/stats").json()
        queue = client.get("/api/v1/approvals").json()
        investigations = client.get("/api/v1/investigations").json()

    assert set(stats) == set(DashboardStats.model_fields)
    for key in (
        "incidents_by_severity",
        "incidents_by_status",
        "investigations_by_workflow_status",
    ):
        for item in stats[key]:
            assert set(item) == {"name", "count"}
    assert all(set(item) == {"approval", "incident", "investigation"} for item in queue)
    assert queue[0]["approval"]["status"] in {"pending", "approved"}
    assert {"id", "incident_id", "status", "workflow_status"} <= set(investigations[0])
    assert "tenant_id" not in str(stats)
    assert "tenant_id" not in str(queue)
    assert "tenant_id" not in str(investigations)


# ---------------------------------------------------------------------------
# T14 - sanitized errors
# ---------------------------------------------------------------------------


def test_t14_responses_never_expose_tenant_ids_sql_or_raw_exceptions(
    seeded: SimpleNamespace,
) -> None:
    with _client(seeded.path, tenant_id=TENANT_A) as client:
        texts = [
            client.get("/api/v1/dashboard/stats").text,
            client.get("/api/v1/approvals").text,
            client.get("/api/v1/investigations").text,
        ]
    for text in texts:
        for secret in (TENANT_A, TENANT_B, TENANT_C, seeded.b_incident.id, seeded.b_inv.id):
            assert secret not in text
        assert "SELECT" not in text
        assert "Traceback" not in text
        assert "sqlite" not in text.lower()

    # A raw SQLite failure is translated to a fixed, sanitized 500 response.
    app = create_app(
        db_path=str(seeded.path),
        checkpoint_db_path=str(seeded.path.parent / "checkpoints.sqlite"),
        auth_settings=AuthSettings(
            auth_mode="development",
            dev_auth_enabled=True,
            host="127.0.0.1",
            dev_tenant_id=TENANT_A,
        ),
    )

    def _boom(*args: object, **kwargs: object) -> None:
        raise sqlite3.OperationalError(
            f"SELECT * FROM incidents WHERE tenant_id = '{TENANT_A}'"
        )

    app.state.incident_service.incident_breakdown = _boom
    with TestClient(app, raise_server_exceptions=False) as client:
        failure = client.get("/api/v1/dashboard/stats")
    assert failure.status_code == 500
    assert failure.json()["error"]["code"] == "internal_error"
    assert failure.json()["error"]["message"] == "internal server error"
    assert TENANT_A not in failure.text
    assert "SELECT" not in failure.text
    assert "OperationalError" not in failure.text
