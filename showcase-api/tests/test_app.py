"""Offline tests for the isolated showcase API (no external services)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as showcase_app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(showcase_app.app, raise_server_exceptions=False)

READ_ROUTES = [
    "/health",
    "/api/showcase/dashboard",
    "/api/showcase/incidents",
    "/api/showcase/incidents/showcase-inc-001",
    "/api/showcase/investigations",
    "/api/showcase/investigations/showcase-inv-001",
    "/api/showcase/approvals",
    "/api/showcase/tickets",
    "/api/showcase/architecture",
]


def test_health():
    response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["environment"] == "showcase"
    assert body["synthetic"] is True
    assert body["warning"] == "SHOWCASE ENVIRONMENT — SYNTHETIC DATA — READ ONLY"


def test_fixture_counts_and_kpi_consistency():
    incidents = client.get("/api/showcase/incidents").json()
    investigations = client.get("/api/showcase/investigations").json()
    approvals = client.get("/api/showcase/approvals").json()
    tickets = client.get("/api/showcase/tickets").json()
    assert len(incidents) == 8
    assert len(investigations) == 4
    assert len(approvals) == 3
    assert len(tickets) == 5

    stats = client.get("/api/showcase/dashboard").json()
    derived = {
        "total_incidents": len(incidents),
        "open_incidents": sum(1 for i in incidents if i["status"] == "open"),
        "investigating_incidents": sum(1 for i in incidents if i["status"] == "investigating"),
        "awaiting_approval_incidents": sum(
            1 for i in incidents if i["status"] == "awaiting_approval"
        ),
        "resolved_incidents": sum(1 for i in incidents if i["status"] == "resolved"),
        "total_tickets": len(tickets),
        "open_tickets": sum(
            1 for t in tickets if t["status"] in {"open", "in_progress", "blocked"}
        ),
        "total_investigations": len(investigations),
        "pending_approvals": sum(1 for a in approvals if a["approval"]["status"] == "pending"),
        "completed_investigations": sum(
            1 for item in investigations
            if item["investigation"]["workflow_status"] == "completed"
        ),
        "failed_investigations": sum(
            1 for item in investigations
            if item["investigation"]["workflow_status"] in {"failed", "resume_failed"}
        ),
    }
    for key, expected in derived.items():
        assert stats[key] == expected, key

    # Exact Phase 1 KPI values.
    assert stats["total_incidents"] == 8
    assert stats["open_incidents"] == 2
    assert stats["investigating_incidents"] == 2
    assert stats["awaiting_approval_incidents"] == 1
    assert stats["resolved_incidents"] == 2
    assert stats["total_tickets"] == 5
    assert stats["open_tickets"] == 3
    assert stats["total_investigations"] == 4
    assert stats["pending_approvals"] == 2
    assert stats["completed_investigations"] == 1
    assert stats["failed_investigations"] == 0

    def breakdown_map(items):
        return {item["name"]: item["count"] for item in items}

    assert breakdown_map(stats["incidents_by_severity"]) == {
        "critical": 1,
        "high": 2,
        "low": 2,
        "medium": 3,
    }
    assert breakdown_map(stats["incidents_by_status"]) == {
        "awaiting_approval": 1,
        "closed": 1,
        "investigating": 2,
        "open": 2,
        "resolved": 2,
    }
    assert breakdown_map(stats["investigations_by_workflow_status"]) == {
        "awaiting_approval": 1,
        "completed": 1,
        "running": 2,
    }


def test_incident_detail_by_id_and_number():
    for identifier in ("showcase-inc-001", "INC-DEMO-1042"):
        response = client.get(f"/api/showcase/incidents/{identifier}")
        assert response.status_code == 200
        body = response.json()
        assert body["id"] == "showcase-inc-001"
        assert body["incident_number"] == "INC-DEMO-1042"
        assert body["service_name"] == "checkout-api"
        assert body["environment"] == "showcase"


def test_investigation_detail_and_relationships():
    response = client.get("/api/showcase/investigations/showcase-inv-001")
    assert response.status_code == 200
    body = response.json()
    assert body["investigation"]["investigation_number"] == "INV-DEMO-2101"
    assert body["investigation"]["incident_id"] == "showcase-inc-001"
    assert body["incidentNumber"] == "INC-DEMO-1042"
    assert len(body["evidence"]) == 2
    assert body["evidence"][0]["investigation_id"] == "showcase-inv-001"
    assert body["findings"]
    assert body["recommendation"]

    by_number = client.get("/api/showcase/investigations/INV-DEMO-2102")
    assert by_number.status_code == 200
    assert by_number.json()["investigation"]["incident_id"] == "showcase-inc-006"


def test_relationships_across_collections():
    incidents = {i["id"]: i for i in client.get("/api/showcase/incidents").json()}
    investigations = client.get("/api/showcase/investigations").json()
    approvals = client.get("/api/showcase/approvals").json()
    tickets = client.get("/api/showcase/tickets").json()

    for item in investigations:
        incident = incidents[item["investigation"]["incident_id"]]
        assert incident["incident_number"] == item["incidentNumber"]
    for item in approvals:
        incident = incidents[item["approval"]["incident_id"]]
        assert incident["incident_number"] == item["incidentNumber"]
        investigation = next(
            w
            for w in investigations
            if w["investigation"]["id"] == item["approval"]["investigation_id"]
        )
        assert investigation["investigation"]["investigation_number"] == item["investigationNumber"]
    for ticket in tickets:
        assert ticket["incident_id"] in incidents
        assert ticket["assignedTeam"] == ticket["assignee"]


def test_approvals_and_tickets_and_architecture():
    approvals = client.get("/api/showcase/approvals").json()
    assert [a["approval"]["id"] for a in approvals] == [
        "showcase-apr-001",
        "showcase-apr-002",
        "showcase-apr-003",
    ]
    assert all(a["rationale"] and a["recommendedAction"] for a in approvals)

    tickets = client.get("/api/showcase/tickets").json()
    assert [t["ticket_number"] for t in tickets] == [
        "SUP-DEMO-501",
        "SUP-DEMO-502",
        "SUP-DEMO-503",
        "SUP-DEMO-504",
        "SUP-DEMO-505",
    ]

    architecture = client.get("/api/showcase/architecture").json()
    assert len(architecture) == 8
    assert architecture[0]["name"] == "FastAPI"
    assert all(item["detail"] for item in architecture)


def test_unknown_ids_return_404():
    assert client.get("/api/showcase/incidents/INC-DEMO-9999").status_code == 404
    assert client.get("/api/showcase/investigations/INV-DEMO-9999").status_code == 404
    assert client.get("/api/showcase/incidents/does-not-exist").status_code == 404


def test_mutations_return_405():
    for route in READ_ROUTES:
        for method in ("post", "put", "patch", "delete"):
            response = getattr(client, method)(route)
            assert response.status_code == 405, (method, route, response.status_code)


def test_docs_disabled():
    assert client.get("/docs").status_code == 404
    assert client.get("/redoc").status_code == 404
    assert client.get("/openapi.json").status_code == 404


def test_cors_no_wildcard_and_no_credentials():
    assert "*" not in showcase_app.ALLOWED_ORIGINS
    assert showcase_app.app.user_middleware  # CORS middleware is configured
    for middleware in showcase_app.app.user_middleware:
        options = getattr(middleware, "kwargs", {})
        if options:
            assert options.get("allow_credentials") in (False, None)
            assert "*" not in options.get("allow_origins", [])


def test_cors_preflight_allows_configured_origin(monkeypatch):
    monkeypatch.setenv("SHOWCASE_ALLOWED_ORIGINS", "https://showcase.example.com")
    assert showcase_app.parse_allowed_origins("https://showcase.example.com") == [
        "https://showcase.example.com"
    ]
    assert showcase_app.parse_allowed_origins("https://a.example, https://b.example/") == [
        "https://a.example",
        "https://b.example",
    ]
    assert showcase_app.parse_allowed_origins("*") == []
    assert showcase_app.parse_allowed_origins("") == []
    assert showcase_app.parse_allowed_origins(None) == []

    # Rebuild a client whose app was configured with the allowed origin.
    import importlib

    configured = importlib.reload(showcase_app)
    try:
        configured_client = TestClient(configured.app, raise_server_exceptions=False)
        response = configured_client.options(
            "/api/showcase/incidents",
            headers={
                "Origin": "https://showcase.example.com",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert response.status_code == 200
        assert response.headers.get("access-control-allow-origin") == "https://showcase.example.com"
        assert response.headers.get("access-control-allow-credentials") is None
    finally:
        importlib.reload(showcase_app)


def test_cors_does_not_authorize_unlisted_origin():
    response = client.options(
        "/api/showcase/incidents",
        headers={
            "Origin": "https://unlisted.example.com",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert response.headers.get("access-control-allow-origin") != "https://unlisted.example.com"
    assert response.headers.get("access-control-allow-origin") != "*"

    response = client.get(
        "/api/showcase/incidents",
        headers={"Origin": "https://unlisted.example.com"},
    )
    assert response.status_code == 200  # data is public; CORS grants no browser access
    assert response.headers.get("access-control-allow-origin") != "*"


def test_fixture_file_matches_served_data():
    fixture_path = Path(__file__).resolve().parents[1] / "fixtures" / "showcase.json"
    fixtures = json.loads(fixture_path.read_text(encoding="utf-8"))
    assert client.get("/api/showcase/incidents").json() == fixtures["incidents"]
    assert client.get("/api/showcase/investigations").json() == fixtures["investigations"]
    assert client.get("/api/showcase/approvals").json() == fixtures["approvals"]
    assert client.get("/api/showcase/tickets").json() == fixtures["tickets"]
    assert client.get("/api/showcase/architecture").json() == fixtures["architecture"]
    assert fixtures["warning"] == "SHOWCASE ENVIRONMENT — SYNTHETIC DATA — READ ONLY"


def test_no_mutation_endpoints_registered():
    methods = set()
    for route in showcase_app.app.routes:
        methods.update(getattr(route, "methods", set()) or set())
    assert methods.isdisjoint({"POST", "PUT", "PATCH", "DELETE"})
    assert "GET" in methods
