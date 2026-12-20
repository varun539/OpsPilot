"""Provider failure semantics for the investigation workflow (Phase 21.1).

All providers here are deterministic mocks: no network access is performed.
"""

from __future__ import annotations

from typing import Any

import pytest
from conftest import TEST_TENANT_ID, TEST_TENANT_SUBJECT, provision_tenant_database

from backend.app.agent.models import InvestigationPlan
from backend.app.auth.models import TenantContext
from backend.app.incidents import IncidentService
from backend.app.llm.base import LLMResult, LLMUsage
from backend.app.llm.exceptions import (
    LLMIncompleteOutputError,
    LLMRefusalError,
    LLMResponseError,
    LLMTimeoutError,
)
from backend.app.orchestration.schemas import InvestigationStartRequest
from backend.app.orchestration.service import InvestigationOrchestrationService
from backend.app.rag.generator import RAGService
from backend.app.rag.models import InvestigationReport

EVIDENCE_CHUNK_ID = "KB-008::chunk::0000::tok::0000"

TENANT = TenantContext(tenant_id=TEST_TENANT_ID, actor_subject=TEST_TENANT_SUBJECT)


class FakeRetrieval:
    """Minimal retrieval engine returning one deterministic chunk."""

    def __init__(self, chunk_id: str = EVIDENCE_CHUNK_ID) -> None:
        self.chunk_id = chunk_id
        self.calls: list[dict[str, Any]] = []

    def search(self, question: str, **kwargs: Any) -> list[dict[str, Any]]:
        self.calls.append({"question": question, **kwargs})
        return [
            {
                "chunk_id": self.chunk_id,
                "doc_id": "KB-008",
                "title": "Connection pool exhaustion",
                "source_path": "docs/kb/KB-008.md",
                "chunk_text": "QueuePool exhausted after max_overflow.",
                "metadata": {"tenant_id": TENANT.tenant_id},
                "final_rank": 1,
                "rrf_score": 0.5,
            }
        ]


class ScriptedProvider:
    """LLM provider double that fails or succeeds per output schema."""

    provider_name = "fake"
    model = "fake-gemini"

    def __init__(
        self,
        *,
        plan: InvestigationPlan | None = None,
        plan_error: Exception | None = None,
        report: Any = None,
        report_error: Exception | None = None,
    ) -> None:
        self.plan = plan
        self.plan_error = plan_error
        self.report = report
        self.report_error = report_error
        self.calls: list[str] = []

    def generate_structured(
        self,
        *,
        system_instructions: str,
        user_input: str,
        output_schema: Any,
        timeout: float | None = None,
        max_output_tokens: int | None = None,
    ) -> LLMResult:
        schema_name = output_schema.__name__
        self.calls.append(schema_name)
        if schema_name == "InvestigationPlan":
            if self.plan_error is not None:
                raise self.plan_error
            output = self.plan or InvestigationPlan(selected_tools=[], rationale="r")
        else:
            if self.report_error is not None:
                raise self.report_error
            output = self.report if self.report is not None else _insufficient_report()
        return LLMResult(output=output, model=self.model, usage=LLMUsage(total_tokens=10))


def _insufficient_report() -> InvestigationReport:
    return InvestigationReport(
        summary="No conclusion reached.",
        incident_category="insufficient_evidence",
        evidence_status="insufficient",
    )


def _grounded_report(chunk_id: str = EVIDENCE_CHUNK_ID) -> InvestigationReport:
    return InvestigationReport.model_validate(
        {
            "summary": "Connection pool exhaustion caused the 500s.",
            "incident_category": "database",
            "affected_components": ["api"],
            "evidence_status": "sufficient",
            "root_cause_hypotheses": [
                {
                    "title": "Pool exhaustion",
                    "explanation": "Connections were not released.",
                    "supporting_chunk_ids": [chunk_id],
                    "evidence_strength": "medium",
                }
            ],
            "recommended_actions": [
                {
                    "description": "Inspect pool sizing",
                    "rationale": "Evidence supports inspection.",
                    "supporting_chunk_ids": [chunk_id],
                    "risk_level": "low",
                    "requires_human_review": True,
                }
            ],
        }
    )


