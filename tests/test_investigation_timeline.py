"""Persisted execution-timeline tests for the investigation workflow."""

from __future__ import annotations

import logging
import sqlite3
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from conftest import (
    TEST_TENANT_ID,
    TEST_TENANT_SUBJECT,
    provision_tenant_database,
)

from backend.app.agent.context import record_execution_stage
from backend.app.agent.models import InvestigationPlan
from backend.app.auth.models import TenantContext
from backend.app.incidents import IncidentService
from backend.app.incidents import execution_events as events
from backend.app.incidents.exceptions import (
    InvalidInputError,
    InvestigationNotFoundError,
)
from backend.app.incidents.execution_events import sanitize_event_metadata
from backend.app.orchestration.exceptions import InvestigationResumeError
from backend.app.orchestration.schemas import InvestigationStartRequest
from backend.app.orchestration.service import InvestigationOrchestrationService
from backend.app.rag.models import InvestigationReport

TENANT = TenantContext(TEST_TENANT_ID, TEST_TENANT_SUBJECT)


class FakeProvider:
    model = "fake-model"

    def generate_structured(
        self,
        *,
        system_instructions,
        user_input,
        output_schema,
        timeout=None,
        max_output_tokens=None,
    ):
        if output_schema.__name__ == "InvestigationPlan":
            output = InvestigationPlan(
                selected_tools=["log_analyzer", "http_error_classifier"],
                rationale="Logs and an HTTP status are available.",
            )
        else:
            output = InvestigationReport(
                summary="Connection pool exhaustion is the leading hypothesis.",
                incident_category="database",
                evidence_status="sufficient",
                root_cause_hypotheses=[],
                supporting_evidence=[],
                recommended_actions=[],
                missing_information=[],
                limitations=[],
            )
        result = MagicMock()
        result.output = output
        result.usage = SimpleNamespace(
            prompt_tokens=10, completion_tokens=2, total_tokens=12
        )
        result.model = "fake-model"
        result.metadata = {"provider": "fake-provider"}
        return result


class FakeRetrieval:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail

    def search(self, query, *, tenant=None, top_k=5, filters=None):
        if self.fail:
            raise RuntimeError("retrieval backend unavailable")
        return [
            {
                "chunk_id": "chunk-1",
                "doc_id": "doc-1",
                "title": "Connection pool guide",
                "source_path": "/srv/private/kb/pool.md",
                "chunk_text": "Increase the pool size.",
                "final_rank": 1,
                "rrf_score": 0.031,
            }
        ]


class Principal:
    subject = "alice"


@pytest.fixture()
def setup(tmp_path, tenant_context: TenantContext):
    service = IncidentService(
        db_path=str(provision_tenant_database(tmp_path / "app.sqlite"))
    )
    orchestration = InvestigationOrchestrationService(
        incident_service=service,
        checkpoint_db_path=str(tmp_path / "checkpoints.sqlite"),
        llm_provider=FakeProvider(),
        retrieval_engine=FakeRetrieval(),
    )
    incident = service.create_incident(
        title="HTTP 503 database timeouts",
        severity="high",
        tenant=tenant_context,
    )
    yield service, orchestration, incident
    orchestration.close()


def _start(service, orchestration, incident):
    response = orchestration.start_investigation(
        incident.id,
        InvestigationStartRequest(
            question="Why are requests returning 503?",
            logs="ERROR pool exhausted",
            http_status=503,
        ),
        principal=Principal(),
        tenant=TENANT,
    )
    return response, service.list_execution_events(
        response.investigation_id, tenant=TENANT
    )


def _stage_runtime(service, investigation_id: str, attempt_id: str):
    def record(payload: dict) -> None:
        service.record_execution_event(
            investigation_id, tenant=TENANT, **payload
        )

    return SimpleNamespace(
        context=SimpleNamespace(
            tenant=TENANT,
            event_recorder=record,
            attempt_id=attempt_id,
        )
    )


