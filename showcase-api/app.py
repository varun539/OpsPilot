"""Isolated, read-only OpsPilot showcase API.

This is a standalone FastAPI application that serves the same entirely
fictional fixtures as the Phase 1 frontend showcase
(`frontend/src/lib/showcase/data.ts`). It has no database, no authentication,
no AI runtime and no connection to the real OpsPilot backend: every response
is loaded from `fixtures/showcase.json` at startup and is safe for public
disclosure.

Security boundary: only GET routes are registered, so any POST/PUT/PATCH/
DELETE against them is rejected by FastAPI with HTTP 405. API documentation
routes (`/docs`, `/redoc`, `/openapi.json`) are disabled. CORS origins come
exclusively from the `SHOWCASE_ALLOWED_ORIGINS` environment variable (a
comma-separated list of exact origins); no origin is allowed implicitly,
wildcards are ignored, and credentials are never enabled. CORS is a browser
access policy only -- it is not authentication or authorization.
"""

from __future__ import annotations

import json
import os
from collections import Counter
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

FIXTURES_PATH = Path(__file__).resolve().parent / "fixtures" / "showcase.json"

with FIXTURES_PATH.open(encoding="utf-8") as fixture_file:
    FIXTURES: dict[str, Any] = json.load(fixture_file)

INCIDENTS: list[dict[str, Any]] = FIXTURES["incidents"]
INVESTIGATIONS: list[dict[str, Any]] = FIXTURES["investigations"]
APPROVALS: list[dict[str, Any]] = FIXTURES["approvals"]
TICKETS: list[dict[str, Any]] = FIXTURES["tickets"]
ARCHITECTURE: list[dict[str, Any]] = FIXTURES["architecture"]
WARNING: str = FIXTURES.get("warning", "SHOWCASE ENVIRONMENT — SYNTHETIC DATA — READ ONLY")


def parse_allowed_origins(raw: str | None) -> list[str]:
    """Parse SHOWCASE_ALLOWED_ORIGINS into exact origins, dropping wildcards."""
    if not raw:
        return []
    origins = [origin.strip().rstrip("/") for origin in raw.split(",")]
    # Wildcard origins are deliberately never honoured: this service must
    # only be readable cross-origin from explicitly listed origins.
    return [origin for origin in origins if origin and origin != "*"]


ALLOWED_ORIGINS = parse_allowed_origins(os.environ.get("SHOWCASE_ALLOWED_ORIGINS"))


class BreakdownItem(BaseModel):
    name: str
    count: int


class DashboardStats(BaseModel):
    total_incidents: int
    open_incidents: int
    investigating_incidents: int
    awaiting_approval_incidents: int
    resolved_incidents: int
    total_tickets: int
    open_tickets: int
    total_investigations: int
    pending_approvals: int
    completed_investigations: int
    failed_investigations: int
    incidents_by_severity: list[BreakdownItem]
    incidents_by_status: list[BreakdownItem]
    investigations_by_workflow_status: list[BreakdownItem]


class Evidence(BaseModel):
    id: str
    investigation_id: str
    evidence_type: str
    source: str | None = None
    content: str | None = None
    metadata: dict[str, Any] = {}
    created_at: str


class RecommendedAction(BaseModel):
    description: str
    rationale: str | None = None
    risk_level: str | None = None
    requires_human_review: bool | None = None


class InvestigationReport(BaseModel):
    summary: str | None = None
    recommended_actions: list[RecommendedAction] = []


class Investigation(BaseModel):
    id: str
    incident_id: str
    investigation_number: str
    status: str
    summary: str | None = None
    suspected_root_cause: str | None = None
    report: InvestigationReport | None = None
    thread_id: str | None = None
    workflow_status: str | None = None
    last_error: str | None = None
    planner_used: bool | None = None
    planner_status: str | None = None
    planner_error: str | None = None
    started_at: str | None = None
    completed_at: str | None = None
    created_at: str
    updated_at: str


class ShowcaseInvestigation(BaseModel):
    investigation: Investigation
    incidentNumber: str
    findings: list[str]
    recommendation: str
    evidence: list[Evidence]


class Approval(BaseModel):
    id: str
    incident_id: str
    investigation_id: str
    approval_type: str
    status: str
    requested_at: str
    decided_at: str | None = None
    decided_by: str | None = None
    decision_reason: str | None = None
    created_at: str


class ShowcaseApproval(BaseModel):
    approval: Approval
    incidentNumber: str
    investigationNumber: str
    rationale: str
    recommendedAction: str


class Incident(BaseModel):
    id: str
    incident_number: str
    title: str
    description: str | None = None
    severity: str
    priority: str
    status: str
    source: str
    environment: str
    service_name: str
    created_at: str
    updated_at: str
    resolved_at: str | None = None