@pytest.fixture()
def make(tmp_path):
    created: list[InvestigationOrchestrationService] = []

    def _make(
        provider: Any,
        *,
        retrieval: Any = None,
        rag_service: Any = None,
        index: int = 0,
    ) -> tuple[IncidentService, InvestigationOrchestrationService]:
        service = IncidentService(
            db_path=str(provision_tenant_database(tmp_path / f"app-{index}.sqlite"))
        )
        orchestration = InvestigationOrchestrationService(
            incident_service=service,
            checkpoint_db_path=str(tmp_path / f"checkpoints-{index}.sqlite"),
            llm_provider=provider,
            retrieval_engine=retrieval,
            rag_service=rag_service,
        )
        created.append(orchestration)
        return service, orchestration

    yield _make
    for orchestration in created:
        orchestration.close()


def _start(
    service: IncidentService,
    orchestration: InvestigationOrchestrationService,
    **payload: Any,
):
    incident = service.create_incident(title="5xx spike", tenant=TENANT)
    started = orchestration.start_investigation(
        incident.id,
        InvestigationStartRequest(logs="ERROR pool exhausted", **payload),
        tenant=TENANT,
    )
    return incident, started


def _state(orchestration: InvestigationOrchestrationService, investigation_id: str) -> dict:
    snapshot = orchestration.agent._get_graph(TENANT).get_state(
        {
            "configurable": {
                "thread_id": orchestration.get_investigation(
                    investigation_id, tenant=TENANT
                ).thread_id
            }
        }
    )
    return dict(snapshot.values)


# 1. Planner failure is explicit, deterministic and observable.
def test_planner_timeout_records_fallback(make) -> None:
    provider = ScriptedProvider(plan_error=LLMTimeoutError("Gemini request timed out"))
    service, orchestration = make(provider, retrieval=FakeRetrieval())
    _, started = _start(service, orchestration)

    state = _state(orchestration, started.investigation_id)
    assert state["planner_used"] is False
    assert state["fallback_used"] is True
    assert state["investigation_plan"]["selected_tools"] == ["log_analyzer"]
    assert "LLMTimeoutError" in state["planner_error"]
    assert any("deterministic fallback" in warning for warning in state["warnings"])
    assert started.workflow_status == "awaiting_approval"


# 2. A report 503 pauses the workflow with an explicitly invalid report.
def test_report_503_pauses_with_invalid_report(make) -> None:
    provider = ScriptedProvider(
        report_error=LLMResponseError("Gemini API request failed (status 503)")
    )
    service, orchestration = make(provider, retrieval=FakeRetrieval())
    _, started = _start(service, orchestration)

    assert started.workflow_status == "awaiting_approval"
    assert started.approval_status == "pending"
    assert started.report_valid is False
    assert started.report_status == "provider_error"
    assert "failed" in started.message

    investigation = service.get_investigation(started.investigation_id, tenant=TENANT)
    assert investigation.status == "running"
    assert investigation.report["generation_status"] == "provider_error"
    assert investigation.report["valid"] is False
    assert investigation.report["citation_valid"] is False
    # The failure is visible while the workflow is still paused for review.
    assert investigation.workflow_status == "awaiting_approval"


# 3. RAGService-level provider errors behave the same as node-level ones.
def test_rag_service_provider_error_is_not_valid(make) -> None:
    failing = ScriptedProvider(
        report_error=LLMResponseError("Gemini API request failed (status 503)")
    )
    rag = RAGService(retrieval_engine=FakeRetrieval(), llm_provider=failing)
    service, orchestration = make(ScriptedProvider(), retrieval=FakeRetrieval(), rag_service=rag)
    _, started = _start(service, orchestration)

    assert failing.calls == ["InvestigationReportDraft"]
    assert started.workflow_status == "awaiting_approval"
    assert started.report_valid is False
    assert started.report_status == "provider_error"