def test_start_persists_real_ordered_stage_events(setup) -> None:
    service, orchestration, incident = setup
    response, events = _start(service, orchestration, incident)

    assert [event.sequence for event in events] == list(range(1, len(events) + 1))
    event_types = [event.event_type for event in events]
    assert event_types == [
        "investigation_received",
        "request_validation",
        "incident_classified",
        "knowledge_retrieved",
        "investigation_planned",
        "diagnostic_tool",
        "diagnostic_tool",
        "evidence_correlated",
        "report_generated",
        "report_validated",
        "human_review_requested",
        "approval_pending",
    ]

    retrieval = next(item for item in events if item.event_type == "knowledge_retrieved")
    assert retrieval.status == "completed"
    assert retrieval.metadata["retrieved_count"] == 1
    assert retrieval.metadata["documents"][0]["chunk_id"] == "chunk-1"
    assert "source_path" not in retrieval.metadata["documents"][0]

    planning = next(item for item in events if item.event_type == "investigation_planned")
    assert planning.status == "completed"
    assert planning.metadata["planner_used"] is True
    assert planning.metadata["selected_tools"] == [
        "log_analyzer",
        "http_error_classifier",
    ]
    assert planning.metadata["provider"] == "fake-provider"
    assert planning.metadata["model"] == "fake-model"
    assert planning.metadata["usage"]["total_tokens"] == 12
    report = next(item for item in events if item.event_type == "report_generated")
    assert report.metadata["usage"]["total_tokens"] == 12

    report = next(item for item in events if item.event_type == "report_generated")
    assert report.status == "completed"
    assert report.metadata["generation_status"] == "success"
    assert report.metadata["citation_valid"] is True

    review = next(item for item in events if item.event_type == "human_review_requested")
    assert review.status == "awaiting_approval"

    approval_pending = events[-1]
    assert approval_pending.event_type == "approval_pending"
    assert approval_pending.metadata["approval_id"]

    attempt_ids = {
        item.metadata.get("attempt_id")
        for item in events
        if item.event_type not in {"human_review_requested"}
    }
    assert len(attempt_ids) == 1
    assert next(iter(attempt_ids))


def test_approval_and_resume_events_are_visible_once(setup) -> None:
    service, orchestration, incident = setup
    response, _ = _start(service, orchestration, incident)
    attempt_before = service.get_investigation(
        response.investigation_id, tenant=TENANT
    ).execution_attempt_id
    assert attempt_before

    orchestration.approve_investigation(
        response.investigation_id,
        "approved",
        reason="reviewed the evidence",
        principal=Principal(),
        tenant=TENANT,
    )
    assert (
        service.get_investigation(
            response.investigation_id, tenant=TENANT
        ).execution_attempt_id
        == attempt_before
    )
    events = service.list_execution_events(response.investigation_id, tenant=TENANT)
    event_types = [event.event_type for event in events]

    assert event_types.count("human_review_requested") == 1
    assert event_types.count("approval_decision") == 1
    assert event_types.count("workflow_resumed") == 2
    assert event_types[-1] == "workflow_finished"

    decision = next(item for item in events if item.event_type == "approval_decision")
    assert decision.metadata["decision"] == "approved"
    assert decision.metadata["decided_by"] == "alice"

    resumed = [
        item for item in events if item.event_type == "workflow_resumed"
    ]
    assert [item.status for item in resumed] == ["resuming", "completed"]
    assert events[-1].status == "completed"
    assert service.get_incident(incident.id, tenant=TENANT).status == "investigating"


def test_failed_resume_retry_uses_a_new_attempt_id(setup) -> None:
    service, orchestration, incident = setup
    response, _ = _start(service, orchestration, incident)
    attempt_before = service.get_investigation(
        response.investigation_id, tenant=TENANT
    ).execution_attempt_id
    assert attempt_before

    original_resume = orchestration.agent.resume

    def failing_resume(**kwargs):
        raise RuntimeError("graph unavailable")

    orchestration.agent.resume = failing_resume
    with pytest.raises(InvestigationResumeError):
        orchestration.approve_investigation(
            response.investigation_id,
            "approved",
            principal=Principal(),
            tenant=TENANT,
        )

    orchestration.agent.resume = original_resume
    orchestration.approve_investigation(
        response.investigation_id,
        "approved",
        principal=Principal(),
        tenant=TENANT,
    )

    attempt_after = service.get_investigation(
        response.investigation_id, tenant=TENANT
    ).execution_attempt_id
    assert attempt_after
    assert attempt_after != attempt_before

    timeline = service.list_execution_events(response.investigation_id, tenant=TENANT)
    resumed = [item for item in timeline if item.event_type == "workflow_resumed"]
    assert [item.status for item in resumed] == [
        "resuming",
        "failed",
        "resuming",
        "completed",
    ]
    assert resumed[0].metadata["attempt_id"] == attempt_before
    assert resumed[1].metadata["attempt_id"] == attempt_before
    assert resumed[2].metadata["attempt_id"] == attempt_after
    assert resumed[3].metadata["attempt_id"] == attempt_after
    assert len(
        [item for item in timeline if item.event_type == "human_review_requested"]
    ) == 1


