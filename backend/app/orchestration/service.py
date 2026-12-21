"""Orchestration service for end-to-end OpsPilot investigations."""

from __future__ import annotations

import inspect
import logging
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from typing import Any

from backend.app.agent import OpsPilotAgent
from backend.app.agent.models import InvestigationRequest
from backend.app.agent.tenant_checkpoints import TenantCheckpointerManager
from backend.app.agent.tenant_graph import TenantGraphManager
from backend.app.agent.thread_ownership import SqlThreadOwnershipResolver
from backend.app.auth.models import TenantContext
from backend.app.error_safety import (
    APPROVAL_RESUME_FAILED,
    INVESTIGATION_EXECUTION_FAILED,
    INVESTIGATION_INCOMPLETE,
    INVESTIGATION_PERSISTENCE_FAILED,
    PLANNER_EXECUTION_FAILED,
    RESUME_PERSISTENCE_FAILED,
    RESUME_STATE_UNAVAILABLE,
    safe_error_code,
)
from backend.app.incidents import IncidentService
from backend.app.incidents import execution_events as events
from backend.app.incidents.exceptions import (
    ApprovalNotFoundError,
    DuplicateRecordError,
    InvalidStateTransitionError,
    MissingTenantContextError,
)
from backend.app.incidents.models import InvestigationStatus
from backend.app.incidents.persistence import require_tenant_id
from backend.app.orchestration.exceptions import (
    AIServiceUnavailableError,
    InvestigationResumeError,
    InvestigationStartError,
)
from backend.app.orchestration.schemas import (
    InvestigationApprovalResponse,
    InvestigationStartRequest,
    InvestigationStartResponse,
)
from backend.app.storage.settings import get_storage_settings
from backend.app.tenant_registry import (
    TenantRegistry,
    TenantRegistryUnavailableError,
)

ACTIVE_WORKFLOW_STATUSES = {"created", "running", "awaiting_approval", "resuming"}

logger = logging.getLogger("opspilot.investigation_timeline")


def _new_attempt_id() -> str:
    """Return a fresh identifier for one graph invocation attempt."""
    return f"attempt-{uuid.uuid4().hex}"


def _checkpoint_path_from_env() -> str | None:
    raw = os.getenv("OPSPILOT_CHECKPOINT_DB", "").strip()
    return raw or None


def _derive_registry_db_path(
    incident_service: Any, db_path: str | None = None
) -> str:
    """Derive the authoritative tenant registry database path.

    The registry shares the application database that stores investigations,
    ensuring a single source of truth for tenant lifecycle.
    """
    if incident_service is not None:
        database = getattr(incident_service, "database", None)
        if database is not None:
            derived = getattr(database, "db_path", None)
            if derived:
                return str(derived)
    return db_path or get_storage_settings().app_db_path


def _ensure_tenant_registry(
    service: Any,
    graph_manager: TenantGraphManager | None = None,
) -> TenantRegistry:
    """Ensure the orchestration service has an authoritative tenant registry.

    Fails closed if the registry is missing, unreadable, or has an
    unsupported schema.  The registry is shared between the service and the
    graph manager so lifecycle enforcement is consistent across both.
    """
    registry_db_path = _derive_registry_db_path(
        getattr(service, "incident_service", None),
        getattr(service, "db_path", None),
    )
    tenant_registry = TenantRegistry(db_path=registry_db_path)
    _validate_tenant_registry(tenant_registry)
    service.tenant_registry = tenant_registry
    if graph_manager is not None and getattr(
        graph_manager, "_tenant_registry", None
    ) is None:
        graph_manager._tenant_registry = tenant_registry
    return tenant_registry


def _validate_tenant_registry(registry: TenantRegistry) -> None:
    """Validate the tenant registry at initialization time.

    Fails closed if the registry is missing, unreadable, or has an
    unsupported schema.  The registry is the single authoritative source
    for tenant lifecycle status; there is no implicit fallback to
    ``tenant_registry=None``.
    """
    import sqlite3

    db_path = Path(registry.db_path)
    if not db_path.exists():
        raise TenantRegistryUnavailableError(
            f"tenant registry database not found: {db_path}"
        )

    try:
        resolved = db_path.resolve()
        if os.name == "nt":
            uri = f"file:///{resolved.as_posix()}?mode=ro"
        else:
            uri = f"{resolved.as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "tenants" not in tables:
                raise TenantRegistryUnavailableError(
                    "tenant registry is missing the required tenants table"
                )
            columns = {
                r[1] for r in conn.execute("PRAGMA table_info(tenants)").fetchall()
            }
            if not {"id", "status"}.issubset(columns):
                raise TenantRegistryUnavailableError(
                    "tenant registry tenants table is missing required columns (id, status)"
                )
        finally:
            conn.close()
    except TenantRegistryUnavailableError:
        raise
    except sqlite3.Error as exc:
        raise TenantRegistryUnavailableError(
            f"tenant registry unreadable: {exc}"
        ) from exc



def _accepts_keyword(method: Any, name: str) -> bool:
    try:
        parameters = inspect.signature(method).parameters
    except (TypeError, ValueError):
        return True
    if name in parameters:
        return True
    return any(parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values())