# 4. Approval cannot launder a failed generation into a completed investigation.
def test_approval_after_failed_generation_is_not_completion(make) -> None:
    provider = ScriptedProvider(
        report_error=LLMResponseError("Gemini API request failed (status 503)")
    )
    service, orchestration = make(provider, retrieval=FakeRetrieval())
    incident, started = _start(service, orchestration)

    response = orchestration.approve_investigation(
        started.investigation_id, "approved", reason="reviewed", tenant=TENANT
    )

    assert response.approval_status == "approved"
    assert response.workflow_status == "failed"
    assert response.report_valid is False
    investigation = service.get_investigation(started.investigation_id, tenant=TENANT)
    assert investigation.workflow_status == "failed"
    assert investigation.status == "failed"
    assert investigation.last_error and "not valid" in investigation.last_error
    assert service.get_incident(incident.id, tenant=TENANT).status == "investigating"
    assert service.list_resolutions(incident.id, tenant=TENANT) == []

    event_types = [
        event.event_type for event in service.list_incident_events(incident.id, tenant=TENANT)
    ]
    assert "investigation_failed" in event_types
    assert "investigation_completed" not in event_types


# 5. Both planner and report fail: workflow still pauses, approval still fails safely.
def test_planner_and_report_failure_preserves_evidence(make) -> None:
    provider = ScriptedProvider(
        plan_error=LLMTimeoutError("Gemini request timed out"),
        report_error=LLMResponseError("Gemini API request failed (status 503)"),
    )
    service, orchestration = make(provider, retrieval=FakeRetrieval())
    _, started = _start(service, orchestration)

    evidence = service.list_evidence(started.investigation_id, tenant=TENANT)
    assert {item.evidence_type for item in evidence} == {"knowledge_base", "diagnostic"}
    assert any(item.source == EVIDENCE_CHUNK_ID for item in evidence)

    response = orchestration.approve_investigation(
        started.investigation_id, "approved", tenant=TENANT
    )
    assert response.workflow_status == "failed"
    assert service.get_investigation(started.investigation_id, tenant=TENANT).status == "failed"
    # Diagnostics remain available for follow-up work.
    assert len(service.list_evidence(started.investigation_id, tenant=TENANT)) == len(evidence)


# 6. Malformed structured output is a provider error, not an empty report.
def test_invalid_model_response_is_provider_error(make) -> None:
    provider = ScriptedProvider(report={"summary": ""})
    service, orchestration = make(provider, retrieval=FakeRetrieval())
    _, started = _start(service, orchestration)

    assert started.report_valid is False
    assert started.report_status == "provider_error"
    assert (
        orchestration.approve_investigation(
            started.investigation_id, "approved", tenant=TENANT
        ).workflow_status
        == "failed"
    )


# 7. Empty provider output is rejected.
def test_empty_output_is_provider_error(make) -> None:
    provider = ScriptedProvider(report="")
    service, orchestration = make(provider, retrieval=FakeRetrieval())
    _, started = _start(service, orchestration)

    assert started.report_valid is False
    assert started.report_status == "provider_error"
    assert service.get_investigation(started.investigation_id, tenant=TENANT).status == "running"


# 8. Provider refusal is surfaced as a failure, never as a report.
def test_provider_refusal_is_provider_error(make) -> None:
    provider = ScriptedProvider(report_error=LLMRefusalError("Gemini response was blocked"))
    service, orchestration = make(provider, retrieval=FakeRetrieval())
    _, started = _start(service, orchestration)

    assert started.report_valid is False
    assert started.report_status == "provider_error"
    report = service.get_investigation(started.investigation_id, tenant=TENANT).report
    assert report["evidence_status"] == "insufficient"