class Ticket(BaseModel):
    id: str
    ticket_number: str
    incident_id: str | None = None
    title: str
    description: str | None = None
    priority: str
    status: str
    assignee: str | None = None
    assignedTeam: str | None = None
    created_at: str
    updated_at: str
    closed_at: str | None = None


class ArchitectureItem(BaseModel):
    name: str
    detail: str


def _breakdown(items: list[Any], key: Any) -> list[BreakdownItem]:
    counts = Counter(key(item) for item in items)
    ordered = sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))
    return [BreakdownItem(name=name, count=count) for name, count in ordered]


def build_dashboard_stats() -> DashboardStats:
    """Derive KPIs from the fixtures using the same rules as the frontend/backend."""
    investigations = [item["investigation"] for item in INVESTIGATIONS]
    return DashboardStats(
        total_incidents=len(INCIDENTS),
        open_incidents=sum(1 for item in INCIDENTS if item["status"] == "open"),
        investigating_incidents=sum(1 for item in INCIDENTS if item["status"] == "investigating"),
        awaiting_approval_incidents=sum(
            1 for item in INCIDENTS if item["status"] == "awaiting_approval"
        ),
        resolved_incidents=sum(1 for item in INCIDENTS if item["status"] == "resolved"),
        total_tickets=len(TICKETS),
        open_tickets=sum(
            1 for item in TICKETS if item["status"] in {"open", "in_progress", "blocked"}
        ),
        total_investigations=len(INVESTIGATIONS),
        pending_approvals=sum(1 for item in APPROVALS if item["approval"]["status"] == "pending"),
        completed_investigations=sum(
            1 for item in investigations if item.get("workflow_status") == "completed"
        ),
        failed_investigations=sum(
            1
            for item in investigations
            if item.get("workflow_status") in {"failed", "resume_failed"}
        ),
        incidents_by_severity=_breakdown(INCIDENTS, lambda item: item["severity"]),
        incidents_by_status=_breakdown(INCIDENTS, lambda item: item["status"]),
        investigations_by_workflow_status=_breakdown(
            investigations, lambda item: item.get("workflow_status") or "unknown"
        ),
    )


def _find_incident(identifier: str) -> dict[str, Any] | None:
    return next(
        (
            item
            for item in INCIDENTS
            if item["id"] == identifier or item["incident_number"] == identifier
        ),
        None,
    )


def _find_investigation(identifier: str) -> dict[str, Any] | None:
    return next(
        (
            item
            for item in INVESTIGATIONS
            if item["investigation"]["id"] == identifier
            or item["investigation"]["investigation_number"] == identifier
        ),
        None,
    )


app = FastAPI(
    title="OpsPilot Showcase API",
    description="Public, read-only API serving fictional OpsPilot showcase data.",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET"],
    allow_headers=["Accept", "Content-Type"],
)


@app.get("/health")
def health() -> dict[str, Any]:
    return {"status": "ok", "environment": "showcase", "synthetic": True, "warning": WARNING}


@app.get("/api/showcase/dashboard", response_model=DashboardStats)
def dashboard() -> DashboardStats:
    return build_dashboard_stats()


@app.get("/api/showcase/incidents", response_model=list[Incident])
def list_incidents() -> list[dict[str, Any]]:
    return INCIDENTS


@app.get("/api/showcase/incidents/{incident_id}", response_model=Incident)
def get_incident(incident_id: str) -> dict[str, Any]:
    incident = _find_incident(incident_id)
    if incident is None:
        raise HTTPException(status_code=404, detail="Incident not found")
    return incident


@app.get("/api/showcase/investigations", response_model=list[ShowcaseInvestigation])
def list_investigations() -> list[dict[str, Any]]:
    return INVESTIGATIONS


@app.get("/api/showcase/investigations/{investigation_id}", response_model=ShowcaseInvestigation)
def get_investigation(investigation_id: str) -> dict[str, Any]:
    investigation = _find_investigation(investigation_id)
    if investigation is None:
        raise HTTPException(status_code=404, detail="Investigation not found")
    return investigation


@app.get("/api/showcase/approvals", response_model=list[ShowcaseApproval])
def list_approvals() -> list[dict[str, Any]]:
    return APPROVALS


@app.get("/api/showcase/tickets", response_model=list[Ticket])
def list_tickets() -> list[dict[str, Any]]:
    return TICKETS


@app.get("/api/showcase/architecture", response_model=list[ArchitectureItem])
def get_architecture() -> list[dict[str, Any]]:
    return ARCHITECTURE
