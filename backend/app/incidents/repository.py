"""Repository for OpsPilot incident-management persistence."""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from enum import Enum
from typing import Any
from uuid import UUID

from backend.app.incidents.database import ApplicationDatabase
from backend.app.incidents.models import (
    Approval,
    Evidence,
    Incident,
    IncidentEvent,
    Investigation,
    InvestigationExecutionEvent,
    Resolution,
    Ticket,
)
from backend.app.incidents.persistence import (
    ensure_tenant_schema_ready,
    require_tenant_id,
    write_transaction,
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json_default(value: Any) -> Any:
    """Explicitly convert supported non-JSON-native values.

    Arbitrary objects are not silently stringified; unsupported values raise
    ``TypeError`` so callers receive a clear serialization failure.
    """
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Enum):
        return value.value
    if hasattr(value, "model_dump") and callable(value.model_dump):
        return value.model_dump(mode="json")
    raise TypeError(f"Object of type {type(value).__name__!r} is not JSON serializable")


def _sql_bool(value: Any) -> int | None:
    """SQLite has no boolean type; store 0/1 and preserve NULL as unknown."""
    if value is None:
        return None
    return 1 if bool(value) else 0


def _json_dumps(value: Any) -> str:
    return json.dumps(value, default=_json_default, sort_keys=True)


def _json_loads(value: Any) -> Any:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return value


def _has_tenant_column(conn: sqlite3.Connection, table: str) -> bool:
    """Whether ``table`` has the tenant ownership column.

    A database that predates the tenant migration cannot contain tenant-owned
    rows. Tenant-scoped reads therefore fail closed (no rows) instead of
    raising a raw SQL error or falling back to an unscoped query.
    """
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return any(str(row[1]) == "tenant_id" for row in rows)


def _new_id() -> str:
    return str(uuid.uuid4())


def _unique_number(prefix: str, exists) -> str:
    while True:
        candidate = f"{prefix}-{uuid.uuid4().hex[:8].upper()}"
        if not exists(candidate):
            return candidate