# 9. A synthesis exception is never marked valid, and secrets are redacted.
def test_synthesis_exception_is_not_valid(make) -> None:
    class BrokenRAG:
        def investigate_with_evidence(self, *args: Any, **kwargs: Any):
            raise RuntimeError("exploded with api_key=super-secret-value")

    service, orchestration = make(ScriptedProvider(), rag_service=BrokenRAG())
    _, started = _start(service, orchestration)

    assert started.report_valid is False
    assert started.report_status == "provider_error"
    report = service.get_investigation(started.investigation_id, tenant=TENANT).report
    assert "super-secret-value" not in str(report)
    assert (
        orchestration.approve_investigation(
            started.investigation_id, "approved", tenant=TENANT
        ).workflow_status
        == "failed"
    )


# 10. Invented citations cannot be approved into a completed investigation.
def test_citation_validation_failure_blocks_completion(make) -> None:
    provider = ScriptedProvider(report=_grounded_report(chunk_id="KB-999::invented"))
    service, orchestration = make(provider, retrieval=FakeRetrieval())
    _, started = _start(service, orchestration)

    assert started.workflow_status == "awaiting_approval"
    assert started.report_valid is False
    assert started.report_status == "citation_validation_failed"
    response = orchestration.approve_investigation(
        started.investigation_id, "approved", tenant=TENANT
    )
    assert response.workflow_status == "failed"


# 11. A restart cannot approve stale output from a checkpoint with a failed report.
def test_recovery_from_checkpoint_with_failed_report(make, tmp_path) -> None:
    provider = ScriptedProvider(
        report_error=LLMResponseError("Gemini API request failed (status 503)")
    )
    service, orchestration = make(provider, retrieval=FakeRetrieval(), index=1)
    _, started = _start(service, orchestration)
    thread_id = service.get_investigation(started.investigation_id, tenant=TENANT).thread_id
    orchestration.close()

    restored_service = IncidentService(db_path=str(tmp_path / "app-1.sqlite"))
    restored = InvestigationOrchestrationService(
        incident_service=restored_service,
        checkpoint_db_path=str(tmp_path / "checkpoints-1.sqlite"),
        llm_provider=provider,
    )
    try:
        investigation = restored_service.get_investigation(started.investigation_id, tenant=TENANT)
        assert investigation.workflow_status == "awaiting_approval"
        assert investigation.thread_id == thread_id
        assert investigation.report["generation_status"] == "provider_error"

        response = restored.approve_investigation(
            started.investigation_id, "approved", tenant=TENANT
        )
        assert response.workflow_status == "failed"
        assert response.report_valid is False
        assert (
            restored_service.get_investigation(started.investigation_id, tenant=TENANT).status
            == "failed"
        )
        assert (
            restored.get_investigation(started.investigation_id, tenant=TENANT).thread_id
            == thread_id
        )
    finally:
        restored.close()


# 12. Successful generation still reaches human review and can be completed.
def test_successful_generation_reaches_review_and_persists(make) -> None:
    provider = ScriptedProvider(report=_grounded_report())
    service, orchestration = make(provider, retrieval=FakeRetrieval())
    _, started = _start(service, orchestration)

    assert started.workflow_status == "awaiting_approval"
    assert started.report_valid is True
    assert started.report_status == "success"
    assert "failed" not in started.message

    pending = service.get_investigation(started.investigation_id, tenant=TENANT)
    assert pending.status == "running"
    assert pending.report["valid"] is True
    assert pending.report["citation_valid"] is True
    assert pending.report["generation_status"] == "success"

    response = orchestration.approve_investigation(
        started.investigation_id, "approved", reason="verified", tenant=TENANT
    )
    assert response.workflow_status == "completed"
    assert response.report_valid is True

    completed = service.get_investigation(started.investigation_id, tenant=TENANT)
    assert completed.status == "completed"
    assert completed.workflow_status == "completed"
    assert completed.report["summary"] == "Connection pool exhaustion caused the 500s."
    assert completed.last_error is None
    assert "investigation_completed" in [
        event.event_type
        for event in service.list_incident_events(completed.incident_id, tenant=TENANT)
    ]


