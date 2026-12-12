"""Service layer for OpsPilot incident management."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from backend.app.auth.models import TenantContext
from backend.app.incidents.database import ApplicationDatabase
from backend.app.incidents.exceptions import (
    ApprovalNotFoundError,
    IncidentNotFoundError,
    InvalidInputError,
    InvalidStateTransitionError,
    InvestigationNotFoundError,
    MissingTenantContextError,
    TicketNotFoundError,
)
from backend.app.incidents.execution_events import (
    EVENT_TYPES,
    STAGES,
    STATUSES,
    sanitize_event_metadata,
)
from backend.app.incidents.models import (
    ALLOWED_PRIORITIES,
    ALLOWED_SEVERITIES,
    INCIDENT_TRANSITIONS,
    TICKET_TRANSITIONS,
    ApprovalStatus,
    IncidentStatus,
    InvestigationStatus,
    TicketStatus,
)
from backend.app.incidents.persistence import require_tenant_id
from backend.app.incidents.repository import IncidentRepository
from backend.app.incidents.schemas import (
    ApprovalCreate,
    EvidenceCreate,
    IncidentCreate,
    IncidentUpdate,
    ResolutionCreate,
    TicketCreate,
    TicketUpdate,
)

ACTIVE_WORKFLOW_STATUSES = {
    "created",
    "running",
    "awaiting_approval",
    "resuming",
}
WORKFLOW_STATUSES = {
    "created",
    "running",
    "awaiting_approval",
    "resuming",
    "completed",
    "failed",
    "resume_failed",
    "rejected",
}

_OPEN_TICKET_STATUSES = (
    TicketStatus.open.value,
    TicketStatus.in_progress.value,
    TicketStatus.blocked.value,
)


def _breakdown_items(values: dict[str, int]) -> list[dict[str, Any]]:
    """Shape one tenant-scoped grouping into the dashboard breakdown list."""
    return [
        {"name": name, "count": count}
        for name, count in sorted(values.items(), key=lambda item: item[1], reverse=True)
    ]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _as_dict(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if isinstance(value, dict):
        return dict(value)
    raise InvalidInputError("expected a mapping or schema object")


def _serialize_report(report: Any) -> Any:
    if report is None:
        return None
    if hasattr(report, "report") and hasattr(report, "model_dump"):
        # RAGResponse-like object: normalize to its JSON envelope so the same
        # report/provenance merge rules apply.
        return _serialize_report(report.model_dump(mode="json"))
    if hasattr(report, "model_dump"):
        return report.model_dump(mode="json")
    if isinstance(report, dict):
        nested = report.get("report")
        if isinstance(nested, dict):
            # Persist the structured investigation report plus source/provenance
            # metadata. Retrieved evidence chunks are stored separately.
            merged = dict(nested)
            for key in (
                "question",
                "source_references",
                "retrieval_metadata",
                "provider",
                "model",
                "usage",
                "generation_status",
                "valid",
                "citation_valid",
                "validation_errors",
            ):
                if key in report and key not in merged:
                    merged[key] = report[key]
            return merged
        return dict(report)
    if isinstance(report, (list, str, int, float, bool)):
        return report
    raise InvalidInputError("report is not serializable")


class IncidentService:
    """Business operations for incidents, tickets, investigations, and history."""

    def __init__(
        self,
        repository: IncidentRepository | None = None,
        database: ApplicationDatabase | None = None,
        db_path: str | None = None,
    ) -> None:
        if repository is not None:
            self.repository = repository
        else:
            if database is None:
                database = ApplicationDatabase(db_path)
            database.initialize()
            self.repository = IncidentRepository(database)
        self.database = getattr(self.repository, "db", None)

    @staticmethod
    def _scope(tenant: Any) -> str:
        """Return the validated tenant ID for one operation.

        Tenant identity is passed per call. It is never stored on the service
        instance and never derived from a payload, a parent record or model
        state. A missing or invalid context fails before any repository call.
        """
        if not isinstance(tenant, TenantContext):
            raise MissingTenantContextError("tenant context is required")
        return require_tenant_id(tenant.tenant_id)

    def _owned_investigation(self, investigation_id: str, tenant_id: str) -> Any:
        """Load a tenant-owned investigation, failing closed otherwise.

        The tenant predicate lives in the repository query, so a foreign record
        is never fetched. Foreign and missing IDs raise the same error.
        """
        investigation = self.repository.get_investigation(
            investigation_id, tenant_id=tenant_id
        )
        if investigation is None:
            raise InvestigationNotFoundError(
                f"investigation not found: {investigation_id}"
            )
        return investigation

    # Incidents

    def create_incident(
        self, data: Any = None, *, tenant: TenantContext, **kwargs: Any
    ) -> Any:
        """Create an incident owned by the tenant carried on ``tenant``.

        Tenant identity comes only from the verified context passed per call;
        it is never stored on the shared service instance and never read from
        the payload.
        """
        if not isinstance(tenant, TenantContext):
            raise MissingTenantContextError("tenant context is required")
        tenant_id = require_tenant_id(tenant.tenant_id)
        if isinstance(data, str):
            data = {"title": data, **kwargs}
        payload = _as_dict(data) if data is not None else {}
        payload.update(kwargs)
        # A client-supplied tenant value is not tenant authority; drop it so the
        # schema never sees it and only the verified context is used.
        payload.pop("tenant_id", None)
        if "title" not in payload:
            raise InvalidInputError("title is required")
        payload.setdefault("severity", "medium")
        payload.setdefault("priority", "medium")
        payload.setdefault("status", "open")
        if payload["severity"] not in ALLOWED_SEVERITIES:
            raise InvalidInputError("invalid severity")
        if payload["priority"] not in ALLOWED_PRIORITIES:
            raise InvalidInputError("invalid priority")
        if payload["status"] not in {s.value for s in IncidentStatus}:
            raise InvalidInputError("invalid incident status")
        validated = IncidentCreate(**payload)
        return self.repository.create_incident(
            validated.model_dump(), tenant_id=tenant_id
        )

    def get_incident(self, incident_id: str, *, tenant: TenantContext) -> Any:
        tenant_id = self._scope(tenant)
        incident = self.repository.get_incident(incident_id, tenant_id=tenant_id)
        if incident is None:
            raise IncidentNotFoundError(f"incident not found: {incident_id}")
        return incident

    def get_incident_by_number(
        self, incident_number: str, *, tenant: TenantContext
    ) -> Any:
        tenant_id = self._scope(tenant)
        incident = self.repository.get_incident_by_number(
            incident_number, tenant_id=tenant_id
        )
        if incident is None:
            raise IncidentNotFoundError(f"incident not found: {incident_number}")
        return incident

    def list_incidents(
        self,
        *,
        tenant: TenantContext,
        limit: int = 50,
        offset: int = 0,
        status: str | None = None,
        severity: str | None = None,
    ) -> list[Any]:
        tenant_id = self._scope(tenant)
        if status is not None and status not in {s.value for s in IncidentStatus}:
            raise InvalidInputError("invalid incident status")
        if severity is not None and severity not in ALLOWED_SEVERITIES:
            raise InvalidInputError("invalid severity")
        return self.repository.list_incidents(
            tenant_id=tenant_id,
            limit=limit,
            offset=offset,
            status=status,
            severity=severity,
        )

    def count_incidents(
        self,
        *,
        tenant: TenantContext,
        status: str | None = None,
        severity: str | None = None,
    ) -> int:
        tenant_id = self._scope(tenant)
        return self.repository.count_incidents(
            tenant_id=tenant_id, status=status, severity=severity
        )

    def delete_incident(self, incident_id: str, *, tenant: TenantContext) -> bool:
        """Delete a tenant-owned incident; foreign and missing IDs are equal."""
        tenant_id = self._scope(tenant)
        deleted = self.repository.delete_incident(incident_id, tenant_id=tenant_id)
        if not deleted:
            raise IncidentNotFoundError(f"incident not found: {incident_id}")
        return True

    def update_incident(
        self,
        incident_id: str,
        data: Any = None,
        *,
        tenant: TenantContext,
        **kwargs: Any,
    ) -> Any:
        if not isinstance(tenant, TenantContext):
            raise MissingTenantContextError("tenant context is required")
        tenant_id = require_tenant_id(tenant.tenant_id)
        payload = _as_dict(data) if data is not None else {}
        payload.update(kwargs)
        self.get_incident(incident_id, tenant=tenant)
        if "status" in payload:
            self.transition_incident(
                incident_id, payload.pop("status"), tenant=tenant
            )
        if (
            "severity" in payload
            and payload["severity"] is not None
            and payload["severity"] not in ALLOWED_SEVERITIES
        ):
            raise InvalidInputError("invalid severity")
        if (
            "priority" in payload
            and payload["priority"] is not None
            and payload["priority"] not in ALLOWED_PRIORITIES
        ):
            raise InvalidInputError("invalid priority")
        validated = IncidentUpdate(**payload)
        changes = {k: v for k, v in validated.model_dump().items() if v is not None}
        # Preserve explicit null updates for description? Keep not-null semantics.
        for key in ("description", "source", "environment", "service_name"):
            if key in payload and payload[key] is None:
                changes[key] = None
        updated = self.repository.update_incident(
            incident_id, changes, tenant_id=tenant_id
        )
        if updated is None:
            raise IncidentNotFoundError(f"incident not found: {incident_id}")
        return updated

    def transition_incident(
        self,
        incident_id: str,
        new_status: str,
        reason: str | None = None,
        *,
        tenant: TenantContext,
    ) -> Any:
        if not isinstance(tenant, TenantContext):
            raise MissingTenantContextError("tenant context is required")
        tenant_id = require_tenant_id(tenant.tenant_id)
        if new_status not in {s.value for s in IncidentStatus}:
            raise InvalidInputError("invalid incident status")
        incident = self.get_incident(incident_id, tenant=tenant)
        current = incident.status
        if new_status == current:
            return incident
        if new_status not in INCIDENT_TRANSITIONS.get(current, set()):
            raise InvalidStateTransitionError(
                f"cannot transition incident from {current} to {new_status}"
            )
        changes: dict[str, Any] = {"status": new_status}
        if new_status == IncidentStatus.resolved.value:
            changes["resolved_at"] = _now()
        if new_status == IncidentStatus.reopened.value:
            changes["resolved_at"] = None
        updated = self.repository.update_incident(
            incident_id, changes, tenant_id=tenant_id
        )
        if updated is None:
            raise IncidentNotFoundError(f"incident not found: {incident_id}")
        return updated

    def reopen_incident(
        self, incident_id: str, reason: str | None = None, *, tenant: TenantContext
    ) -> Any:
        return self.transition_incident(
            incident_id, IncidentStatus.reopened.value, reason, tenant=tenant
        )

    def resolve_incident(
        self,
        incident_id: str,
        resolution_summary: str,
        *,
        tenant: Any = None,
        resolved_by: str | None = None,
        investigation_id: str | None = None,
        resolution_details: str | None = None,
    ) -> Any:
        if not isinstance(tenant, TenantContext):
            raise MissingTenantContextError("tenant context is required")
        incident = self.get_incident(incident_id, tenant=tenant)
        if incident.status != IncidentStatus.resolved.value:
            self.transition_incident(
                incident_id, IncidentStatus.resolved.value, tenant=tenant
            )
        resolution = self.record_resolution(
            incident_id=incident_id,
            resolution_summary=resolution_summary,
            tenant=tenant,
            resolved_by=resolved_by,
            investigation_id=investigation_id,
            resolution_details=resolution_details,
        )
        return resolution

    def get_incident_history(
        self, incident_id: str, *, tenant: TenantContext
    ) -> dict[str, Any]:
        incident = self.get_incident(incident_id, tenant=tenant)
        return {
            "incident": incident,
            "tickets": self.list_tickets(incident_id, tenant=tenant),
            "investigations": self.list_investigations(incident_id, tenant=tenant),
            "approvals": self.list_approvals(incident_id=incident_id, tenant=tenant),
            "resolutions": self.list_resolutions(incident_id, tenant=tenant),
            "events": self.list_incident_events(incident_id, tenant=tenant),
        }

    # Tickets

    def create_ticket(
        self, data: Any = None, *, tenant: Any = None, **kwargs: Any
    ) -> Any:
        if not isinstance(tenant, TenantContext):
            raise MissingTenantContextError("tenant context is required")
        tenant_id = require_tenant_id(tenant.tenant_id)
        if isinstance(data, str):
            data = {"title": data, **kwargs}
        payload = _as_dict(data) if data is not None else {}
        payload.update(kwargs)
        payload.pop("tenant_id", None)
        if "incident_id" not in payload:
            raise InvalidInputError("incident_id is required")
        if "title" not in payload:
            raise InvalidInputError("title is required")
        self.get_incident(payload["incident_id"], tenant=tenant)
        validated = TicketCreate(**payload)
        return self.repository.create_ticket(validated.model_dump(), tenant_id=tenant_id)

    def get_ticket(self, ticket_id: str, *, tenant: TenantContext) -> Any:
        tenant_id = self._scope(tenant)
        ticket = self.repository.get_ticket(ticket_id, tenant_id=tenant_id)
        if ticket is None:
            raise TicketNotFoundError(f"ticket not found: {ticket_id}")
        return ticket

    def list_tickets(self, incident_id: str, *, tenant: TenantContext) -> list[Any]:
        tenant_id = self._scope(tenant)
        self.get_incident(incident_id, tenant=tenant)
        return self.repository.list_tickets(incident_id, tenant_id=tenant_id)

    def list_all_tickets(
        self,
        *,
        tenant: TenantContext,
        limit: int = 50,
        offset: int = 0,
        status: str | None = None,
        priority: str | None = None,
    ) -> list[Any]:
        tenant_id = self._scope(tenant)
        if status is not None and status not in {s.value for s in TicketStatus}:
            raise InvalidInputError("invalid ticket status")
        if priority is not None and priority not in ALLOWED_PRIORITIES:
            raise InvalidInputError("invalid priority")
        return self.repository.list_all_tickets(
            tenant_id=tenant_id,
            limit=limit,
            offset=offset,
            status=status,
            priority=priority,
        )

    def count_tickets(
        self,
        *,
        tenant: TenantContext,
        status: str | None = None,
        priority: str | None = None,
    ) -> int:
        tenant_id = self._scope(tenant)
        return self.repository.count_tickets(
            tenant_id=tenant_id, status=status, priority=priority
        )

    def update_ticket(
        self,
        ticket_id: str,
        data: Any = None,
        *,
        tenant: TenantContext,
        **kwargs: Any,
    ) -> Any:
        tenant_id = self._scope(tenant)
        payload = _as_dict(data) if data is not None else {}
        payload.update(kwargs)
        ticket = self.get_ticket(ticket_id, tenant=tenant)
        if "status" in payload:
            new_status = payload.pop("status")
            if new_status != ticket.status:
                if new_status not in {s.value for s in TicketStatus}:
                    raise InvalidInputError("invalid ticket status")
                if new_status not in TICKET_TRANSITIONS.get(ticket.status, set()):
                    raise InvalidStateTransitionError(
                        f"cannot transition ticket from {ticket.status} to {new_status}"
                    )
            payload["status"] = new_status
            if new_status in {TicketStatus.resolved.value, TicketStatus.closed.value}:
                payload.setdefault("closed_at", _now())
        if (
            "priority" in payload
            and payload["priority"] is not None
            and payload["priority"] not in ALLOWED_PRIORITIES
        ):
            raise InvalidInputError("invalid priority")
        validated = TicketUpdate(**payload)
        changes = {k: v for k, v in validated.model_dump().items() if v is not None}
        for key in ("description", "assignee"):
            if key in payload and payload[key] is None:
                changes[key] = None
        if "status" in payload and payload.get("status") in {
            TicketStatus.resolved.value,
            TicketStatus.closed.value,
        }:
            changes.setdefault("closed_at", _now())
        updated = self.repository.update_ticket(
            ticket_id, changes, tenant_id=tenant_id
        )
        if updated is None:
            raise TicketNotFoundError(f"ticket not found: {ticket_id}")
        return updated

    def close_ticket(self, ticket_id: str, *, tenant: TenantContext) -> Any:
        return self.update_ticket(
            ticket_id, status=TicketStatus.closed.value, tenant=tenant
        )

    # Investigations

    def create_investigation(
        self, data: Any = None, *, tenant: Any = None, **kwargs: Any
    ) -> Any:
        if not isinstance(tenant, TenantContext):
            raise MissingTenantContextError("tenant context is required")
        tenant_id = require_tenant_id(tenant.tenant_id)
        payload = _as_dict(data) if data is not None else {}
        payload.update(kwargs)
        payload.pop("tenant_id", None)
        if "incident_id" not in payload:
            raise InvalidInputError("incident_id is required")
        self.get_incident(payload["incident_id"], tenant=tenant)
        payload.setdefault("status", InvestigationStatus.started.value)
        if payload["status"] not in {s.value for s in InvestigationStatus}:
            raise InvalidInputError("invalid investigation status")
        validated = None
        from backend.app.incidents.schemas import InvestigationCreate

        validated = InvestigationCreate(**payload)
        return self.repository.create_investigation(validated.model_dump(), tenant_id=tenant_id)

    def get_investigation(
        self, investigation_id: str, *, tenant: TenantContext
    ) -> Any:
        """Return a tenant-owned investigation, or raise the same not-found."""
        tenant_id = self._scope(tenant)
        return self._owned_investigation(investigation_id, tenant_id)

    # Backwards-compatible name for callers written against the interim guard.
    get_investigation_for_tenant = get_investigation

    def list_investigations(
        self, incident_id: str, *, tenant: TenantContext
    ) -> list[Any]:
        tenant_id = self._scope(tenant)
        self.get_incident(incident_id, tenant=tenant)
        return self.repository.list_investigations(incident_id, tenant_id=tenant_id)

    def list_all_investigations(
        self,
        *,
        tenant: TenantContext,
        limit: int = 50,
        offset: int = 0,
        status: str | None = None,
        workflow_status: str | None = None,
        incident_id: str | None = None,
    ) -> list[Any]:
        tenant_id = self._scope(tenant)
        if status is not None and status not in {s.value for s in InvestigationStatus}:
            raise InvalidInputError("invalid investigation status")
        if workflow_status is not None and workflow_status not in WORKFLOW_STATUSES:
            raise InvalidInputError("invalid workflow status")
        if incident_id is not None:
            self.get_incident(incident_id, tenant=tenant)
        return self.repository.list_all_investigations(
            tenant_id=tenant_id,
            limit=limit,
            offset=offset,
            status=status,
            workflow_status=workflow_status,
            incident_id=incident_id,
        )

    def count_investigations(
        self,
        *,
        tenant: TenantContext,
        status: str | None = None,
        workflow_status: str | None = None,
    ) -> int:
        tenant_id = self._scope(tenant)
        return self.repository.count_investigations(
            tenant_id=tenant_id, status=status, workflow_status=workflow_status
        )

    def incident_breakdown(
        self, field: str, *, tenant: TenantContext
    ) -> dict[str, int]:
        tenant_id = self._scope(tenant)
        return self.repository.group_incidents_by(field, tenant_id=tenant_id)

    def investigation_breakdown(
        self, field: str, *, tenant: TenantContext
    ) -> dict[str, int]:
        tenant_id = self._scope(tenant)
        return self.repository.group_investigations_by(field, tenant_id=tenant_id)

    def dashboard_stats(self, *, tenant: TenantContext) -> dict[str, Any]:
        """Return every dashboard KPI for the authenticated tenant.

        Each value is produced by a tenant-scoped service call, which in turn
        filters on ``tenant_id`` in SQL before aggregating. Nothing is derived
        from a request payload, a shared service attribute or another tenant's
        records, so the returned shape is identical for every tenant while the
        values are tenant-local.
        """
        incidents_by_status = self.incident_breakdown("status", tenant=tenant)
        incidents_by_severity = self.incident_breakdown("severity", tenant=tenant)
        investigations_by_status = self.investigation_breakdown("status", tenant=tenant)
        investigations_by_workflow = self.investigation_breakdown(
            "workflow_status", tenant=tenant
        )
        return {
            "total_incidents": sum(incidents_by_status.values()),
            "open_incidents": incidents_by_status.get("open", 0),
            "investigating_incidents": incidents_by_status.get("investigating", 0),
            "awaiting_approval_incidents": incidents_by_status.get(
                "awaiting_approval", 0
            ),
            "resolved_incidents": incidents_by_status.get("resolved", 0),
            "total_tickets": self.count_tickets(tenant=tenant),
            "open_tickets": sum(
                self.count_tickets(status=status, tenant=tenant)
                for status in _OPEN_TICKET_STATUSES
            ),
            "total_investigations": sum(investigations_by_status.values()),
            "pending_approvals": self.count_approvals(
                status=ApprovalStatus.pending.value, tenant=tenant
            ),
            "completed_investigations": investigations_by_workflow.get("completed", 0),
            "failed_investigations": (
                investigations_by_workflow.get("failed", 0)
                + investigations_by_workflow.get("resume_failed", 0)
            ),
            "incidents_by_severity": _breakdown_items(incidents_by_severity),
            "incidents_by_status": _breakdown_items(incidents_by_status),
            "investigations_by_workflow_status": _breakdown_items(
                investigations_by_workflow
            ),
        }

    def update_investigation_status(
        self, investigation_id: str, status: str, *, tenant: Any = None
    ) -> Any:
        if not isinstance(tenant, TenantContext):
            raise MissingTenantContextError("tenant context is required")
        tenant_id = require_tenant_id(tenant.tenant_id)
        if status not in {s.value for s in InvestigationStatus}:
            raise InvalidInputError("invalid investigation status")
        self.get_investigation(investigation_id, tenant=tenant)
        changes = {"status": status}
        if status in {InvestigationStatus.completed.value, InvestigationStatus.failed.value}:
            changes["completed_at"] = _now()
        updated = self.repository.update_investigation(
            investigation_id, changes, tenant_id=tenant_id
        )
        if updated is None:
            raise InvestigationNotFoundError(f"investigation not found: {investigation_id}")
        return updated

    def update_investigation(
        self, investigation_id: str, data: Any = None, *, tenant: Any = None, **kwargs: Any
    ) -> Any:
        if not isinstance(tenant, TenantContext):
            raise MissingTenantContextError("tenant context is required")
        tenant_id = require_tenant_id(tenant.tenant_id)
        payload = _as_dict(data) if data is not None else {}
        payload.update(kwargs)
        self.get_investigation(investigation_id, tenant=tenant)
        if "status" in payload and payload["status"] is not None:
            if payload["status"] not in {s.value for s in InvestigationStatus}:
                raise InvalidInputError("invalid investigation status")
        if "workflow_status" in payload and payload["workflow_status"] is not None:
            if payload["workflow_status"] not in WORKFLOW_STATUSES:
                raise InvalidInputError("invalid workflow status")
        if "report" in payload and payload["report"] is not None:
            payload["report"] = _serialize_report(payload["report"])
            if "summary" not in payload and isinstance(payload["report"], dict):
                payload.setdefault("summary", payload["report"].get("summary"))
        updated = self.repository.update_investigation(
            investigation_id, payload, tenant_id=tenant_id
        )
        if updated is None:
            raise InvestigationNotFoundError(f"investigation not found: {investigation_id}")
        return updated

    def has_active_investigation(
        self, incident_id: str, *, tenant: TenantContext
    ) -> Any:
        tenant_id = self._scope(tenant)
        self.get_incident(incident_id, tenant=tenant)
        for investigation in self.repository.list_investigations(
            incident_id, tenant_id=tenant_id
        ):
            if investigation.workflow_status in ACTIVE_WORKFLOW_STATUSES:
                return investigation
            if investigation.workflow_status is None and investigation.status in {
                InvestigationStatus.started.value,
                InvestigationStatus.running.value,
            }:
                return investigation
        return None

    def persist_pending_report(
        self,
        investigation_id: str,
        report: Any,
        *,
        tenant: Any = None,
        summary: str | None = None,
        suspected_root_cause: str | None = None,
        status: str | None = None,
    ) -> Any:
        if not isinstance(tenant, TenantContext):
            raise MissingTenantContextError("tenant context is required")
        tenant_id = require_tenant_id(tenant.tenant_id)
        self.get_investigation(investigation_id, tenant=tenant)
        serialized = _serialize_report(report)
        if summary is None and isinstance(serialized, dict):
            summary = serialized.get("summary")
        if suspected_root_cause is None and isinstance(serialized, dict):
            hypotheses = serialized.get("root_cause_hypotheses") or []
            if hypotheses and isinstance(hypotheses[0], dict):
                suspected_root_cause = hypotheses[0].get("title")
        changes: dict[str, Any] = {"report": serialized}
        if summary is not None:
            changes["summary"] = summary
        if suspected_root_cause is not None:
            changes["suspected_root_cause"] = suspected_root_cause
        if status is not None:
            changes["status"] = status
        updated = self.repository.update_investigation(
            investigation_id, changes, tenant_id=tenant_id
        )
        if updated is None:
            raise InvestigationNotFoundError(f"investigation not found: {investigation_id}")
        return updated

    def persist_investigation_report(
        self,
        investigation_id: str,
        report: Any,
        *,
        tenant: Any = None,
        summary: str | None = None,
        suspected_root_cause: str | None = None,
    ) -> Any:
        if not isinstance(tenant, TenantContext):
            raise MissingTenantContextError("tenant context is required")
        tenant_id = require_tenant_id(tenant.tenant_id)
        self.get_investigation(investigation_id, tenant=tenant)
        serialized = _serialize_report(report)
        if summary is None and isinstance(serialized, dict):
            summary = serialized.get("summary")
        if suspected_root_cause is None and isinstance(serialized, dict):
            hypotheses = serialized.get("root_cause_hypotheses") or []
            if hypotheses and isinstance(hypotheses[0], dict):
                suspected_root_cause = hypotheses[0].get("title")
        changes = {
            "report": serialized,
            "status": InvestigationStatus.completed.value,
            "completed_at": _now(),
        }
        if summary is not None:
            changes["summary"] = summary
        if suspected_root_cause is not None:
            changes["suspected_root_cause"] = suspected_root_cause
        updated = self.repository.update_investigation(
            investigation_id, changes, tenant_id=tenant_id
        )
        if updated is None:
            raise InvestigationNotFoundError(f"investigation not found: {investigation_id}")
        return updated

    persist_report = persist_investigation_report

    def store_evidence(
        self,
        investigation_id: str,
        evidence_type: str,
        *,
        tenant: Any = None,
        source: str | None = None,
        content: Any = None,
        metadata: dict[str, Any] | None = None,
    ) -> Any:
        if not isinstance(tenant, TenantContext):
            raise MissingTenantContextError("tenant context is required")
        tenant_id = require_tenant_id(tenant.tenant_id)
        self.get_investigation(investigation_id, tenant=tenant)

        validated = EvidenceCreate(
            investigation_id=investigation_id,
            evidence_type=evidence_type,
            source=source,
            content=content,
            metadata=metadata or {},
        )
        return self.repository.create_evidence(validated.model_dump(), tenant_id=tenant_id)

    def list_evidence(
        self, investigation_id: str, *, tenant: TenantContext
    ) -> list[Any]:
        tenant_id = self._scope(tenant)
        self._owned_investigation(investigation_id, tenant_id)
        return self.repository.list_evidence(investigation_id, tenant_id=tenant_id)

    # Investigation execution events

    def record_execution_event(
        self,
        investigation_id: str,
        *,
        tenant: TenantContext,
        event_type: str,
        stage: str,
        status: str,
        duration_ms: int | None = None,
        summary: str | None = None,
        metadata: dict[str, Any] | None = None,
        evidence_ids: list[str] | None = None,
        dedupe_key: str | None = None,
    ) -> Any:
        """Persist one factual execution event for a tenant-owned investigation."""
        tenant_id = self._scope(tenant)
        investigation = self._owned_investigation(investigation_id, tenant_id)
        if not isinstance(event_type, str) or event_type.strip() not in EVENT_TYPES:
            raise InvalidInputError("invalid execution event type")
        if stage not in STAGES:
            raise InvalidInputError("invalid execution stage")
        if status not in STATUSES:
            raise InvalidInputError("invalid execution status")
        if duration_ms is not None and (not isinstance(duration_ms, int) or duration_ms < 0):
            raise InvalidInputError("invalid execution duration")
        clean_summary = None
        if summary:
            clean_summary = " ".join(str(summary).split())[:500]
        clean_evidence_ids = [
            str(item)[:200] for item in (evidence_ids or []) if str(item).strip()
        ][:50]
        return self.repository.create_execution_event(
            investigation_id=investigation_id,
            incident_id=investigation.incident_id,
            tenant_id=tenant_id,
            event_type=event_type.strip()[:80],
            stage=stage,
            status=status,
            duration_ms=duration_ms,
            summary=clean_summary,
            metadata=sanitize_event_metadata(metadata),
            evidence_ids=clean_evidence_ids,
            dedupe_key=(dedupe_key or None),
        )

    def list_execution_events(
        self,
        investigation_id: str,
        *,
        tenant: TenantContext,
        limit: int = 500,
    ) -> list[Any]:
        tenant_id = self._scope(tenant)
        self._owned_investigation(investigation_id, tenant_id)
        return self.repository.list_execution_events(
            investigation_id, tenant_id=tenant_id, limit=limit
        )

    # Approvals

    def create_approval(
        self, data: Any = None, *, tenant: Any = None, **kwargs: Any
    ) -> Any:
        if not isinstance(tenant, TenantContext):
            raise MissingTenantContextError("tenant context is required")
        tenant_id = require_tenant_id(tenant.tenant_id)
        payload = _as_dict(data) if data is not None else {}
        payload.update(kwargs)
        payload.pop("tenant_id", None)
        if "incident_id" not in payload:
            raise InvalidInputError("incident_id is required")
        self.get_incident(payload["incident_id"], tenant=tenant)
        if payload.get("investigation_id") is not None:
            investigation = self._owned_investigation(
                payload["investigation_id"], tenant_id
            )
            if getattr(investigation, "incident_id", None) != payload["incident_id"]:
                raise InvalidInputError("investigation does not belong to incident")

        validated = ApprovalCreate(**payload)
        return self.repository.create_approval(validated.model_dump(), tenant_id=tenant_id)

    def get_approval(self, approval_id: str, *, tenant: TenantContext) -> Any:
        tenant_id = self._scope(tenant)
        approval = self.repository.get_approval(approval_id, tenant_id=tenant_id)
        if approval is None:
            raise ApprovalNotFoundError(f"approval not found: {approval_id}")
        return approval

    def list_approvals(
        self,
        *,
        tenant: TenantContext,
        incident_id: str | None = None,
        investigation_id: str | None = None,
        status: str | None = None,
        limit: int = 1000,
        offset: int = 0,
    ) -> list[Any]:
        tenant_id = self._scope(tenant)
        if incident_id is not None:
            self.get_incident(incident_id, tenant=tenant)
        if investigation_id is not None:
            self._owned_investigation(investigation_id, tenant_id)
        if status is not None and status not in {s.value for s in ApprovalStatus}:
            raise InvalidInputError("invalid approval status")
        return self.repository.list_approvals(
            tenant_id=tenant_id,
            incident_id=incident_id,
            investigation_id=investigation_id,
            status=status,
            limit=limit,
            offset=offset,
        )

    def count_approvals(
        self, *, tenant: TenantContext, status: str | None = None
    ) -> int:
        tenant_id = self._scope(tenant)
        return self.repository.count_approvals(tenant_id=tenant_id, status=status)

    def approval_queue(
        self,
        *,
        tenant: TenantContext,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """List tenant-owned approvals together with their verified parents.

        The approval query joins its incident with tenant equality, and each
        parent is re-read through a tenant-scoped lookup. A foreign parent is
        indistinguishable from a missing one, so it is never attached to a
        queue item and no foreign record identifier or decision reason can
        reach the response.
        """
        tenant_id = self._scope(tenant)
        if status is not None and status not in {s.value for s in ApprovalStatus}:
            raise InvalidInputError("invalid approval status")
        approvals = self.repository.list_approvals(
            tenant_id=tenant_id,
            status=status,
            limit=limit,
            offset=offset,
        )
        items: list[dict[str, Any]] = []
        for approval in approvals:
            incident = self.repository.get_incident(
                approval.incident_id, tenant_id=tenant_id
            )
            if incident is None:
                continue
            investigation = None
            if approval.investigation_id:
                candidate = self.repository.get_investigation(
                    approval.investigation_id, tenant_id=tenant_id
                )
                # An unverifiable reference is dropped rather than echoed, so a
                # foreign investigation identifier never reaches the response.
                if (
                    candidate is None
                    or candidate.incident_id != approval.incident_id
                ):
                    continue
                investigation = candidate
            items.append(
                {
                    "approval": approval,
                    "incident": incident,
                    "investigation": investigation,
                }
            )
        return items

    def record_approval(
        self,
        approval_id: str,
        decision: str,
        *,
        tenant: Any = None,
        decided_by: str | None = None,
        reason: str | None = None,
    ) -> Any:
        if not isinstance(tenant, TenantContext):
            raise MissingTenantContextError("tenant context is required")
        tenant_id = require_tenant_id(tenant.tenant_id)
        approval = self.get_approval(approval_id, tenant=tenant)
        if approval.status != ApprovalStatus.pending.value:
            raise InvalidStateTransitionError("approval decision has already been recorded")
        if decision not in {"approved", "rejected"}:
            raise InvalidInputError("invalid approval decision")
        status = (
            ApprovalStatus.approved.value
            if decision == "approved"
            else ApprovalStatus.rejected.value
        )
        decided_at = _now()
        with self.database.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE approvals
                SET status = ?, decided_at = ?, decided_by = ?, decision_reason = ?
                WHERE id = ? AND status = ? AND tenant_id = ?
                """,
                (
                    status,
                    decided_at,
                    decided_by,
                    reason,
                    approval_id,
                    ApprovalStatus.pending.value,
                    tenant_id,
                ),
            )
            if cur.rowcount == 0:
                raise InvalidStateTransitionError("approval decision has already been recorded")
        updated = self.get_approval(approval_id, tenant=tenant)
        return updated

    record_approval_decision = record_approval

    def approve(
        self, approval_id: str, *, tenant: TenantContext, decided_by=None, reason=None
    ) -> Any:
        return self.record_approval(
            approval_id, "approved", tenant=tenant, decided_by=decided_by, reason=reason
        )

    def reject(
        self, approval_id: str, *, tenant: TenantContext, decided_by=None, reason=None
    ) -> Any:
        return self.record_approval(
            approval_id, "rejected", tenant=tenant, decided_by=decided_by, reason=reason
        )

    # Resolutions

    def record_resolution(
        self, data: Any = None, *, tenant: Any = None, **kwargs: Any
    ) -> Any:
        if not isinstance(tenant, TenantContext):
            raise MissingTenantContextError("tenant context is required")
        tenant_id = require_tenant_id(tenant.tenant_id)
        payload = _as_dict(data) if data is not None else {}
        payload.update(kwargs)
        payload.pop("tenant_id", None)
        if "incident_id" not in payload:
            raise InvalidInputError("incident_id is required")
        if "resolution_summary" not in payload:
            raise InvalidInputError("resolution_summary is required")
        self.get_incident(payload["incident_id"], tenant=tenant)
        if payload.get("investigation_id") is not None:
            investigation = self._owned_investigation(
                payload["investigation_id"], tenant_id
            )
            if getattr(investigation, "incident_id", None) != payload["incident_id"]:
                raise InvalidInputError("investigation does not belong to incident")

        validated = ResolutionCreate(**payload)
        return self.repository.create_resolution(validated.model_dump(), tenant_id=tenant_id)

    def list_resolutions(
        self, incident_id: str, *, tenant: TenantContext
    ) -> list[Any]:
        tenant_id = self._scope(tenant)
        self.get_incident(incident_id, tenant=tenant)
        return self.repository.list_resolutions(incident_id, tenant_id=tenant_id)

    def list_incident_events(
        self, incident_id: str, *, tenant: TenantContext
    ) -> list[Any]:
        tenant_id = self._scope(tenant)
        self.get_incident(incident_id, tenant=tenant)
        return self.repository.list_incident_events(incident_id, tenant_id=tenant_id)

    def record_incident_event(
        self,
        incident_id: str,
        event_type: str,
        *,
        tenant: Any = None,
        actor: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> Any:
        if not isinstance(tenant, TenantContext):
            raise MissingTenantContextError("tenant context is required")
        tenant_id = require_tenant_id(tenant.tenant_id)
        self.get_incident(incident_id, tenant=tenant)
        return self.repository.create_incident_event(
            incident_id=incident_id,
            event_type=event_type,
            tenant_id=tenant_id,
            actor=actor,
            metadata=metadata,
        )

    # Compatibility aliases

    get_incidents = list_incidents
    get_tickets = list_tickets
    get_investigations = list_investigations
    get_evidence = list_evidence
    get_resolutions = list_resolutions
    get_approvals = list_approvals
    create_incident_record = create_incident
    create_ticket_record = create_ticket
    create_investigation_record = create_investigation