class IncidentRepository:
    """Data-access methods for incident-management records."""

    def __init__(self, database: ApplicationDatabase) -> None:
        self.db = database

    # Incidents

    def create_incident(self, data: dict[str, Any], *, tenant_id: str) -> Incident:
        """Insert an incident owned by the explicitly supplied tenant.

        ``tenant_id`` is mandatory and keyword-only: it can never be derived
        from the payload, a model field or model state. Validation and the
        read-only v1 readiness probe both run before any transaction or SQL.
        """
        tenant_id = require_tenant_id(tenant_id)
        ensure_tenant_schema_ready(self.db)

        incident_id = _new_id()
        now = _now()

        def exists(number: str) -> bool:
            with self.db.transaction() as conn:
                row = conn.execute(
                    "SELECT 1 FROM incidents WHERE incident_number = ?",
                    (number,),
                ).fetchone()
                return row is not None

        incident_number = _unique_number("INC", exists)
        record = {
            "id": incident_id,
            "incident_number": incident_number,
            "title": data["title"],
            "description": data.get("description"),
            "severity": data["severity"],
            "priority": data["priority"],
            "status": data.get("status", "open"),
            "source": data.get("source"),
            "environment": data.get("environment"),
            "service_name": data.get("service_name"),
            "created_at": now,
            "updated_at": now,
            "resolved_at": None,
            "tenant_id": tenant_id,
        }
        with write_transaction(self.db, operation="create_incident") as conn:
            conn.execute(
                """
                INSERT INTO incidents (
                    id, incident_number, title, description, severity, priority,
                    status, source, environment, service_name, created_at,
                    updated_at, resolved_at, tenant_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["id"],
                    record["incident_number"],
                    record["title"],
                    record["description"],
                    record["severity"],
                    record["priority"],
                    record["status"],
                    record["source"],
                    record["environment"],
                    record["service_name"],
                    record["created_at"],
                    record["updated_at"],
                    record["resolved_at"],
                    record["tenant_id"],
                ),
            )
        return self._incident_from_row(record)

    def get_incident(self, incident_id: str, *, tenant_id: str) -> Incident | None:
        """Return an incident owned by ``tenant_id``, or ``None``.

        ``tenant_id`` is mandatory and keyword-only. A record owned by another
        tenant is indistinguishable from a nonexistent record: both return
        ``None``.
        """
        tenant_id = require_tenant_id(tenant_id)
        with self.db.transaction() as conn:
            if not _has_tenant_column(conn, "incidents"):
                return None
            row = conn.execute(
                "SELECT * FROM incidents WHERE id = ? AND tenant_id = ?",
                (incident_id, tenant_id),
            ).fetchone()
            if row is None:
                return None
            return self._incident_from_row(row)

    def get_incident_by_number(
        self, incident_number: str, *, tenant_id: str
    ) -> Incident | None:
        """Return a tenant-owned incident by its globally unique number."""
        tenant_id = require_tenant_id(tenant_id)
        with self.db.transaction() as conn:
            if not _has_tenant_column(conn, "incidents"):
                return None
            row = conn.execute(
                "SELECT * FROM incidents WHERE incident_number = ? AND tenant_id = ?",
                (incident_number, tenant_id),
            ).fetchone()
            if row is None:
                return None
            return self._incident_from_row(row)

    def list_incidents(
        self,
        *,
        tenant_id: str,
        limit: int = 50,
        offset: int = 0,
        status: str | None = None,
        severity: str | None = None,
    ) -> list[Incident]:
        tenant_id = require_tenant_id(tenant_id)
        query = "SELECT * FROM incidents WHERE tenant_id = ?"
        params: list[Any] = [tenant_id]
        if status is not None:
            query += " AND status = ?"
            params.append(status)
        if severity is not None:
            query += " AND severity = ?"
            params.append(severity)
        query += " ORDER BY created_at DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        with self.db.transaction() as conn:
            if not _has_tenant_column(conn, "incidents"):
                return []
            rows = conn.execute(query, params).fetchall()
            return [self._incident_from_row(row) for row in rows]

    def count_incidents(
        self, *, tenant_id: str, status: str | None = None, severity: str | None = None
    ) -> int:
        tenant_id = require_tenant_id(tenant_id)
        query = "SELECT COUNT(*) AS c FROM incidents WHERE tenant_id = ?"
        params: list[Any] = [tenant_id]
        if status is not None:
            query += " AND status = ?"
            params.append(status)
        if severity is not None:
            query += " AND severity = ?"
            params.append(severity)
        with self.db.transaction() as conn:
            if not _has_tenant_column(conn, "incidents"):
                return 0
            row = conn.execute(query, params).fetchone()
            return int(row["c"])

    def update_incident(
        self, incident_id: str, changes: dict[str, Any], *, tenant_id: str
    ) -> Incident | None:
        """Update an incident owned by ``tenant_id`` (keyword-only, mandatory)."""
        tenant_id = require_tenant_id(tenant_id)
        ensure_tenant_schema_ready(self.db)
        allowed = {
            "title",
            "description",
            "severity",
            "priority",
            "status",
            "source",
            "environment",
            "service_name",
            "resolved_at",
        }
        fields = {k: v for k, v in changes.items() if k in allowed}
        if not fields:
            with self.db.transaction() as conn:
                row = conn.execute(
                    "SELECT * FROM incidents WHERE id = ? AND tenant_id = ?",
                    (incident_id, tenant_id),
                ).fetchone()
                return self._incident_from_row(row) if row is not None else None
        fields["updated_at"] = _now()
        assignments = ", ".join(f"{key} = ?" for key in fields)
        params = list(fields.values()) + [incident_id, tenant_id]
        with self.db.transaction() as conn:
            cur = conn.execute(
                f"UPDATE incidents SET {assignments} WHERE id = ? AND tenant_id = ?",
                params,
            )
            if cur.rowcount == 0:
                return None
        return self.get_incident(incident_id, tenant_id=tenant_id)

    def delete_incident(self, incident_id: str, *, tenant_id: str) -> bool:
        """Delete an incident owned by ``tenant_id``.

        The tenant predicate makes a foreign record indistinguishable from a
        missing one: both return ``False`` and delete nothing.
        """
        tenant_id = require_tenant_id(tenant_id)
        with write_transaction(self.db, operation="delete_incident") as conn:
            cur = conn.execute(
                "DELETE FROM incidents WHERE id = ? AND tenant_id = ?",
                (incident_id, tenant_id),
            )
            return cur.rowcount > 0

    # Tickets

    def create_ticket(
        self, data: dict[str, Any], *, tenant_id: str
    ) -> Ticket:
        tenant_id = require_tenant_id(tenant_id)
        ensure_tenant_schema_ready(self.db)

        ticket_id = _new_id()

        def exists(number: str) -> bool:
            with self.db.transaction() as conn:
                row = conn.execute(
                    "SELECT 1 FROM tickets WHERE ticket_number = ?",
                    (number,),
                ).fetchone()
                return row is not None

        ticket_number = _unique_number("TKT", exists)
        now = _now()
        record = {
            "id": ticket_id,
            "ticket_number": ticket_number,
            "incident_id": data["incident_id"],
            "title": data["title"],
            "description": data.get("description"),
            "priority": data["priority"],
            "status": data.get("status", "open"),
            "assignee": data.get("assignee"),
            "created_at": now,
            "updated_at": now,
            "closed_at": None,
            "tenant_id": tenant_id,
        }
        with write_transaction(self.db, operation="create_ticket") as conn:
            conn.execute(
                """
                INSERT INTO tickets (
                    id, ticket_number, incident_id, title, description, priority,
                    status, assignee, created_at, updated_at, closed_at, tenant_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["id"],
                    record["ticket_number"],
                    record["incident_id"],
                    record["title"],
                    record["description"],
                    record["priority"],
                    record["status"],
                    record["assignee"],
                    record["created_at"],
                    record["updated_at"],
                    record["closed_at"],
                    record["tenant_id"],
                ),
            )
        return self._ticket_from_row(record)

    def get_ticket(self, ticket_id: str, *, tenant_id: str) -> Ticket | None:
        tenant_id = require_tenant_id(tenant_id)
        with self.db.transaction() as conn:
            if not _has_tenant_column(conn, "tickets"):
                return None
            row = conn.execute(
                "SELECT * FROM tickets WHERE id = ? AND tenant_id = ?",
                (ticket_id, tenant_id),
            ).fetchone()
            if row is None:
                return None
            return self._ticket_from_row(row)

    def list_tickets(self, incident_id: str, *, tenant_id: str) -> list[Ticket]:
        tenant_id = require_tenant_id(tenant_id)
        with self.db.transaction() as conn:
            if not _has_tenant_column(conn, "tickets"):
                return []
            rows = conn.execute(
                "SELECT * FROM tickets WHERE incident_id = ? AND tenant_id = ? "
                "ORDER BY created_at DESC",
                (incident_id, tenant_id),
            ).fetchall()
            return [self._ticket_from_row(row) for row in rows]

    def list_all_tickets(
        self,
        *,
        tenant_id: str,
        limit: int = 50,
        offset: int = 0,
        status: str | None = None,
        priority: str | None = None,
    ) -> list[Ticket]:
        tenant_id = require_tenant_id(tenant_id)
        query = "SELECT * FROM tickets WHERE tenant_id = ?"
        params: list[Any] = [tenant_id]
        if status is not None:
            query += " AND status = ?"
            params.append(status)
        if priority is not None:
            query += " AND priority = ?"
            params.append(priority)
        query += " ORDER BY created_at DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        with self.db.transaction() as conn:
            if not _has_tenant_column(conn, "tickets"):
                return []
            rows = conn.execute(query, params).fetchall()
            return [self._ticket_from_row(row) for row in rows]

    def count_tickets(
        self, *, tenant_id: str, status: str | None = None, priority: str | None = None
    ) -> int:
        tenant_id = require_tenant_id(tenant_id)
        query = "SELECT COUNT(*) AS c FROM tickets WHERE tenant_id = ?"
        params: list[Any] = [tenant_id]
        if status is not None:
            query += " AND status = ?"
            params.append(status)
        if priority is not None:
            query += " AND priority = ?"
            params.append(priority)
        with self.db.transaction() as conn:
            if not _has_tenant_column(conn, "tickets"):
                return 0
            row = conn.execute(query, params).fetchone()
            return int(row["c"])

    def update_ticket(
        self, ticket_id: str, changes: dict[str, Any], *, tenant_id: str
    ) -> Ticket | None:
        """Update a ticket owned by ``tenant_id`` (keyword-only, mandatory)."""
        tenant_id = require_tenant_id(tenant_id)
        if not changes:
            return self.get_ticket(ticket_id, tenant_id=tenant_id)
        allowed = {"title", "description", "priority", "status", "assignee", "closed_at"}
        fields = {k: v for k, v in changes.items() if k in allowed}
        if not fields:
            return self.get_ticket(ticket_id, tenant_id=tenant_id)
        fields["updated_at"] = _now()
        assignments = ", ".join(f"{key} = ?" for key in fields)
        params = list(fields.values()) + [ticket_id, tenant_id]
        with self.db.transaction() as conn:
            cur = conn.execute(
                f"UPDATE tickets SET {assignments} WHERE id = ? AND tenant_id = ?",
                params,
            )
            if cur.rowcount == 0:
                return None
        return self.get_ticket(ticket_id, tenant_id=tenant_id)

    # Investigations

    def create_investigation(
        self, data: dict[str, Any], *, tenant_id: str
    ) -> Investigation:
        tenant_id = require_tenant_id(tenant_id)
        ensure_tenant_schema_ready(self.db)

        investigation_id = _new_id()

        def exists(number: str) -> bool:
            with self.db.transaction() as conn:
                row = conn.execute(
                    "SELECT 1 FROM investigations WHERE investigation_number = ?",
                    (number,),
                ).fetchone()
                return row is not None

        investigation_number = _unique_number("INV", exists)
        now = _now()
        record = {
            "id": investigation_id,
            "incident_id": data["incident_id"],
            "investigation_number": investigation_number,
            "status": data.get("status", "started"),
            "summary": data.get("summary"),
            "suspected_root_cause": data.get("suspected_root_cause"),
            "report": None,
            "thread_id": data.get("thread_id"),
            "workflow_status": data.get("workflow_status"),
            "last_error": data.get("last_error"),
            "planner_used": data.get("planner_used"),
            "planner_status": data.get("planner_status"),
            "planner_error": data.get("planner_error"),
            "execution_attempt_id": data.get("execution_attempt_id"),
            "started_at": data.get("started_at", now),
            "completed_at": data.get("completed_at"),
            "created_at": now,
            "updated_at": now,
            "tenant_id": tenant_id,
        }
        with write_transaction(self.db, operation="create_investigation") as conn:
            conn.execute(
                """
                INSERT INTO investigations (
                    id, incident_id, investigation_number, status, summary,
                    suspected_root_cause, report, thread_id, workflow_status,
                    last_error, planner_used, planner_status, planner_error,
                    execution_attempt_id, started_at, completed_at, created_at,
                    updated_at, tenant_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["id"],
                    record["incident_id"],
                    record["investigation_number"],
                    record["status"],
                    record["summary"],
                    record["suspected_root_cause"],
                    None,
                    record["thread_id"],
                    record["workflow_status"],
                    record["last_error"],
                    _sql_bool(record["planner_used"]),
                    record["planner_status"],
                    record["planner_error"],
                    record["execution_attempt_id"],
                    record["started_at"],
                    record["completed_at"],
                    record["created_at"],
                    record["updated_at"],
                    record["tenant_id"],
                ),
            )
        return self._investigation_from_row(record)

    def get_investigation(
        self, investigation_id: str, *, tenant_id: str
    ) -> Investigation | None:
        """Return a tenant-owned investigation, or ``None``.

        ``tenant_id`` is mandatory and keyword-only. A foreign record is
        indistinguishable from a missing one: both return ``None``.
        """
        tenant_id = require_tenant_id(tenant_id)
        with self.db.transaction() as conn:
            if not _has_tenant_column(conn, "investigations"):
                return None
            row = conn.execute(
                "SELECT * FROM investigations WHERE id = ? AND tenant_id = ?",
                (investigation_id, tenant_id),
            ).fetchone()
            if row is None:
                return None
            return self._investigation_from_row(row)

    def list_investigations(
        self, incident_id: str, *, tenant_id: str
    ) -> list[Investigation]:
        """List tenant-owned investigations for a tenant-owned incident.

        The join verifies both sides: the parent incident and the investigation
        must carry the same tenant, so a caller-side parent check is not the
        only protection.
        """
        tenant_id = require_tenant_id(tenant_id)
        with self.db.transaction() as conn:
            if not _has_tenant_column(conn, "investigations") or not _has_tenant_column(
                conn, "incidents"
            ):
                return []
            rows = conn.execute(
                "SELECT v.* FROM investigations v "
                "JOIN incidents i ON i.id = v.incident_id AND i.tenant_id = v.tenant_id "
                "WHERE v.incident_id = ? AND v.tenant_id = ? "
                "ORDER BY v.created_at DESC",
                (incident_id, tenant_id),
            ).fetchall()
            return [self._investigation_from_row(row) for row in rows]

    def list_all_investigations(
        self,
        *,
        tenant_id: str,
        limit: int = 50,
        offset: int = 0,
        status: str | None = None,
        workflow_status: str | None = None,
        incident_id: str | None = None,
    ) -> list[Investigation]:
        tenant_id = require_tenant_id(tenant_id)
        query = "SELECT * FROM investigations WHERE tenant_id = ?"
        params: list[Any] = [tenant_id]
        if status is not None:
            query += " AND status = ?"
            params.append(status)
        if workflow_status is not None:
            query += " AND workflow_status = ?"
            params.append(workflow_status)
        if incident_id is not None:
            query += " AND incident_id = ?"
            params.append(incident_id)
        query += " ORDER BY created_at DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        with self.db.transaction() as conn:
            if not _has_tenant_column(conn, "investigations"):
                return []
            rows = conn.execute(query, params).fetchall()
            return [self._investigation_from_row(row) for row in rows]

    def count_investigations(
        self,
        *,
        tenant_id: str,
        status: str | None = None,
        workflow_status: str | None = None,
    ) -> int:
        tenant_id = require_tenant_id(tenant_id)
        query = "SELECT COUNT(*) AS c FROM investigations WHERE tenant_id = ?"
        params: list[Any] = [tenant_id]
        if status is not None:
            query += " AND status = ?"
            params.append(status)
        if workflow_status is not None:
            query += " AND workflow_status = ?"
            params.append(workflow_status)
        with self.db.transaction() as conn:
            if not _has_tenant_column(conn, "investigations"):
                return 0
            row = conn.execute(query, params).fetchone()
            return int(row["c"])

    def group_incidents_by(self, field: str, *, tenant_id: str) -> dict[str, int]:
        """Group tenant-owned incidents; the tenant filter precedes GROUP BY.

        ``tenant_id`` is mandatory and keyword-only, and is validated before
        any SQL runs. ``field`` is checked against an allowlist because it is
        interpolated into the statement as a column name; a requested grouping
        field can never reach SQL unchecked.
        """
        tenant_id = require_tenant_id(tenant_id)
        allowed = {"severity", "status", "priority", "environment", "service_name"}
        if field not in allowed:
            raise ValueError("unsupported incident grouping field")
        with self.db.transaction() as conn:
            if not _has_tenant_column(conn, "incidents"):
                return {}
            rows = conn.execute(
                f"SELECT COALESCE({field}, 'unspecified') AS name, "
                f"COUNT(*) AS c FROM incidents WHERE tenant_id = ? "
                f"GROUP BY {field} ORDER BY c DESC",
                (tenant_id,),
            ).fetchall()
            return {str(row["name"]): int(row["c"]) for row in rows}

    def group_investigations_by(self, field: str, *, tenant_id: str) -> dict[str, int]:
        """Group tenant-owned investigations; the tenant filter precedes GROUP BY."""
        tenant_id = require_tenant_id(tenant_id)
        allowed = {"status", "workflow_status"}
        if field not in allowed:
            raise ValueError("unsupported investigation grouping field")
        with self.db.transaction() as conn:
            if not _has_tenant_column(conn, "investigations"):
                return {}
            rows = conn.execute(
                f"SELECT COALESCE({field}, 'unspecified') AS name, "
                f"COUNT(*) AS c FROM investigations WHERE tenant_id = ? "
                f"GROUP BY {field} ORDER BY c DESC",
                (tenant_id,),
            ).fetchall()
            return {str(row["name"]): int(row["c"]) for row in rows}

    def update_investigation(
        self, investigation_id: str, changes: dict[str, Any], *, tenant_id: str
    ) -> Investigation | None:
        """Update an investigation owned by ``tenant_id``.

        ``tenant_id`` is mandatory and keyword-only. It is validated before the
        transaction and included in the WHERE clause, so an update can never
        cross a tenant boundary and a foreign record is indistinguishable from
        a missing one (both return ``None``).
        """
        tenant_id = require_tenant_id(tenant_id)
        ensure_tenant_schema_ready(self.db)
        allowed = {
            "status",
            "summary",
            "suspected_root_cause",
            "report",
            "thread_id",
            "workflow_status",
            "last_error",
            "planner_used",
            "planner_status",
            "planner_error",
            "execution_attempt_id",
            "started_at",
            "completed_at",
        }
        fields = {k: v for k, v in changes.items() if k in allowed}
        if "planner_used" in fields:
            fields["planner_used"] = _sql_bool(fields["planner_used"])
        if "report" in fields and fields["report"] is not None:
            fields["report"] = _json_dumps(fields["report"])
        if not fields:
            with self.db.transaction() as conn:
                row = conn.execute(
                    "SELECT * FROM investigations WHERE id = ? AND tenant_id = ?",
                    (investigation_id, tenant_id),
                ).fetchone()
                return self._investigation_from_row(row) if row is not None else None
        fields["updated_at"] = _now()
        assignments = ", ".join(f"{key} = ?" for key in fields)
        params = list(fields.values()) + [investigation_id, tenant_id]
        with self.db.transaction() as conn:
            cur = conn.execute(
                f"UPDATE investigations SET {assignments} WHERE id = ? AND tenant_id = ?",
                params,
            )
            if cur.rowcount == 0:
                return None
        return self.get_investigation(investigation_id, tenant_id=tenant_id)

    # Evidence

    def create_evidence(
        self, data: dict[str, Any], *, tenant_id: str
    ) -> Evidence:
        tenant_id = require_tenant_id(tenant_id)
        ensure_tenant_schema_ready(self.db)

        evidence_id = _new_id()
        now = _now()
        record = {
            "id": evidence_id,
            "investigation_id": data["investigation_id"],
            "evidence_type": data["evidence_type"],
            "source": data.get("source"),
            "content": data.get("content"),
            "metadata": data.get("metadata") or {},
            "created_at": now,
            "tenant_id": tenant_id,
        }
        with write_transaction(self.db, operation="create_evidence") as conn:
            conn.execute(
                """
                INSERT INTO evidence (
                    id, investigation_id, evidence_type, source, content, metadata,
                    created_at, tenant_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["id"],
                    record["investigation_id"],
                    record["evidence_type"],
                    record["source"],
                    (
                        _json_dumps(record["content"])
                        if not isinstance(record["content"], str)
                        else record["content"]
                    ),
                    _json_dumps(record["metadata"]),
                    record["created_at"],
                    record["tenant_id"],
                ),
            )
        return Evidence(
            id=record["id"],
            investigation_id=record["investigation_id"],
            evidence_type=record["evidence_type"],
            source=record["source"],
            content=record["content"],
            metadata=record["metadata"],
            created_at=record["created_at"],
        )

    def list_evidence(self, investigation_id: str, *, tenant_id: str) -> list[Evidence]:
        """List evidence for a tenant-owned investigation.

        The join requires the parent investigation to carry the same tenant, so
        evidence cannot be read through a foreign investigation.
        """
        tenant_id = require_tenant_id(tenant_id)
        with self.db.transaction() as conn:
            if not _has_tenant_column(conn, "evidence") or not _has_tenant_column(
                conn, "investigations"
            ):
                return []
            rows = conn.execute(
                "SELECT e.* FROM evidence e "
                "JOIN investigations v ON v.id = e.investigation_id "
                "AND v.tenant_id = e.tenant_id "
                "WHERE e.investigation_id = ? AND e.tenant_id = ? "
                "ORDER BY e.created_at ASC",
                (investigation_id, tenant_id),
            ).fetchall()
            return [self._evidence_from_row(row) for row in rows]

    # Approvals

    def create_approval(
        self, data: dict[str, Any], *, tenant_id: str
    ) -> Approval:
        tenant_id = require_tenant_id(tenant_id)
        ensure_tenant_schema_ready(self.db)

        approval_id = _new_id()
        now = _now()
        record = {
            "id": approval_id,
            "incident_id": data["incident_id"],
            "investigation_id": data.get("investigation_id"),
            "approval_type": data.get("approval_type", "human_review"),
            "status": "pending",
            "requested_at": now,
            "decided_at": None,
            "decided_by": None,
            "decision_reason": None,
            "created_at": now,
            "tenant_id": tenant_id,
        }
        with write_transaction(self.db, operation="create_approval") as conn:
            conn.execute(
                """
                INSERT INTO approvals (
                    id, incident_id, investigation_id, approval_type, status,
                    requested_at, decided_at, decided_by, decision_reason, created_at,
                    tenant_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["id"],
                    record["incident_id"],
                    record["investigation_id"],
                    record["approval_type"],
                    record["status"],
                    record["requested_at"],
                    record["decided_at"],
                    record["decided_by"],
                    record["decision_reason"],
                    record["created_at"],
                    record["tenant_id"],
                ),
            )
        return self._approval_from_row(record)

    def get_approval(self, approval_id: str, *, tenant_id: str) -> Approval | None:
        """Return a tenant-owned approval, or ``None``."""
        tenant_id = require_tenant_id(tenant_id)
        with self.db.transaction() as conn:
            if not _has_tenant_column(conn, "approvals"):
                return None
            row = conn.execute(
                "SELECT * FROM approvals WHERE id = ? AND tenant_id = ?",
                (approval_id, tenant_id),
            ).fetchone()
            if row is None:
                return None
            return self._approval_from_row(row)

    def list_approvals(
        self,
        *,
        tenant_id: str,
        incident_id: str | None = None,
        investigation_id: str | None = None,
        status: str | None = None,
        limit: int = 1000,
        offset: int = 0,
    ) -> list[Approval]:
        """List tenant-owned approvals with tenant-safe parent checks.

        Every approval is joined to its incident (and, when an investigation
        filter is supplied, to that investigation) with tenant equality on both
        sides, so filtering the approvals table alone is never sufficient.
        """
        tenant_id = require_tenant_id(tenant_id)
        query = (
            "SELECT a.* FROM approvals a "
            "JOIN incidents i ON i.id = a.incident_id AND i.tenant_id = a.tenant_id"
        )
        params: list[Any] = []
        if investigation_id is not None:
            query += (
                " JOIN investigations v ON v.id = a.investigation_id "
                "AND v.tenant_id = a.tenant_id AND v.incident_id = a.incident_id"
            )
        query += " WHERE a.tenant_id = ?"
        params.append(tenant_id)
        if incident_id is not None:
            query += " AND a.incident_id = ?"
            params.append(incident_id)
        if investigation_id is not None:
            query += " AND a.investigation_id = ?"
            params.append(investigation_id)
        if status is not None:
            query += " AND a.status = ?"
            params.append(status)
        query += " ORDER BY a.created_at DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        with self.db.transaction() as conn:
            if not _has_tenant_column(conn, "approvals") or not _has_tenant_column(
                conn, "incidents"
            ):
                return []
            rows = conn.execute(query, params).fetchall()
            return [self._approval_from_row(row) for row in rows]

    def count_approvals(self, *, tenant_id: str, status: str | None = None) -> int:
        tenant_id = require_tenant_id(tenant_id)
        query = (
            "SELECT COUNT(*) AS c FROM approvals a "
            "JOIN incidents i ON i.id = a.incident_id AND i.tenant_id = a.tenant_id "
            "WHERE a.tenant_id = ?"
        )
        params: list[Any] = [tenant_id]
        if status is not None:
            query += " AND a.status = ?"
            params.append(status)
        with self.db.transaction() as conn:
            if not _has_tenant_column(conn, "approvals") or not _has_tenant_column(
                conn, "incidents"
            ):
                return 0
            row = conn.execute(query, params).fetchone()
            return int(row["c"])

    def update_approval(
        self, approval_id: str, changes: dict[str, Any], *, tenant_id: str
    ) -> Approval | None:
        """Update an approval owned by ``tenant_id`` (keyword-only, mandatory)."""
        tenant_id = require_tenant_id(tenant_id)
        ensure_tenant_schema_ready(self.db)
        allowed = {"status", "decided_at", "decided_by", "decision_reason"}
        fields = {k: v for k, v in changes.items() if k in allowed}
        if not fields:
            with self.db.transaction() as conn:
                row = conn.execute(
                    "SELECT * FROM approvals WHERE id = ? AND tenant_id = ?",
                    (approval_id, tenant_id),
                ).fetchone()
                return self._approval_from_row(row) if row is not None else None
        assignments = ", ".join(f"{key} = ?" for key in fields)
        params = list(fields.values()) + [approval_id, tenant_id]
        with self.db.transaction() as conn:
            cur = conn.execute(
                f"UPDATE approvals SET {assignments} WHERE id = ? AND tenant_id = ?",
                params,
            )
            if cur.rowcount == 0:
                return None
        return self.get_approval(approval_id, tenant_id=tenant_id)

    # Resolutions

    def create_resolution(
        self, data: dict[str, Any], *, tenant_id: str
    ) -> Resolution:
        tenant_id = require_tenant_id(tenant_id)
        ensure_tenant_schema_ready(self.db)

        resolution_id = _new_id()
        now = _now()
        record = {
            "id": resolution_id,
            "incident_id": data["incident_id"],
            "investigation_id": data.get("investigation_id"),
            "resolution_summary": data["resolution_summary"],
            "resolution_details": data.get("resolution_details"),
            "resolved_by": data.get("resolved_by"),
            "resolution_status": data.get("resolution_status", "recorded"),
            "created_at": now,
            "tenant_id": tenant_id,
        }
        with write_transaction(self.db, operation="create_resolution") as conn:
            conn.execute(
                """
                INSERT INTO resolutions (
                    id, incident_id, investigation_id, resolution_summary,
                    resolution_details, resolved_by, resolution_status, created_at,
                    tenant_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["id"],
                    record["incident_id"],
                    record["investigation_id"],
                    record["resolution_summary"],
                    record["resolution_details"],
                    record["resolved_by"],
                    record["resolution_status"],
                    record["created_at"],
                    record["tenant_id"],
                ),
            )
        return self._resolution_from_row(record)

    def list_resolutions(self, incident_id: str, *, tenant_id: str) -> list[Resolution]:
        """List resolutions for a tenant-owned incident (both sides checked)."""
        tenant_id = require_tenant_id(tenant_id)
        with self.db.transaction() as conn:
            if not _has_tenant_column(conn, "resolutions") or not _has_tenant_column(
                conn, "incidents"
            ):
                return []
            rows = conn.execute(
                "SELECT r.* FROM resolutions r "
                "JOIN incidents i ON i.id = r.incident_id AND i.tenant_id = r.tenant_id "
                "WHERE r.incident_id = ? AND r.tenant_id = ? "
                "ORDER BY r.created_at DESC",
                (incident_id, tenant_id),
            ).fetchall()
            return [self._resolution_from_row(row) for row in rows]

    # Incident events

    def create_incident_event(
        self,
        *,
        incident_id: str,
        event_type: str,
        tenant_id: str,
        actor: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> IncidentEvent:
        tenant_id = require_tenant_id(tenant_id)
        ensure_tenant_schema_ready(self.db)

        event_id = _new_id()
        now = _now()
        record = {
            "id": event_id,
            "incident_id": incident_id,
            "event_type": event_type,
            "actor": actor,
            "metadata": metadata or {},
            "created_at": now,
            "tenant_id": tenant_id,
        }
        with write_transaction(self.db, operation="create_incident_event") as conn:
            conn.execute(
                """
                INSERT INTO incident_events (
                    id, incident_id, event_type, actor, metadata, created_at,
                    tenant_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["id"],
                    record["incident_id"],
                    record["event_type"],
                    record["actor"],
                    _json_dumps(record["metadata"]),
                    record["created_at"],
                    record["tenant_id"],
                ),
            )
        return self._incident_event_from_row(record)

    def list_incident_events(
        self, incident_id: str, *, tenant_id: str
    ) -> list[IncidentEvent]:
        """List events for a tenant-owned incident (both sides checked)."""
        tenant_id = require_tenant_id(tenant_id)
        with self.db.transaction() as conn:
            if not _has_tenant_column(conn, "incident_events") or not _has_tenant_column(
                conn, "incidents"
            ):
                return []
            rows = conn.execute(
                "SELECT e.* FROM incident_events e "
                "JOIN incidents i ON i.id = e.incident_id AND i.tenant_id = e.tenant_id "
                "WHERE e.incident_id = ? AND e.tenant_id = ? "
                "ORDER BY e.created_at ASC",
                (incident_id, tenant_id),
            ).fetchall()
            return [self._incident_event_from_row(row) for row in rows]

    # Sentry webhook receipts

    def get_sentry_receipt_by_request_id(self, request_id: str) -> dict[str, Any] | None:
        """Return a webhook receipt by Request-ID, regardless of tenant.

        Request-IDs are globally unique per delivery, so tenant scoping is not
        required for the lookup.
        """
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM sentry_webhook_receipts WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def get_sentry_receipt_by_identity(
        self,
        *,
        installation_id: str,
        issue_id: str,
        event_id: str,
    ) -> dict[str, Any] | None:
        """Return a webhook receipt by external Sentry issue/event identity."""
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM sentry_webhook_receipts "
                "WHERE sentry_installation_id = ? AND sentry_issue_id = ? "
                "AND sentry_event_id = ?",
                (installation_id, issue_id, event_id),
            ).fetchone()
            return dict(row) if row is not None else None

    def get_sentry_receipt_for_incident(
        self, *, incident_id: str, tenant_id: str
    ) -> dict[str, Any] | None:
        """Return the tenant-owned webhook receipt for an incident."""
        tenant_id = require_tenant_id(tenant_id)
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM sentry_webhook_receipts "
                "WHERE incident_id = ? AND tenant_id = ? "
                "ORDER BY received_at DESC LIMIT 1",
                (incident_id, tenant_id),
            ).fetchone()
            return dict(row) if row is not None else None

    def create_sentry_receipt(
        self,
        *,
        tenant_id: str,
        request_id: str,
        sentry_installation_id: str,
        sentry_issue_id: str,
        sentry_event_id: str | None,
        sentry_action: str,
        sentry_resource: str,
        incident_id: str | None,
        status: str,
    ) -> None:
        """Insert one webhook receipt inside the caller's write transaction."""
        tenant_id = require_tenant_id(tenant_id)
        event_id = sentry_event_id if sentry_event_id else ""
        with write_transaction(self.db, operation="create_sentry_receipt") as conn:
            conn.execute(
                """
                INSERT INTO sentry_webhook_receipts (
                    id, request_id, sentry_installation_id, sentry_issue_id,
                    sentry_event_id, sentry_action, sentry_resource,
                    incident_id, tenant_id, received_at, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _new_id(),
                    request_id,
                    sentry_installation_id,
                    sentry_issue_id,
                    event_id,
                    sentry_action,
                    sentry_resource,
                    incident_id,
                    tenant_id,
                    _now(),
                    status,
                ),
            )

    def update_sentry_receipt(
        self,
        *,
        request_id: str,
        status: str | None = None,
        incident_id: str | None = None,
    ) -> None:
        """Update a receipt's status and, optionally, its incident reference."""
        fields: list[str] = []
        params: list[Any] = []
        if status is not None:
            fields.append("status = ?")
            params.append(status)
        if incident_id is not None:
            fields.append("incident_id = ?")
            params.append(incident_id)
        if not fields:
            return
        params.append(request_id)
        with write_transaction(self.db, operation="update_sentry_receipt") as conn:
            conn.execute(
                f"UPDATE sentry_webhook_receipts SET {', '.join(fields)} "
                "WHERE request_id = ?",
                params,
            )

    # Investigation execution events

    def create_execution_event(
        self,
        *,
        investigation_id: str,
        incident_id: str,
        tenant_id: str,
        event_type: str,
        stage: str,
        status: str,
        duration_ms: int | None = None,
        summary: str | None = None,
        metadata: dict[str, Any] | None = None,
        evidence_ids: list[str] | None = None,
        dedupe_key: str | None = None,
    ) -> InvestigationExecutionEvent:
        """Append one factual event for a tenant-owned investigation.

        Sequence is allocated inside a write transaction, and the optional
        dedupe key makes a repeated workflow observation idempotent. Events are
        never updated in place, so a failed attempt followed by a successful
        retry remains visible as two real attempts.
        """
        tenant_id = require_tenant_id(tenant_id)
        ensure_tenant_schema_ready(self.db)

        with write_transaction(self.db, operation="create_execution_event") as conn:
            if dedupe_key is not None:
                existing = conn.execute(
                    "SELECT * FROM investigation_execution_events "
                    "WHERE investigation_id = ? AND tenant_id = ? AND dedupe_key = ?",
                    (investigation_id, tenant_id, dedupe_key),
                ).fetchone()
                if existing is not None:
                    return self._execution_event_from_row(existing)

            owner = conn.execute(
                "SELECT v.incident_id FROM investigations v "
                "JOIN incidents i ON i.id = v.incident_id AND i.tenant_id = v.tenant_id "
                "WHERE v.id = ? AND v.tenant_id = ? AND v.incident_id = ?",
                (investigation_id, tenant_id, incident_id),
            ).fetchone()
            if owner is None:
                raise ValueError("investigation is not owned by tenant")

            next_sequence = conn.execute(
                "SELECT COALESCE(MAX(sequence), 0) + 1 FROM "
                "investigation_execution_events WHERE investigation_id = ?",
                (investigation_id,),
            ).fetchone()[0]
            record = {
                "id": _new_id(),
                "investigation_id": investigation_id,
                "incident_id": incident_id,
                "tenant_id": tenant_id,
                "sequence": int(next_sequence),
                "event_type": event_type,
                "stage": stage,
                "status": status,
                "occurred_at": _now(),
                "duration_ms": duration_ms,
                "summary": summary,
                "metadata": metadata or {},
                "evidence_ids": evidence_ids or [],
                "dedupe_key": dedupe_key,
            }
            conn.execute(
                """
                INSERT INTO investigation_execution_events (
                    id, investigation_id, incident_id, tenant_id, sequence,
                    event_type, stage, status, occurred_at, duration_ms, summary,
                    metadata, evidence_ids, dedupe_key
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["id"],
                    record["investigation_id"],
                    record["incident_id"],
                    record["tenant_id"],
                    record["sequence"],
                    record["event_type"],
                    record["stage"],
                    record["status"],
                    record["occurred_at"],
                    record["duration_ms"],
                    record["summary"],
                    _json_dumps(record["metadata"]),
                    _json_dumps(record["evidence_ids"]),
                    record["dedupe_key"],
                ),
            )
        return self._execution_event_from_row(record)

    def list_execution_events(
        self,
        investigation_id: str,
        *,
        tenant_id: str,
        limit: int = 500,
    ) -> list[InvestigationExecutionEvent]:
        """Return events ordered by the persisted per-investigation sequence."""
        tenant_id = require_tenant_id(tenant_id)
        with self.db.transaction() as conn:
            if not _has_tenant_column(conn, "investigation_execution_events"):
                return []
            rows = conn.execute(
                "SELECT e.* FROM investigation_execution_events e "
                "JOIN investigations v ON v.id = e.investigation_id "
                "AND v.tenant_id = e.tenant_id "
                "JOIN incidents i ON i.id = v.incident_id "
                "AND i.tenant_id = v.tenant_id AND i.id = e.incident_id "
                "WHERE e.investigation_id = ? AND e.tenant_id = ? "
                "ORDER BY e.sequence ASC LIMIT ?",
                (investigation_id, tenant_id, limit),
            ).fetchall()
            return [self._execution_event_from_row(row) for row in rows]

    # Row converters

    def _incident_from_row(self, row: Any) -> Incident:
        data = dict(row) if not isinstance(row, dict) else dict(row)
        tenant_id = data.pop("tenant_id", None)
        obj = Incident(**data)
        obj._tenant_id = tenant_id
        return obj

    def _ticket_from_row(self, row: Any) -> Ticket:
        data = dict(row) if not isinstance(row, dict) else dict(row)
        tenant_id = data.pop("tenant_id", None)
        obj = Ticket(**data)
        obj._tenant_id = tenant_id
        return obj

    def _investigation_from_row(self, row: Any) -> Investigation:
        data = dict(row) if not isinstance(row, dict) else dict(row)
        data["report"] = _json_loads(data.get("report"))
        data.setdefault("thread_id", None)
        data.setdefault("workflow_status", None)
        data.setdefault("last_error", None)
        data.setdefault("planner_used", None)
        data.setdefault("planner_status", None)
        data.setdefault("planner_error", None)
        if data["planner_used"] is not None:
            data["planner_used"] = bool(data["planner_used"])
        tenant_id = data.pop("tenant_id", None)
        obj = Investigation(**data)
        obj._tenant_id = tenant_id
        return obj

    def _evidence_from_row(self, row: Any) -> Evidence:
        data = dict(row) if not isinstance(row, dict) else dict(row)
        data["content"] = _json_loads(data.get("content"))
        data["metadata"] = _json_loads(data.get("metadata")) or {}
        tenant_id = data.pop("tenant_id", None)
        obj = Evidence(**data)
        obj._tenant_id = tenant_id
        return obj

    def _approval_from_row(self, row: Any) -> Approval:
        data = dict(row) if not isinstance(row, dict) else dict(row)
        tenant_id = data.pop("tenant_id", None)
        obj = Approval(**data)
        obj._tenant_id = tenant_id
        return obj

    def _resolution_from_row(self, row: Any) -> Resolution:
        data = dict(row) if not isinstance(row, dict) else dict(row)
        tenant_id = data.pop("tenant_id", None)
        obj = Resolution(**data)
        obj._tenant_id = tenant_id
        return obj

    def _incident_event_from_row(self, row: Any) -> IncidentEvent:
        data = dict(row) if not isinstance(row, dict) else dict(row)
        data["metadata"] = _json_loads(data.get("metadata")) or {}
        tenant_id = data.pop("tenant_id", None)
        obj = IncidentEvent(**data)
        obj._tenant_id = tenant_id
        return obj

    def _execution_event_from_row(self, row: Any) -> InvestigationExecutionEvent:
        data = dict(row) if not isinstance(row, dict) else dict(row)
        data.pop("dedupe_key", None)
        data["metadata"] = _json_loads(data.get("metadata")) or {}
        data["evidence_ids"] = _json_loads(data.get("evidence_ids")) or []
        tenant_id = data.pop("tenant_id", None)
        obj = InvestigationExecutionEvent(**data)
        obj._tenant_id = tenant_id
        return obj