def test_event_failure_is_logged_without_sensitive_values(setup, caplog) -> None:
    service, orchestration, incident = setup
    secret = "sk-live-timeline-secret"

    def fail_recording(*args, **kwargs):
        raise RuntimeError(f"event store rejected api_key={secret}")

    service.record_execution_event = fail_recording
    caplog.set_level(logging.WARNING, logger="opspilot.investigation_timeline")

    response = orchestration.start_investigation(
        incident.id,
        InvestigationStartRequest(logs="ERROR x"),
        principal=Principal(),
        tenant=TENANT,
    )

    assert response.workflow_status == "awaiting_approval"
    assert service.list_execution_events(response.investigation_id, tenant=TENANT) == []
    assert "event persistence failed" in caplog.text.lower()
    assert "RuntimeError" in caplog.text
    assert secret not in caplog.text
    assert "metadata" not in caplog.text.lower()


def test_rejection_is_visible_and_incident_stays_unresolved(setup) -> None:
    service, orchestration, incident = setup
    response, _ = _start(service, orchestration, incident)

    orchestration.approve_investigation(
        response.investigation_id,
        "rejected",
        reason="not enough evidence",
        principal=Principal(),
        tenant=TENANT,
    )
    events = service.list_execution_events(response.investigation_id, tenant=TENANT)
    decision = next(item for item in events if item.event_type == "approval_decision")
    assert decision.metadata["decision"] == "rejected"
    investigation = service.get_investigation(response.investigation_id, tenant=TENANT)
    assert investigation.workflow_status == "completed"
    assert investigation.report is not None
    stored_incident = service.get_incident(incident.id, tenant=TENANT)
    assert stored_incident.status == "investigating"
    assert stored_incident.resolved_at is None


def test_failed_retrieval_is_recorded_as_failed(tmp_path, tenant_context: TenantContext) -> None:
    service = IncidentService(
        db_path=str(provision_tenant_database(tmp_path / "app.sqlite"))
    )
    orchestration = InvestigationOrchestrationService(
        incident_service=service,
        checkpoint_db_path=str(tmp_path / "checkpoints.sqlite"),
        llm_provider=FakeProvider(),
        retrieval_engine=FakeRetrieval(fail=True),
    )
    incident = service.create_incident(title="retrieval failure", tenant=tenant_context)
    response = orchestration.start_investigation(
        incident.id, InvestigationStartRequest(logs="ERROR x"), tenant=TENANT
    )
    try:
        events = service.list_execution_events(response.investigation_id, tenant=TENANT)
        retrieval = next(
            item for item in events if item.event_type == "knowledge_retrieved"
        )
        assert retrieval.status == "failed"
        assert retrieval.metadata["error_code"]
    finally:
        orchestration.close()


def test_dedupe_key_prevents_resume_duplicates(setup) -> None:
    service, orchestration, incident = setup
    response, _ = _start(service, orchestration, incident)
    before = len(service.list_execution_events(response.investigation_id, tenant=TENANT))

    service.record_execution_event(
        response.investigation_id,
        tenant=TENANT,
        event_type="human_review_requested",
        stage="human_review",
        status="awaiting_approval",
        summary="duplicate observation",
        dedupe_key="human_review_requested",
    )
    after = service.list_execution_events(response.investigation_id, tenant=TENANT)
    assert len(after) == before