class InvestigationOrchestrationService:
    """Coordinate incident, agent, approval, and persistence workflows."""

    def __init__(
        self,
        *,
        incident_service: IncidentService | None = None,
        service: IncidentService | None = None,
        database: Any = None,
        db_path: str | None = None,
        repository: Any = None,
        checkpoint_db_path: str | None = None,
        checkpoint_path: str | None = None,
        checkpoint_db: str | None = None,
        checkpointer: Any = None,
        in_memory: bool = False,
        agent: Any = None,
        llm_provider: Any = None,
        retrieval_engine: Any = None,
        rag_service: Any = None,
        search_engine: Any = None,
        ai_runtime: Any = None,
        sentry_enrichment: Any = None,
        **kwargs: Any,
    ) -> None:
        incident_service = incident_service or service
        if incident_service is not None:
            self.incident_service = incident_service
        else:
            self.incident_service = IncidentService(
                database=database, db_path=db_path, repository=repository
            )

        self._owned_checkpointer = None
        self.graph_manager: TenantGraphManager | None = None
        resolved_checkpoint = (
            checkpoint_db_path
            or checkpoint_path
            or checkpoint_db
            or kwargs.get("checkpoint_db_path")
        )
        if resolved_checkpoint is None:
            resolved_checkpoint = kwargs.get("checkpoint_path") or kwargs.get("checkpoint_db")
        if resolved_checkpoint is None:
            resolved_checkpoint = _checkpoint_path_from_env()

        # Derive the per-tenant checkpoint root directory.  An explicit
        # checkpoint DB path's parent directory is used when provided; otherwise
        # the configured checkpoint directory (OPSPILOT_CHECKPOINT_DIR or
        # data/checkpoints) is used.
        if resolved_checkpoint is not None:
            checkpoint_dir = str(Path(resolved_checkpoint).parent)
        else:
            checkpoint_dir = get_storage_settings().checkpoint_dir

        if agent is not None:
            self.agent = agent
            self.checkpointer = getattr(agent, "checkpointer", None)
            self.graph_manager = getattr(agent, "graph_manager", None)
            # Even when a preconstructed agent is supplied, lifecycle
            # enforcement must not be bypassed silently.  Ensure an
            # authoritative tenant registry exists and propagate it to the
            # graph manager if it lacks one.
            _ensure_tenant_registry(service=self, graph_manager=self.graph_manager)
            # If the agent has no graph manager, create one with the registry
            if self.graph_manager is None:
                checkpointer_manager = TenantCheckpointerManager(root_dir=checkpoint_dir)
                self.graph_manager = TenantGraphManager(
                    checkpointer_manager=checkpointer_manager,
                    tenant_registry=self.tenant_registry,
                )
                # Propagate back to the agent so it uses tenant-isolated graphs
                self.agent.graph_manager = self.graph_manager
        else:
            # Per-tenant checkpointer manager: each tenant receives its own
            # SQLite checkpoint database under the shared root directory.
            checkpointer_manager = TenantCheckpointerManager(root_dir=checkpoint_dir)

            # Construct and validate the authoritative tenant registry. The
            # registry reads from the same application database that stores
            # investigations, ensuring a single source of truth for tenant
            # lifecycle.  Production assembly always supplies a registry;
            # there is no implicit fallback to tenant_registry=None.
            _ensure_tenant_registry(service=self, graph_manager=None)

            self.graph_manager = TenantGraphManager(
                checkpointer_manager=checkpointer_manager,
                tenant_registry=self.tenant_registry,
            )

            if checkpointer is not None:
                self.checkpointer = checkpointer
            elif in_memory:
                self.checkpointer = None
            else:
                from backend.app.agent.checkpointer import SQLiteCheckpointer

                manager = SQLiteCheckpointer(resolved_checkpoint)
                self.checkpointer = manager.open()
                self._owned_checkpointer = manager
            self.agent = OpsPilotAgent(
                llm_provider=llm_provider,
                retrieval_engine=retrieval_engine or search_engine,
                rag_service=rag_service,
                checkpointer=self.checkpointer,
                in_memory=self.checkpointer is None,
                thread_ownership_resolver=SqlThreadOwnershipResolver(
                    self.incident_service.database
                ),
                graph_manager=self.graph_manager,
            )
            if self.checkpointer is None:
                self.checkpointer = getattr(self.agent, "checkpointer", None)

        self.llm_provider = llm_provider
        self.retrieval_engine = retrieval_engine or search_engine
        self.rag_service = rag_service
        # Explicit runtime marker from the application lifespan. Tests that
        # inject a provider/agent never set this and keep working unchanged.
        self.ai_runtime = ai_runtime
        # Optional Sentry diagnostic enrichment, wired from server-side
        # configuration. When None, investigations behave exactly as before.
        self.sentry_enrichment = sentry_enrichment

    def _ensure_ai_available(self) -> None:
        """Refuse new investigations when the configured runtime is not ready."""
        runtime = getattr(self, "ai_runtime", None)
        if runtime is None:
            return
        if getattr(runtime, "ready", False):
            return
        message = getattr(runtime, "unavailable_message", None)
        raise AIServiceUnavailableError(
            message() if callable(message) else "AI runtime is not available"
        )

    def close(self) -> None:
        if self._owned_checkpointer is not None:
            try:
                self._owned_checkpointer.close()
            except Exception:
                pass
            self._owned_checkpointer = None
        graph_manager = getattr(self, "graph_manager", None)
        if graph_manager is not None and hasattr(graph_manager, "close_all"):
            try:
                graph_manager.close_all()
            except Exception:
                pass
        agent = getattr(self, "agent", None)
        if agent is not None and hasattr(agent, "close"):
            try:
                agent.close()
            except Exception:
                pass

    def _thread_id(self) -> str:
        return f"thread-{uuid.uuid4().hex}"

    @staticmethod
    def _report_state(state: dict[str, Any]) -> tuple[bool, str]:
        """Return (report_is_valid, generation_status) for a graph state."""
        report = (state or {}).get("investigation_report")
        if not isinstance(report, dict):
            return False, "missing"
        valid = bool(report.get("valid", False)) and bool(report.get("citation_valid", False))
        return valid, str(report.get("generation_status") or "unknown")

    def _incident_context(self, incident: Any) -> str:
        return (
            f"Incident: {getattr(incident, 'incident_number', '')} "
            f"({getattr(incident, 'id', '')})\n"
            f"Title: {getattr(incident, 'title', '')}\n"
            f"Severity: {getattr(incident, 'severity', '')}\n"
            f"Priority: {getattr(incident, 'priority', '')}\n"
            f"Status: {getattr(incident, 'status', '')}\n"
            f"Environment: {getattr(incident, 'environment', '')}\n"
            f"Service: {getattr(incident, 'service_name', '')}\n"
            f"Description: {getattr(incident, 'description', '') or ''}"
        )

    @staticmethod
    def _planner_fields(state: dict[str, Any]) -> dict[str, Any]:
        """Extract the planner status written by the graph, sanitized for storage.

        Only the finite status vocabulary and one stable error code are persisted.
        The planner's diagnostic message stays in the in-memory/checkpointed graph
        state; it never reaches a tenant-owned investigation record.
        """
        status = str((state or {}).get("planner_status") or "").strip()
        if not status:
            return {}
        had_error = bool(str((state or {}).get("planner_error") or "").strip())
        return {
            "planner_used": bool((state or {}).get("planner_used")),
            "planner_status": status[:40],
            "planner_error": PLANNER_EXECUTION_FAILED if had_error else None,
        }

    def _emit_event(
        self,
        investigation_id: str,
        *,
        tenant: TenantContext,
        event_type: str,
        stage: str,
        status: str,
        summary: str | None = None,
        metadata: dict[str, Any] | None = None,
        duration_ms: int | None = None,
        evidence_ids: list[str] | None = None,
        dedupe_key: str | None = None,
    ) -> None:
        """Persist an execution event without changing workflow behaviour."""
        try:
            self.incident_service.record_execution_event(
                investigation_id,
                tenant=tenant,
                event_type=event_type,
                stage=stage,
                status=status,
                summary=summary,
                metadata=metadata,
                duration_ms=duration_ms,
                evidence_ids=evidence_ids,
                dedupe_key=dedupe_key,
            )
        except Exception as exc:
            # Timeline persistence is observability, not a workflow precondition.
            # Keep the failure diagnosable without logging exception text,
            # metadata, prompts, credentials or a traceback.
            logger.warning(
                "Investigation execution event persistence failed: event_type=%s exception=%s",
                event_type,
                type(exc).__name__,
            )
            return

    def _event_recorder(self, investigation_id: str, *, tenant: TenantContext):
        def record(payload: dict[str, Any]) -> None:
            self._emit_event(investigation_id, tenant=tenant, **payload)

        return record

    def _prepare_request(self, incident: Any, payload: Any) -> InvestigationRequest:
        fallback_question = (
            f"Investigate incident {getattr(incident, 'incident_number', '')}: "
            f"{getattr(incident, 'title', '')}"
        ).strip()
        if isinstance(payload, InvestigationStartRequest):
            req = payload.to_agent_request(fallback_question)
        elif isinstance(payload, InvestigationRequest):
            req = payload.model_copy(deep=True)
        else:
            req = InvestigationStartRequest.model_validate(payload).to_agent_request(
                fallback_question
            )
        existing_context = req.incident_context
        generated = self._incident_context(incident)
        req.incident_context = (
            f"{existing_context}\n\n{generated}" if existing_context else generated
        )
        return req

    def _persist_evidence(
        self, investigation_id: str, state: dict[str, Any], *, tenant: TenantContext
    ) -> None:
        if not isinstance(tenant, TenantContext):
            raise MissingTenantContextError("tenant context is required")
        require_tenant_id(tenant.tenant_id)
        service = self.incident_service
        service.get_investigation(investigation_id, tenant=tenant)
        existing = service.list_evidence(investigation_id, tenant=tenant)
        existing_keys = {
            (getattr(item, "evidence_type", None), getattr(item, "source", None))
            for item in existing
        }

        diagnostic_results = state.get("diagnostic_results") or {}
        for tool, result in diagnostic_results.items():
            key = ("diagnostic", tool)
            if key in existing_keys:
                continue
            service.store_evidence(
                investigation_id,
                "diagnostic",
                tenant=tenant,
                source=tool,
                content=result,
                metadata={"tool": tool},
            )
            existing_keys.add(key)

        for item in state.get("retrieval_results") or []:
            if not isinstance(item, dict):
                item = getattr(item, "model_dump", lambda: item)()
                if not isinstance(item, dict):
                    item = {}
            chunk_id = item.get("chunk_id") or item.get("id")
            key = ("knowledge_base", chunk_id)
            if key in existing_keys:
                continue
            service.store_evidence(
                investigation_id,
                "knowledge_base",
                tenant=tenant,
                source=chunk_id,
                content=item,
                metadata={
                    "doc_id": item.get("doc_id"),
                    "title": item.get("title"),
                    "source_path": item.get("source_path"),
                },
            )
            existing_keys.add(key)

        correlation = state.get("correlation_results")
        if correlation:
            key = ("correlation", "incident_correlator")
            if key not in existing_keys:
                service.store_evidence(
                    investigation_id,
                    "correlation",
                    tenant=tenant,
                    source="incident_correlator",
                    content=correlation,
                    metadata={},
                )
                existing_keys.add(key)

    def _persist_resume_output(
        self, investigation_id: str, state: dict[str, Any], *, tenant: TenantContext
    ) -> None:
        if not isinstance(tenant, TenantContext):
            raise MissingTenantContextError("tenant context is required")
        require_tenant_id(tenant.tenant_id)
        self.incident_service.get_investigation(investigation_id, tenant=tenant)
        report = state.get("investigation_report")
        if report is not None:
            execution_status = (state or {}).get("execution_status", "pending")
            approval_status = (state or {}).get("approval_status", "")
            report_valid, _ = self._report_state(state or {})
            completed = execution_status in {
                "completed",
                "approved",
                "validated_report",
                "rejected",
            }
            if approval_status == "approved" and not report_valid:
                completed = False
            self.incident_service.persist_pending_report(
                investigation_id,
                report,
                tenant=tenant,
                status=(
                    InvestigationStatus.completed.value
                    if completed
                    else InvestigationStatus.failed.value
                ),
            )
        self._persist_evidence(investigation_id, state, tenant=tenant)

    def _mark_resume_failed(
        self,
        investigation_id: str,
        incident_id: str | None,
        principal: Any,
        decision: str,
        error_code: str,
        *,
        tenant: TenantContext,
        attempt_id: str | None = None,
    ) -> None:
        if not isinstance(tenant, TenantContext):
            raise MissingTenantContextError("tenant context is required")
        require_tenant_id(tenant.tenant_id)
        self.incident_service.update_investigation(
            investigation_id,
            workflow_status="resume_failed",
            last_error=error_code,
            tenant=tenant,
        )
        self._emit_event(
            investigation_id,
            tenant=tenant,
            event_type="workflow_resumed",
            stage=events.STAGE_RESUME,
            status=events.STATUS_FAILED,
            summary="Checkpoint-based workflow resumption failed.",
            metadata={
                "error_code": error_code,
                "decision": decision,
                "attempt_id": attempt_id,
            },
        )
        if incident_id:
            self.incident_service.record_incident_event(
                incident_id,
                "resume_failed",
                tenant=tenant,
                actor=getattr(principal, "subject", None),
                metadata={
                    "investigation_id": investigation_id,
                    "error": error_code,
                    "decision": decision,
                },
            )

    def start_investigation(
        self,
        incident_id: str,
        payload: Any,
        principal: Any = None,
        *,
        tenant: TenantContext,
    ) -> InvestigationStartResponse:
        # Tenant identity is validated before any runtime, database or agent
        # access. It is never inferred from the incident or the request body.
        if not isinstance(tenant, TenantContext):
            raise MissingTenantContextError("tenant context is required")
        require_tenant_id(tenant.tenant_id)
        self._ensure_ai_available()
        incident = self.incident_service.get_incident(incident_id, tenant=tenant)

        active = self.incident_service.has_active_investigation(
            incident_id, tenant=tenant
        )
        if active is not None:
            raise InvalidStateTransitionError(
                "an investigation is already active for this incident"
            )

        request = self._prepare_request(incident, payload)
        thread_id = self._thread_id()
        attempt_id = _new_attempt_id()

        try:
            investigation = self.incident_service.create_investigation(
                incident_id=incident_id,
                tenant=tenant,
                status=InvestigationStatus.started.value,
                workflow_status="created",
                thread_id=thread_id,
                execution_attempt_id=attempt_id,
                summary=None,
            )
        except DuplicateRecordError:
            raise InvalidStateTransitionError(
                "an investigation is already active for this incident"
            )

        self.incident_service.update_investigation(
            investigation.id,
            tenant=tenant,
            workflow_status="running",
            status=InvestigationStatus.running.value,
        )

        # Update incident lifecycle when valid.
        try:
            self.incident_service.transition_incident(
                incident_id, "investigating", tenant=tenant
            )
        except InvalidStateTransitionError:
            pass

        self.incident_service.record_incident_event(
            incident_id,
            "investigation_started",
            tenant=tenant,
            actor=getattr(principal, "subject", None),
            metadata={"investigation_id": investigation.id},
        )
        self._emit_event(
            investigation.id,
            tenant=tenant,
            event_type="investigation_received",
            stage=events.STAGE_RECEIVED,
            status=events.STATUS_COMPLETED,
            summary="Investigation accepted and queued for the workflow.",
            metadata={"thread_id": thread_id, "attempt_id": attempt_id},
            dedupe_key="investigation_received",
        )

        # Optional Sentry diagnostic enrichment: attaches Sentry event evidence
        # to the investigation before the graph runs. Enrichment is best effort
        # and never fails an investigation.
        if (
            self.sentry_enrichment is not None
            and getattr(incident, "source", None) == "sentry"
        ):
            try:
                self.sentry_enrichment.enrich(
                    investigation_id=investigation.id,
                    incident=incident,
                    tenant=tenant,
                    store_evidence=(
                        lambda evidence_type, source, content, metadata: (
                            self.incident_service.store_evidence(
                                investigation.id,
                                evidence_type,
                                tenant=tenant,
                                source=source,
                                content=content,
                                metadata=metadata,
                            )
                        )
                    ),
                )
            except Exception as exc:
                logger.warning("sentry enrichment failed: %s", type(exc).__name__)

        graph_started = perf_counter()
        try:
            # The verified tenant is forwarded explicitly: retrieval must never
            # have to re-derive scope from the request or from graph state.
            investigate_kwargs: dict[str, Any] = {
                "thread_id": thread_id,
                "tenant": tenant,
            }
            if _accepts_keyword(self.agent.investigate, "investigation_id"):
                investigate_kwargs["investigation_id"] = investigation.id
            if _accepts_keyword(self.agent.investigate, "event_recorder"):
                investigate_kwargs["event_recorder"] = self._event_recorder(
                    investigation.id, tenant=tenant
                )
            if _accepts_keyword(self.agent.investigate, "attempt_id"):
                investigate_kwargs["attempt_id"] = attempt_id
            state = self.agent.investigate(request, **investigate_kwargs)
        except Exception as exc:
            # Only a stable code is persisted; the exception text never is.
            error_code = safe_error_code(
                exc,
                stage="investigation_start",
                code=INVESTIGATION_EXECUTION_FAILED,
            )
            self._emit_event(
                investigation.id,
                tenant=tenant,
                event_type="workflow_finished",
                stage=events.STAGE_COMPLETION,
                status=events.STATUS_FAILED,
                summary="Investigation workflow failed during execution.",
                metadata={"error_code": error_code, "attempt_id": attempt_id},
                duration_ms=max(0, int((perf_counter() - graph_started) * 1000)),
                dedupe_key="workflow_finished:failed",
            )
            self.incident_service.update_investigation(
                investigation.id,
                tenant=tenant,
                workflow_status="failed",
                status=InvestigationStatus.failed.value,
                last_error=error_code,
                completed_at=datetime.now(timezone.utc).isoformat(),
            )
            self.incident_service.record_incident_event(
                incident_id,
                "investigation_failed",
                tenant=tenant,
                actor=getattr(principal, "subject", None),
                metadata={"investigation_id": investigation.id, "error": error_code},
            )
            raise InvestigationStartError("investigation execution failed")

        planner_fields = self._planner_fields(state or {})
        if planner_fields:
            self.incident_service.update_investigation(
                investigation.id, tenant=tenant, **planner_fields
            )

        interrupted = "__interrupt__" in (state or {})
        report = (state or {}).get("investigation_report")
        execution_status = (state or {}).get("execution_status", "pending")
        report_valid, report_status = self._report_state(state or {})

        if interrupted:
            try:
                if report is not None:
                    self.incident_service.persist_pending_report(
                        investigation.id,
                        report,
                        tenant=tenant,
                        status=InvestigationStatus.running.value,
                    )
                self._persist_evidence(investigation.id, state or {}, tenant=tenant)
            except Exception as exc:
                error_code = safe_error_code(
                    exc,
                    stage="result_persistence",
                    code=INVESTIGATION_PERSISTENCE_FAILED,
                )
                self.incident_service.update_investigation(
                    investigation.id,
                    tenant=tenant,
                    workflow_status="failed",
                    status=InvestigationStatus.failed.value,
                    last_error=error_code,
                    completed_at=datetime.now(timezone.utc).isoformat(),
                )
                self.incident_service.record_incident_event(
                    incident_id,
                    "investigation_failed",
                    tenant=tenant,
                    actor=getattr(principal, "subject", None),
                    metadata={
                        "investigation_id": investigation.id,
                        "error": error_code,
                    },
                )
                raise InvestigationStartError("investigation result persistence failed")
            approval = None
            approvals = self.incident_service.list_approvals(
                investigation_id=investigation.id, tenant=tenant
            )
            if approvals:
                approval = approvals[0]
            else:
                approval = self.incident_service.create_approval(
                    incident_id=incident_id,
                    tenant=tenant,
                    investigation_id=investigation.id,
                    approval_type="human_review",
                )
            self.incident_service.update_investigation(
                investigation.id,
                tenant=tenant,
                workflow_status="awaiting_approval",
                status=InvestigationStatus.running.value,
            )
            try:
                self.incident_service.transition_incident(
                    incident_id, "awaiting_approval", tenant=tenant
                )
            except InvalidStateTransitionError:
                pass
            self.incident_service.record_incident_event(
                incident_id,
                "human_review_requested",
                tenant=tenant,
                actor=getattr(principal, "subject", None),
                metadata={
                    "investigation_id": investigation.id,
                    "approval_id": getattr(approval, "id", None),
                },
            )
            self._emit_event(
                investigation.id,
                tenant=tenant,
                event_type="approval_pending",
                stage=events.STAGE_APPROVAL,
                status=events.STATUS_AWAITING_APPROVAL,
                summary="Approval request persisted for an authorized human decision.",
                metadata={
                    "approval_id": getattr(approval, "id", None),
                    "report_valid": report_valid,
                    "generation_status": report_status,
                    "attempt_id": attempt_id,
                },
                dedupe_key=f"approval_pending:{getattr(approval, 'id', 'unknown')}",
            )
            return InvestigationStartResponse(
                incident_id=incident_id,
                investigation_id=investigation.id,
                workflow_status="awaiting_approval",
                approval_status=getattr(approval, "status", "pending"),
                message=(
                    "investigation paused for human approval"
                    if report_valid
                    else "investigation paused for human approval after report generation "
                    f"failed ({report_status})"
                ),
                report_valid=report_valid,
                report_status=report_status,
            )

        # Synchronous completion/failure without interrupt.
        final_status = (
            "completed"
            if execution_status
            in {
                "completed",
                "approved",
                "validated_report",
            }
            else "failed"
        )
        if report is not None:
            self.incident_service.persist_pending_report(
                investigation.id,
                report,
                tenant=tenant,
                status=(
                    InvestigationStatus.completed.value
                    if final_status == "completed"
                    else InvestigationStatus.failed.value
                ),
            )
        self._persist_evidence(investigation.id, state or {}, tenant=tenant)
        workflow_status = "completed" if final_status == "completed" else "failed"
        self.incident_service.update_investigation(
            investigation.id,
            tenant=tenant,
            workflow_status=workflow_status,
            status=(
                InvestigationStatus.completed.value
                if final_status == "completed"
                else InvestigationStatus.failed.value
            ),
            last_error=(
                None
                if final_status == "completed"
                else (
                    INVESTIGATION_EXECUTION_FAILED
                    if (state or {}).get("error_details")
                    else INVESTIGATION_INCOMPLETE
                )
            ),
        )
        self.incident_service.record_incident_event(
            incident_id,
            "investigation_completed" if final_status == "completed" else "investigation_failed",
            tenant=tenant,
            actor=getattr(principal, "subject", None),
            metadata={"investigation_id": investigation.id},
        )
        self._emit_event(
            investigation.id,
            tenant=tenant,
            event_type="workflow_finished",
            stage=events.STAGE_COMPLETION,
            status=(
                events.STATUS_COMPLETED
                if final_status == "completed"
                else events.STATUS_FAILED
            ),
            summary=(
                "Investigation workflow completed."
                if final_status == "completed"
                else "Investigation workflow did not complete."
            ),
            metadata={
                "execution_status": execution_status,
                "report_valid": report_valid,
                "generation_status": report_status,
                "attempt_id": attempt_id,
            },
            duration_ms=max(0, int((perf_counter() - graph_started) * 1000)),
            dedupe_key=f"workflow_finished:{final_status}",
        )
        return InvestigationStartResponse(
            incident_id=incident_id,
            investigation_id=investigation.id,
            workflow_status=workflow_status,
            approval_status=None,
            message=(
                "investigation completed" if final_status == "completed" else "investigation failed"
            ),
            report_valid=report_valid,
            report_status=report_status,
        )

    def get_investigation(
        self, investigation_id: str, *, tenant: TenantContext
    ) -> Any:
        """Return a tenant-owned investigation or the same not-found result.

        The tenant comes only from the verified invocation context and is
        validated before any database access. A foreign record is a not-found
        record: the repository predicate filters it out, so no response can
        reveal its existence.
        """
        if not isinstance(tenant, TenantContext):
            raise MissingTenantContextError("tenant context is required")
        require_tenant_id(tenant.tenant_id)
        return self.incident_service.get_investigation(
            investigation_id, tenant=tenant
        )

    def get_approval(
        self, approval_id: str, *, tenant: TenantContext
    ) -> Any:
        """Return a tenant-owned approval by ID, or ``None``.

        Foreign and nonexistent approval IDs both return ``None``. Tenant
        identity is never derived from the approval, its parent investigation
        or its incident.
        """
        if not isinstance(tenant, TenantContext):
            raise MissingTenantContextError("tenant context is required")
        require_tenant_id(tenant.tenant_id)
        try:
            return self.incident_service.get_approval(approval_id, tenant=tenant)
        except ApprovalNotFoundError:
            return None

    def get_approval_for_investigation(
        self, investigation_id: str, *, tenant: TenantContext
    ) -> Any:
        """Return the tenant-owned approval of a tenant-owned investigation.

        The investigation is loaded first with the invocation tenant, then the
        approval list is tenant-scoped and joined to both its incident and its
        investigation. A final explicit consistency check means an approval
        whose investigation or incident does not match the requested parent is
        rejected even if a lower layer ever regressed.
        """
        if not isinstance(tenant, TenantContext):
            raise MissingTenantContextError("tenant context is required")
        require_tenant_id(tenant.tenant_id)
        investigation = self.get_investigation(investigation_id, tenant=tenant)
        incident_id = getattr(investigation, "incident_id", None)
        approvals = self.incident_service.list_approvals(
            investigation_id=investigation_id, tenant=tenant
        )
        for approval in approvals:
            if getattr(approval, "investigation_id", None) != investigation_id:
                continue
            if getattr(approval, "incident_id", None) != incident_id:
                continue
            return approval
        return None

    def approve_investigation(
        self,
        investigation_id: str,
        decision: str,
        reason: str | None = None,
        principal: Any = None,
        *,
        tenant: TenantContext,
    ) -> InvestigationApprovalResponse:
        if not isinstance(tenant, TenantContext):
            raise MissingTenantContextError("tenant context is required")
        tenant_id = require_tenant_id(tenant.tenant_id)
        investigation = self.incident_service.get_investigation(
            investigation_id, tenant=tenant
        )
        incident_id = getattr(investigation, "incident_id", None)
        if investigation.workflow_status not in {"awaiting_approval", "resume_failed"}:
            raise InvalidStateTransitionError("investigation is not awaiting approval")

        approvals = self.incident_service.list_approvals(
            investigation_id=investigation_id, tenant=tenant
        )
        # Parent consistency: the approval must point at the investigation being
        # decided and at that investigation's incident, all under one tenant.
        approval = next(
            (
                item
                for item in approvals
                if getattr(item, "investigation_id", None) == investigation_id
                and getattr(item, "incident_id", None) == incident_id
            ),
            None,
        )
        if approval is None:
            raise InvalidStateTransitionError("no pending approval found")
        if getattr(approval, "status", None) != "pending":
            # Allow retry of a previously recorded decision after resume failure.
            recorded_decision = (
                "approved" if getattr(approval, "status", "") == "approved" else "rejected"
            )
            if recorded_decision != decision:
                raise InvalidStateTransitionError("conflicting approval decision")
            if investigation.workflow_status not in {"resume_failed", "awaiting_approval"}:
                raise InvalidStateTransitionError("approval decision has already been processed")
        else:
            self.incident_service.record_approval(
                approval.id,
                decision,
                tenant=tenant,
                decided_by=getattr(principal, "subject", None),
                reason=reason,
            )
            # Record the decision even if the graph resume later fails: the
            # approval itself is durable and remains traceable.
            self.incident_service.record_incident_event(
                incident_id,
                ("approval_approved" if decision == "approved" else "approval_rejected"),
                tenant=tenant,
                actor=getattr(principal, "subject", None),
                metadata={
                    "investigation_id": investigation_id,
                    "decision": decision,
                    "reason": reason,
                },
            )

        self._emit_event(
            investigation_id,
            tenant=tenant,
            event_type="approval_decision",
            stage=events.STAGE_APPROVAL,
            status=events.STATUS_COMPLETED,
            summary=f"Human decision recorded: {decision}.",
            metadata={
                "approval_id": approval.id,
                "decision": decision,
                "decided_by": getattr(principal, "subject", None),
                "reason": reason,
            },
            dedupe_key=f"approval_decision:{approval.id}:{decision}",
        )

        # Concurrency-safe claim: only one caller can move an investigation
        # into resuming. A resume_failed investigation may be retried with the
        # same recorded decision; two concurrent retries cannot both win.
        retrying_after_failure = investigation.workflow_status == "resume_failed"
        with self.incident_service.database.transaction() as conn:
            cur = conn.execute(
                "UPDATE investigations SET workflow_status = ?, updated_at = ? "
                "WHERE id = ? AND tenant_id = ? AND workflow_status IN (?, ?)",
                (
                    "resuming",
                    datetime.now(timezone.utc).isoformat(),
                    investigation_id,
                    tenant_id,
                    "awaiting_approval",
                    "resume_failed",
                ),
            )
            if cur.rowcount == 0:
                row = conn.execute(
                    "SELECT workflow_status FROM investigations "
                    "WHERE id = ? AND tenant_id = ?",
                    (investigation_id, tenant_id),
                ).fetchone()
                status = row["workflow_status"] if row else None
                if status == "resuming":
                    raise InvalidStateTransitionError("investigation is already being resumed")
                raise InvalidStateTransitionError("investigation is not awaiting approval")

        # The first approval resume continues the start attempt, so a replayed
        # human-review interruption is still deduplicated. A genuine retry
        # after a failed resume gets a new attempt identifier, so failed stages
        # and their successful retries remain distinct observations.
        resume_attempt_id = investigation.execution_attempt_id
        if retrying_after_failure or not resume_attempt_id:
            resume_attempt_id = _new_attempt_id()
            try:
                self.incident_service.update_investigation(
                    investigation_id,
                    tenant=tenant,
                    execution_attempt_id=resume_attempt_id,
                )
            except Exception as exc:
                error_code = safe_error_code(
                    exc, stage="approval_resume", code=APPROVAL_RESUME_FAILED
                )
                self._mark_resume_failed(
                    investigation_id,
                    incident_id,
                    principal,
                    decision,
                    error_code,
                    tenant=tenant,
                    attempt_id=resume_attempt_id,
                )
                raise InvestigationResumeError("workflow resume state persistence failed")

        self._emit_event(
            investigation_id,
            tenant=tenant,
            event_type="workflow_resumed",
            stage=events.STAGE_RESUME,
            status=events.STATUS_RESUMING,
            summary="Resuming the investigation from its persisted checkpoint.",
            metadata={
                "approval_id": approval.id,
                "decision": decision,
                "attempt_id": resume_attempt_id,
            },
        )

        thread_id = getattr(investigation, "thread_id", None)
        if not thread_id:
            self._mark_resume_failed(
                investigation_id,
                incident_id,
                principal,
                decision,
                RESUME_STATE_UNAVAILABLE,
                tenant=tenant,
                attempt_id=resume_attempt_id,
            )
            raise InvestigationResumeError("missing workflow thread id")

        try:
            resume_kwargs: dict[str, Any] = {
                "thread_id": thread_id,
                "decision": decision,
                "tenant": tenant,
            }
            if _accepts_keyword(self.agent.resume, "reviewer_comment"):
                resume_kwargs["reviewer_comment"] = reason
            if _accepts_keyword(self.agent.resume, "event_recorder"):
                resume_kwargs["event_recorder"] = self._event_recorder(
                    investigation_id, tenant=tenant
                )
            if _accepts_keyword(self.agent.resume, "attempt_id"):
                resume_kwargs["attempt_id"] = resume_attempt_id
            state = self.agent.resume(**resume_kwargs)
        except Exception as exc:
            self._mark_resume_failed(
                investigation_id,
                incident_id,
                principal,
                decision,
                safe_error_code(exc, stage="approval_resume", code=APPROVAL_RESUME_FAILED),
                tenant=tenant,
                attempt_id=resume_attempt_id,
            )
            raise InvestigationResumeError("workflow resume failed")

        try:
            execution_status = (state or {}).get("execution_status", "pending")
            approval_status = (state or {}).get("approval_status", decision)
            report_valid, report_status = self._report_state(state or {})
            self._emit_event(
                investigation_id,
                tenant=tenant,
                event_type="workflow_resumed",
                stage=events.STAGE_RESUME,
                status=events.STATUS_COMPLETED,
                summary="Workflow resumed from the persisted checkpoint.",
                metadata={
                    "approval_id": approval.id,
                    "decision": decision,
                    "execution_status": execution_status,
                    "report_valid": report_valid,
                    "generation_status": report_status,
                    "attempt_id": resume_attempt_id,
                },
            )
            self._persist_resume_output(investigation_id, state or {}, tenant=tenant)
        except Exception as exc:
            self._mark_resume_failed(
                investigation_id,
                incident_id,
                principal,
                decision,
                safe_error_code(
                    exc, stage="result_persistence", code=RESUME_PERSISTENCE_FAILED
                ),
                tenant=tenant,
                attempt_id=resume_attempt_id,
            )
            raise InvestigationResumeError("workflow result persistence failed")

        completed = execution_status in {
            "completed",
            "approved",
            "validated_report",
            "rejected",
        }
        if approval_status == "approved" and not report_valid:
            # Defence in depth: an approved but invalid report never counts as
            # a successful investigation, even if an older checkpoint said so.
            completed = False
        final_workflow_status = "completed" if completed else "failed"
        last_error = None
        if final_workflow_status == "failed":
            if approval_status == "approved" and not report_valid:
                # Application-controlled text only: the generation status is a
                # finite vocabulary, never exception or provider content.
                last_error = (
                    "investigation report is not valid "
                    f"(generation_status={report_status}); approval recorded without completion"
                )
            else:
                last_error = "investigation did not complete"
        self.incident_service.update_investigation(
            investigation_id,
            tenant=tenant,
            workflow_status=final_workflow_status,
            status=(
                InvestigationStatus.completed.value
                if final_workflow_status == "completed"
                else InvestigationStatus.failed.value
            ),
            last_error=last_error,
        )

        # Incident returns to investigating after review; never auto-resolve.
        try:
            self.incident_service.transition_incident(
                incident_id, "investigating", tenant=tenant
            )
        except InvalidStateTransitionError:
            pass

        self.incident_service.record_incident_event(
            incident_id,
            "workflow_resumed",
            tenant=tenant,
            actor=getattr(principal, "subject", None),
            metadata={"investigation_id": investigation_id},
        )
        self.incident_service.record_incident_event(
            incident_id,
            (
                "investigation_completed"
                if final_workflow_status == "completed"
                else "investigation_failed"
            ),
            tenant=tenant,
            actor=getattr(principal, "subject", None),
            metadata={"investigation_id": investigation_id},
        )
        self._emit_event(
            investigation_id,
            tenant=tenant,
            event_type="workflow_finished",
            stage=events.STAGE_COMPLETION,
            status=(
                events.STATUS_COMPLETED
                if final_workflow_status == "completed"
                else events.STATUS_FAILED
            ),
            summary=(
                "Investigation workflow completed after human review."
                if final_workflow_status == "completed"
                else "Investigation workflow did not complete after human review."
            ),
            metadata={
                "approval_id": approval.id,
                "decision": decision,
                "execution_status": execution_status,
                "report_valid": report_valid,
                "generation_status": report_status,
                "attempt_id": resume_attempt_id,
            },
            dedupe_key=f"workflow_finished:{approval.id}:{final_workflow_status}",
        )

        return InvestigationApprovalResponse(
            investigation_id=investigation_id,
            incident_id=incident_id,
            workflow_status=final_workflow_status,
            approval_status=approval_status,
            message=(
                "investigation resumed"
                if final_workflow_status == "completed"
                else "investigation resumed but did not complete"
            ),
            result={
                "execution_status": execution_status,
                "report_valid": report_valid,
                "generation_status": report_status,
            },
            report_valid=report_valid,
            report_status=report_status,
        )

    start = start_investigation
    resume = approve_investigation
    decide = approve_investigation
    retry_resume = approve_investigation


OrchestrationService = InvestigationOrchestrationService
