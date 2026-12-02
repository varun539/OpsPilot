"""Tests for read-only dashboard, approvals queue, and global list endpoints."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from conftest import TEST_TENANT_ID, provision_tenant_database, tenant_context
from fastapi.testclient import TestClient

from backend.app.auth.config import AuthSettings
from backend.app.auth.dependencies import get_current_principal
from backend.app.auth.models import Principal, TenantContext
from backend.app.main import create_app


def _app(tmp_path: Path):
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
    )


def test_dashboard_stats_are_tenant_scoped(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with TestClient(app) as client:
        client.post(
            "/api/v1/incidents",
            json={"title": "a", "severity": "critical", "status": "investigating"},
        )
        client.post("/api/v1/incidents", json={"title": "b", "severity": "low"})

        response = client.get("/api/v1/dashboard/stats")
        assert response.status_code == 200
        body = response.json()
        assert body["total_incidents"] == 2
        assert body["investigating_incidents"] == 1
        assert body["open_incidents"] == 1
        assert body["total_tickets"] == 0
        assert body["pending_approvals"] == 0
        assert {
            item["name"]: item["count"] for item in body["incidents_by_severity"]
        } == {"critical": 1, "low": 1}


def test_global_ticket_listing_and_filters(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with TestClient(app) as client:
        incident = client.post("/api/v1/incidents", json={"title": "a"}).json()
        client.post(
            f"/api/v1/incidents/{incident['id']}/tickets",
            json={"title": "high ticket", "priority": "high"},
        )
        client.post(
            f"/api/v1/incidents/{incident['id']}/tickets",
            json={"title": "low ticket", "priority": "low"},
        )
        response = client.get("/api/v1/tickets")
        assert response.status_code == 200
        assert len(response.json()) == 2
        filtered = client.get("/api/v1/tickets", params={"priority": "high"})
        assert len(filtered.json()) == 1
        assert filtered.json()[0]["title"] == "high ticket"


def test_global_investigation_listing_is_tenant_scoped(
    tmp_path: Path, tenant_context: TenantContext
) -> None:
    app = _app(tmp_path)
    with TestClient(app) as client:
        incident = client.post("/api/v1/incidents", json={"title": "a"}).json()
        investigation = app.state.incident_service.create_investigation(
            incident_id=incident["id"], status="started", workflow_status="running", tenant=tenant_context
        )
        response = client.get("/api/v1/investigations")
        assert response.status_code == 200
        assert [item["id"] for item in response.json()] == [investigation.id]
        filtered = client.get(
            "/api/v1/investigations", params={"workflow_status": "completed"}
        )
        assert filtered.status_code == 200
        assert filtered.json() == []


def test_global_approval_queue_is_tenant_scoped(
    tmp_path: Path, tenant_context: TenantContext
) -> None:
    app = _app(tmp_path)
    with TestClient(app) as client:
        incident = client.post(
            "/api/v1/incidents", json={"title": "db latency", "severity": "high"}
        ).json()
        investigation = app.state.incident_service.create_investigation(
            incident_id=incident["id"],
            status="running",
            workflow_status="awaiting_approval",
            tenant=tenant_context,
        )
        approval = app.state.incident_service.create_approval(
            incident_id=incident["id"], investigation_id=investigation.id, tenant=tenant_context
        )

        response = client.get("/api/v1/approvals", params={"status": "pending"})
        assert response.status_code == 200
        body = response.json()
        assert [item["approval"]["id"] for item in body] == [approval.id]
        assert body[0]["incident"]["id"] == incident["id"]
        assert body[0]["investigation"]["id"] == investigation.id


def test_viewer_can_read_scoped_data_but_not_mutate(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with TestClient(app) as client:
        app.dependency_overrides[get_current_principal] = lambda: Principal(
            subject="viewer", roles=["viewer"], tenant_id=TEST_TENANT_ID
        )
        # Scoped reads, including dashboard aggregates, are allowed for viewers.
        assert client.get("/api/v1/incidents").status_code == 200
        assert client.get("/api/v1/tickets").status_code == 200
        assert client.get("/api/v1/dashboard/stats").status_code == 200
        assert client.get("/api/v1/approvals").status_code == 200
        assert client.get("/api/v1/investigations").status_code == 200
        assert (
            client.post("/api/v1/incidents", json={"title": "nope"}).status_code
            == 403
        )


def test_dashboard_requires_authentication() -> None:
    directory = tempfile.mkdtemp()
    db_path = provision_tenant_database(os.path.join(directory, "app.sqlite"))
    settings = AuthSettings(
        auth_mode="development", dev_auth_enabled=False, host="127.0.0.1"
    )
    app = create_app(
        db_path=str(db_path), auth_settings=settings
    )
    with TestClient(app) as client:
        assert client.get("/api/v1/dashboard/stats").status_code == 401