def test_event_reads_are_tenant_scoped(setup) -> None:
    service, orchestration, incident = setup
    response, _ = _start(service, orchestration, incident)

    other = TenantContext("other-tenant", "mallory")
    with service.database.transaction() as conn:
        conn.execute(
            "INSERT INTO tenants (id, status, created_at) VALUES (?, 'active', ?)",
            (other.tenant_id, "2026-01-01T00:00:00+00:00"),
        )

    with pytest.raises(InvestigationNotFoundError):
        service.list_execution_events(response.investigation_id, tenant=other)
    assert service.list_execution_events(response.investigation_id, tenant=TENANT)


def test_event_metadata_is_bounded_and_redacted(setup) -> None:
    service, orchestration, incident = setup
    response, _ = _start(service, orchestration, incident)

    event = service.record_execution_event(
        response.investigation_id,
        tenant=TENANT,
        event_type="request_validation",
        stage="validation",
        status="completed",
        metadata={
            "api_key": "super-secret-value",
            "nested": {"authorization": "Bearer abc", "note": "x" * 2000},
            "items": list(range(100)),
        },
    )
    assert event.metadata["api_key"] == "<redacted>"
    assert event.metadata["nested"]["authorization"] == "<redacted>"
    assert len(event.metadata["nested"]["note"]) <= 500
    assert len(event.metadata["items"]) <= 20
    assert "super-secret-value" not in str(event.metadata)
    assert "Bearer abc" not in str(event.metadata)


def test_usage_allowlist_preserves_counts_and_rejects_invalid_values() -> None:
    metadata = sanitize_event_metadata(
        {
            "usage": {
                "prompt_tokens": 12,
                "completion_tokens": 4,
                "total_tokens": 16,
                "access_token": "secret-access-token",
            },
            "token": "plain-secret",
            "api_key": "secret-key",
            "prompt_tokens": "12",
            "completion_tokens": -1,
            "total_tokens": True,
        }
    )

    assert metadata["usage"]["prompt_tokens"] == 12
    assert metadata["usage"]["completion_tokens"] == 4
    assert metadata["usage"]["total_tokens"] == 16
    assert metadata["usage"]["access_token"] == "<redacted>"
    assert metadata["token"] == "<redacted>"
    assert metadata["api_key"] == "<redacted>"
    assert metadata["prompt_tokens"] is None
    assert metadata["completion_tokens"] is None
    assert metadata["total_tokens"] is None


def test_replayed_stage_in_same_attempt_is_deduplicated(setup) -> None:
    service, orchestration, incident = setup
    response, before = _start(service, orchestration, incident)
    runtime = _stage_runtime(service, response.investigation_id, "attempt-a")

    for _ in range(2):
        record_execution_stage(
            runtime,
            event_type="knowledge_retrieved",
            stage=events.STAGE_RETRIEVAL,
            status=events.STATUS_COMPLETED,
            summary="Replayed observation.",
            dedupe_key="knowledge_retrieved",
        )

    after = service.list_execution_events(response.investigation_id, tenant=TENANT)
    assert len(after) == len(before) + 1
    assert after[-1].metadata["attempt_id"] == "attempt-a"


def test_failed_stage_then_successful_retry_keeps_both_attempts(setup) -> None:
    service, orchestration, incident = setup
    response, _ = _start(service, orchestration, incident)

    record_execution_stage(
        _stage_runtime(service, response.investigation_id, "attempt-a"),
        event_type="knowledge_retrieved",
        stage=events.STAGE_RETRIEVAL,
        status=events.STATUS_FAILED,
        summary="Retrieval failed.",
        metadata={"error_code": "retrieval_failed"},
        dedupe_key="knowledge_retrieved",
    )
    record_execution_stage(
        _stage_runtime(service, response.investigation_id, "attempt-b"),
        event_type="knowledge_retrieved",
        stage=events.STAGE_RETRIEVAL,
        status=events.STATUS_COMPLETED,
        summary="Retrieval succeeded on retry.",
        dedupe_key="knowledge_retrieved",
    )

    retrieval = [
        item
        for item in service.list_execution_events(
            response.investigation_id, tenant=TENANT
        )
        if item.event_type == "knowledge_retrieved"
        and item.metadata.get("attempt_id") in {"attempt-a", "attempt-b"}
    ]
    assert [item.status for item in retrieval] == ["failed", "completed"]
    assert [item.metadata["attempt_id"] for item in retrieval] == [
        "attempt-a",
        "attempt-b",
    ]
    assert retrieval[0].sequence < retrieval[1].sequence