# 12b. A recovered report still requires and receives human review.
def test_missing_hypothesis_ids_are_recovered_before_human_review(make) -> None:
    provider = ScriptedProvider(
        report={
            "summary": "Connection pool exhaustion caused the 500s.",
            "incident_category": "database",
            "affected_components": ["api"],
            "evidence_status": "sufficient",
            "root_cause_hypotheses": [
                {
                    "title": "Pool exhaustion",
                    "explanation": "Connections were not released.",
                    # supporting_chunk_ids is intentionally missing.
                    "evidence_strength": "medium",
                }
            ],
            "recommended_actions": [
                {
                    "description": "Inspect pool sizing",
                    "rationale": "Evidence supports inspection.",
                    "supporting_chunk_ids": [EVIDENCE_CHUNK_ID],
                    "risk_level": "low",
                    "requires_human_review": True,
                }
            ],
        }
    )
    service, orchestration = make(provider, retrieval=FakeRetrieval())
    _, started = _start(service, orchestration)

    assert started.report_valid is True
    assert started.report_status == "success"
    assert started.workflow_status == "awaiting_approval"

    investigation = service.get_investigation(started.investigation_id, tenant=TENANT)
    normalization = investigation.report["retrieval_metadata"]["normalization"]
    assert normalization["discarded_hypotheses"] == 1
    assert normalization["all_discarded"] is True
    assert any(
        "did not provide verifiable evidence references" in limitation
        for limitation in investigation.report["limitations"]
    )

    # Human approval is still mandatory and still completes the investigation.
    response = orchestration.approve_investigation(
        started.investigation_id, "approved", reason="verified", tenant=TENANT
    )
    assert response.workflow_status == "completed"
    assert response.report_valid is True


# 13. A successful planner call leaves no degradation marker.
def test_successful_planner_clears_planner_error(make) -> None:
    provider = ScriptedProvider(
        plan=InvestigationPlan(selected_tools=["log_analyzer"], rationale="logs"),
        report=_grounded_report(),
    )
    service, orchestration = make(provider, retrieval=FakeRetrieval())
    _, started = _start(service, orchestration)

    state = _state(orchestration, started.investigation_id)
    assert state["planner_used"] is True
    assert state["planner_error"] == ""
    assert not any("deterministic fallback" in warning for warning in state["warnings"])


# 14. A synthesis service that returns nothing is treated as a failure, not a report.
def test_synthesis_returning_none_is_provider_error(make) -> None:
    class EmptyRAG:
        def investigate_with_evidence(self, *args: Any, **kwargs: Any):
            return None

    service, orchestration = make(ScriptedProvider(), rag_service=EmptyRAG())
    _, started = _start(service, orchestration)

    assert started.report_valid is False
    assert started.report_status == "provider_error"


# 15. An incomplete-output provider error (truncated JSON) is handled like other failures.
def test_incomplete_output_is_provider_error(make) -> None:
    provider = ScriptedProvider(
        report_error=LLMIncompleteOutputError("Gemini output was truncated")
    )
    service, orchestration = make(provider, retrieval=FakeRetrieval())
    _, started = _start(service, orchestration)

    assert started.report_valid is False
    assert started.report_status == "provider_error"


# 16. A failed RAG response returned without raising still records a non-null
#     safe failure code on the persisted report_generated event.
def test_report_generated_event_records_safe_error_code(make) -> None:
    failing = ScriptedProvider(
        report_error=LLMResponseError("Gemini API request failed (status 503)")
    )
    rag = RAGService(retrieval_engine=FakeRetrieval(), llm_provider=failing)
    service, orchestration = make(ScriptedProvider(), retrieval=FakeRetrieval(), rag_service=rag)
    _, started = _start(service, orchestration)

    assert started.workflow_status == "awaiting_approval"
    assert started.report_status == "provider_error"

    events = service.list_execution_events(started.investigation_id, tenant=TENANT)
    report_events = [e for e in events if e.event_type == "report_generated"]
    assert report_events, "expected a report_generated execution event"
    error_code = report_events[0].metadata.get("error_code")
    assert error_code is not None, "error_code must not be null on a failed report"
    assert error_code == "REPORT_GENERATION_FAILED"
    assert "Gemini API request failed" not in str(error_code)
    assert "503" not in str(error_code)