def test_diagnostic_retry_is_visible_as_a_new_attempt(setup) -> None:
    service, orchestration, incident = setup
    response, _ = _start(service, orchestration, incident)

    for attempt_id, status in (("attempt-a", "failed"), ("attempt-b", "completed")):
        record_execution_stage(
            _stage_runtime(service, response.investigation_id, attempt_id),
            event_type="diagnostic_tool",
            stage=events.STAGE_DIAGNOSTICS,
            status=status,
            summary="Diagnostic attempt.",
            metadata={"tool": "log_analyzer", "result_status": "empty"},
            dedupe_key="diagnostic:log_analyzer",
        )

    diagnostics = [
        item
        for item in service.list_execution_events(
            response.investigation_id, tenant=TENANT
        )
        if item.event_type == "diagnostic_tool"
        and item.metadata.get("attempt_id") in {"attempt-a", "attempt-b"}
    ]
    assert [item.status for item in diagnostics] == ["failed", "completed"]
    assert [item.metadata["attempt_id"] for item in diagnostics] == [
        "attempt-a",
        "attempt-b",
    ]


def test_events_survive_service_reopen(tmp_path, tenant_context: TenantContext) -> None:
    db_path = tmp_path / "app.sqlite"
    service = IncidentService(db_path=str(provision_tenant_database(db_path)))
    orchestration = InvestigationOrchestrationService(
        incident_service=service,
        checkpoint_db_path=str(tmp_path / "checkpoints.sqlite"),
        llm_provider=FakeProvider(),
        retrieval_engine=FakeRetrieval(),
    )
    incident = service.create_incident(title="restart", tenant=tenant_context)
    response = orchestration.start_investigation(
        incident.id, InvestigationStartRequest(logs="ERROR x"), tenant=TENANT
    )
    expected = [
        item.event_type
        for item in service.list_execution_events(
            response.investigation_id, tenant=TENANT
        )
    ]
    orchestration.close()

    reopened = IncidentService(db_path=str(db_path))
    try:
        persisted = reopened.list_execution_events(
            response.investigation_id, tenant=TENANT
        )
        assert [item.event_type for item in persisted] == expected
        assert persisted[0].sequence == 1
    finally:
        reopened.database.close()


def test_timeline_endpoint_returns_ordered_tenant_events(tmp_path) -> None:
    from fastapi.testclient import TestClient

    from backend.app.auth.config import AuthSettings
    from backend.app.main import create_app

    settings = AuthSettings(
        auth_mode="development",
        dev_auth_enabled=True,
        host="127.0.0.1",
        dev_tenant_id=TEST_TENANT_ID,
    )
    db_path = provision_tenant_database(tmp_path / "api.sqlite")
    app = create_app(
        db_path=str(db_path),
        checkpoint_db_path=str(tmp_path / "api-checkpoints.sqlite"),
        auth_settings=settings,
        llm_provider=FakeProvider(),
        retrieval_engine=FakeRetrieval(),
    )
    with TestClient(app) as client:
        incident = client.post("/api/v1/incidents", json={"title": "timeline"}).json()
        started = client.post(
            f"/api/v1/incidents/{incident['id']}/investigations",
            json={"logs": "ERROR x"},
        )
        assert started.status_code == 202
        investigation_id = started.json()["investigation_id"]

        response = client.get(f"/api/v1/investigations/{investigation_id}/timeline")
        assert response.status_code == 200
        events = response.json()
        assert [item["sequence"] for item in events] == list(range(1, len(events) + 1))
        assert events[-1]["event_type"] == "approval_pending"
        assert all(item["investigation_id"] == investigation_id for item in events)

        missing = client.get("/api/v1/investigations/does-not-exist/timeline")
        assert missing.status_code == 404

        # A viewer authenticated for the test tenant must not be able to read
        # another tenant's timeline, even with a valid investigation id.
        other = TenantContext("other-tenant", "mallory")
        service = IncidentService(db_path=str(db_path))
        try:
            with service.database.transaction() as conn:
                conn.execute(
                    "INSERT OR IGNORE INTO tenants (id, status, created_at) "
                    "VALUES (?, 'active', ?)",
                    (other.tenant_id, "2026-01-01T00:00:00+00:00"),
                )
            foreign_incident = service.create_incident(
                title="foreign timeline", tenant=other
            )
            foreign_investigation = service.create_investigation(
                incident_id=foreign_incident.id,
                tenant=other,
                status="started",
                workflow_status="running",
            )
            foreign = client.get(
                f"/api/v1/investigations/{foreign_investigation.id}/timeline"
            )
            assert foreign.status_code == 404
            assert foreign_investigation.id not in foreign.text
        finally:
            service.database.close()


def test_unknown_event_type_is_rejected(setup) -> None:
    service, orchestration, incident = setup
    response, _ = _start(service, orchestration, incident)

    with pytest.raises(InvalidInputError):
        service.record_execution_event(
            response.investigation_id,
            tenant=TENANT,
            event_type="arbitrary_event",
            stage=events.STAGE_VALIDATION,
            status=events.STATUS_COMPLETED,
        )


def test_usage_metadata_survives_persistence_and_timeline_api(tmp_path) -> None:
    from fastapi.testclient import TestClient

    from backend.app.auth.config import AuthSettings
    from backend.app.main import create_app

    settings = AuthSettings(
        auth_mode="development",
        dev_auth_enabled=True,
        host="127.0.0.1",
        dev_tenant_id=TEST_TENANT_ID,
    )
    db_path = provision_tenant_database(tmp_path / "usage-api.sqlite")
    app = create_app(
        db_path=str(db_path),
        checkpoint_db_path=str(tmp_path / "usage-api-checkpoints.sqlite"),
        auth_settings=settings,
        llm_provider=FakeProvider(),
        retrieval_engine=FakeRetrieval(),
    )
    with TestClient(app) as client:
        incident = client.post("/api/v1/incidents", json={"title": "usage"}).json()
        started = client.post(
            f"/api/v1/incidents/{incident['id']}/investigations",
            json={"logs": "ERROR x"},
        )
        assert started.status_code == 202
        investigation_id = started.json()["investigation_id"]

        service = IncidentService(db_path=str(db_path))
        try:
            event = service.record_execution_event(
                investigation_id,
                tenant=TENANT,
                event_type="report_generated",
                stage="report_generation",
                status="completed",
                metadata={
                    "usage": {
                        "prompt_tokens": 120,
                        "completion_tokens": 30,
                        "total_tokens": 150,
                        "access_token": "secret-access",
                    },
                    "api_key": "secret-api-key",
                },
            )
            assert event.metadata["usage"]["prompt_tokens"] == 120
            assert event.metadata["usage"]["completion_tokens"] == 30
            assert event.metadata["usage"]["total_tokens"] == 150
            assert event.metadata["usage"]["access_token"] == "<redacted>"
            assert event.metadata["api_key"] == "<redacted>"
        finally:
            service.database.close()

        response = client.get(
            f"/api/v1/investigations/{investigation_id}/timeline"
        )
        assert response.status_code == 200
        api_event = next(
            item for item in response.json() if item["id"] == event.id
        )
        assert api_event["metadata"]["usage"]["prompt_tokens"] == 120
        assert api_event["metadata"]["usage"]["completion_tokens"] == 30
        assert api_event["metadata"]["usage"]["total_tokens"] == 150
        assert api_event["metadata"]["usage"]["access_token"] == "<redacted>"
        assert api_event["metadata"]["api_key"] == "<redacted>"


def test_execution_event_table_is_additive(tmp_path) -> None:
    db_path = tmp_path / "app.sqlite"
    service = IncidentService(db_path=str(provision_tenant_database(db_path)))
    connection = sqlite3.connect(str(db_path))
    try:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        columns = {
            row[1]
            for row in connection.execute(
                "PRAGMA table_info(investigation_execution_events)"
            )
        }
        investigation_columns = {
            row[1]
            for row in connection.execute("PRAGMA table_info(investigations)")
        }
    finally:
        connection.close()
    assert "investigation_execution_events" in tables
    assert {
        "investigation_id",
        "incident_id",
        "tenant_id",
        "sequence",
        "stage",
        "status",
        "duration_ms",
        "metadata",
        "dedupe_key",
    } <= columns
    assert "execution_attempt_id" in investigation_columns
    service.database.close()
