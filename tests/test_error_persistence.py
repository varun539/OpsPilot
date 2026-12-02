"""Phase 26.3.3: persisted error sanitization and response-safety tests.

Every test here uses synthetic sentinel strings and an isolated temporary migrated
database. No production database and no external provider is touched: providers are
fakes and exceptions are raised deliberately.

The contract under test: a tenant-owned record (investigation row, incident event,
investigation report) and any API/MCP response may only contain a stable
application-owned error code, never exception text, SQL, paths, tokens, provider
bodies or tenant identifiers copied out of an exception.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import anyio
import pytest
from conftest import TEST_TENANT_ID, provision_tenant_database
from fastapi.testclient import TestClient
from mcp.client._memory import InMemoryTransport
from mcp.client.session import ClientSession

import backend.app.mcp_server.tools as mcp_tools
from backend.app.agent.models import InvestigationPlan
from backend.app.auth.config import AuthSettings
from backend.app.auth.models import TenantContext
from backend.app.error_safety import (
    APPROVAL_RESUME_FAILED,
    DIAGNOSTIC_TOOL_FAILED,
    INVESTIGATION_EXECUTION_FAILED,
    INVESTIGATION_PERSISTENCE_FAILED,
    PLANNER_EXECUTION_FAILED,
    PROVIDER_UNAVAILABLE,
    UNEXPECTED_INTERNAL_ERROR,
    make_error,
    sanitize_exception,
)
from backend.app.incidents import IncidentService
from backend.app.incidents.exceptions import (
    IncidentNotFoundError,
    InvestigationNotFoundError,
)
from backend.app.llm.exceptions import LLMTimeoutError
from backend.app.main import create_app
from backend.app.mcp_server import create_dependencies, create_server
from backend.app.orchestration.exceptions import (
    InvestigationResumeError,
    InvestigationStartError,
)
from backend.app.orchestration.schemas import InvestigationStartRequest
from backend.app.orchestration.service import InvestigationOrchestrationService
from backend.app.rag.models import InvestigationReport

FAKE_TOKEN_SENTINEL_123 = "FAKE_TOKEN_SENTINEL_123"
FAKE_SQL_SENTINEL_456 = "FAKE_SQL_SENTINEL_456"
FAKE_PATH_SENTINEL_789 = "FAKE_PATH_SENTINEL_789"
FAKE_PROVIDER_BODY_ABC = "FAKE_PROVIDER_BODY_ABC"
FAKE_TENANT_SENTINEL_XYZ = "FAKE_TENANT_SENTINEL_XYZ"

SENTINELS = (
    FAKE_TOKEN_SENTINEL_123,
    FAKE_SQL_SENTINEL_456,
    FAKE_PATH_SENTINEL_789,
    FAKE_PROVIDER_BODY_ABC,
    FAKE_TENANT_SENTINEL_XYZ,
)


def _poison() -> str:
    """Return an exception message containing every sentinel category."""
    return (
        f"SELECT * FROM investigations WHERE tenant_id='{FAKE_TENANT_SENTINEL_XYZ}'; "
        f"api_key={FAKE_TOKEN_SENTINEL_123} "
        f"path=C:/srv/opspilot/{FAKE_PATH_SENTINEL_789} "
        f"provider_body={FAKE_PROVIDER_BODY_ABC} "
        f"sqlite_error={FAKE_SQL_SENTINEL_456}"
    )


def assert_no_sentinels(payload: Any) -> None:
    text = payload if isinstance(payload, str) else str(payload)
    for sentinel in SENTINELS:
        assert sentinel not in text, f"sentinel {sentinel} leaked into {text!r}"


class FakeProvider:
    model = "fake"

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
            output = InvestigationPlan(selected_tools=["log_analyzer"], rationale="logs")
        else:
            output = InvestigationReport(
                summary="s", incident_category="x", evidence_status="insufficient"
            )
        result = MagicMock()
        result.output = output
        result.usage = None
        result.model = "fake"
        return result


class FailingProvider:
    model = "failing"

    def generate_structured(self, **_kwargs):
        raise LLMTimeoutError(_poison())


def _service(tmp_path: Path) -> IncidentService:
    return IncidentService(db_path=str(provision_tenant_database(tmp_path / "app.sqlite")))


def _orchestration(
    tmp_path: Path, service: IncidentService, provider: Any
) -> InvestigationOrchestrationService:
    return InvestigationOrchestrationService(
        incident_service=service,
        checkpoint_db_path=str(tmp_path / "checkpoints.sqlite"),
        llm_provider=provider,
    )


def _start(orchestration, incident_id: str, tenant: TenantContext):
    return orchestration.start_investigation(
        incident_id,
        InvestigationStartRequest(logs="ERROR boom"),
        tenant=tenant,
    )


# ---------------------------------------------------------------------------
# T1, T5, T6, T7, T8, T9, T18: initial investigation failure
# ---------------------------------------------------------------------------


def test_initial_failure_persists_stable_code_without_raw_text(
    tmp_path: Path, tenant_context: TenantContext
) -> None:
    service = _service(tmp_path)
    orchestration = _orchestration(tmp_path, service, FakeProvider())
    incident = service.create_incident(title="initial failure", tenant=tenant_context)

    def failing_investigate(*_args, **_kwargs):
        raise RuntimeError(_poison())

    orchestration.agent.investigate = failing_investigate
    try:
        with pytest.raises(InvestigationStartError):
            _start(orchestration, incident.id, tenant_context)

        investigation = service.list_investigations(incident.id, tenant=tenant_context)[0]
        # T1: a stable code, not the exception.
        assert investigation.last_error == INVESTIGATION_EXECUTION_FAILED
        assert investigation.workflow_status == "failed"
        assert investigation.status == "failed"
        # T6/T7/T8/T9: no sentinel in any persisted investigation field.
        assert_no_sentinels(investigation.model_dump_json())
        for sentinel in SENTINELS:
            assert sentinel not in (investigation.last_error or "")

        # T5: incident-event metadata keeps its shape and carries the code.
        events = service.list_incident_events(incident.id, tenant=tenant_context)
        failed = [event for event in events if event.event_type == "investigation_failed"]
        assert len(failed) == 1
        metadata = failed[0].metadata
        assert metadata["error"] == INVESTIGATION_EXECUTION_FAILED
        assert isinstance(metadata["error"], str)
        assert metadata["investigation_id"] == investigation.id
        assert_no_sentinels(metadata)

        # T18: a different message for the same failure category is the same code.
        orchestration.agent.investigate = failing_investigate
        incident_two = service.create_incident(title="second", tenant=tenant_context)
        with pytest.raises(InvestigationStartError):
            _start(orchestration, incident_two.id, tenant_context)
        second = service.list_investigations(incident_two.id, tenant=tenant_context)[0]
        assert second.last_error == investigation.last_error
    finally:
        orchestration.close()
        service.database.close()


# ---------------------------------------------------------------------------
# T2, T5: approval resume failure
# ---------------------------------------------------------------------------


def test_resume_failure_persists_stable_code_without_raw_text(
    tmp_path: Path, tenant_context: TenantContext
) -> None:
    service = _service(tmp_path)
    orchestration = _orchestration(tmp_path, service, FakeProvider())
    incident = service.create_incident(title="resume failure", tenant=tenant_context)
    started = _start(orchestration, incident.id, tenant_context)
    assert started.workflow_status == "awaiting_approval"

    def failing_resume(**_kwargs):
        raise RuntimeError(_poison())

    orchestration.agent.resume = failing_resume
    try:
        with pytest.raises(InvestigationResumeError):
            orchestration.approve_investigation(
                started.investigation_id, "approved", tenant=tenant_context
            )

        investigation = service.get_investigation(
            started.investigation_id, tenant=tenant_context
        )
        assert investigation.workflow_status == "resume_failed"
        assert investigation.last_error == APPROVAL_RESUME_FAILED
        assert_no_sentinels(investigation.model_dump_json())

        events = service.list_incident_events(incident.id, tenant=tenant_context)
        resume_failed = [event for event in events if event.event_type == "resume_failed"]
        assert len(resume_failed) == 1
        metadata = resume_failed[0].metadata
        assert metadata["error"] == APPROVAL_RESUME_FAILED
        assert metadata["decision"] == "approved"
        assert_no_sentinels(metadata)
    finally:
        orchestration.close()
        service.database.close()


# ---------------------------------------------------------------------------
# T3: evidence persistence failure
# ---------------------------------------------------------------------------


def test_evidence_persistence_failure_persists_stable_code(
    tmp_path: Path, tenant_context: TenantContext
) -> None:
    service = _service(tmp_path)
    orchestration = _orchestration(tmp_path, service, FakeProvider())
    incident = service.create_incident(title="evidence failure", tenant=tenant_context)

    def failing_store(*_args, **_kwargs):
        raise RuntimeError(_poison())

    original = service.store_evidence
    service.store_evidence = failing_store
    try:
        with pytest.raises(InvestigationStartError):
            _start(orchestration, incident.id, tenant_context)
    finally:
        service.store_evidence = original

    try:
        investigation = service.list_investigations(incident.id, tenant=tenant_context)[0]
        assert investigation.workflow_status == "failed"
        assert investigation.last_error == INVESTIGATION_PERSISTENCE_FAILED
        assert_no_sentinels(investigation.model_dump_json())
    finally:
        orchestration.close()
        service.database.close()


# ---------------------------------------------------------------------------
# T4: planner and diagnostic-tool failures
# ---------------------------------------------------------------------------


def test_planner_failure_persists_stable_code(
    tmp_path: Path, tenant_context: TenantContext
) -> None:
    service = _service(tmp_path)
    orchestration = _orchestration(tmp_path, service, FailingProvider())
    incident = service.create_incident(title="planner failure", tenant=tenant_context)
    try:
        started = _start(orchestration, incident.id, tenant_context)
        investigation = service.get_investigation(
            started.investigation_id, tenant=tenant_context
        )
        assert investigation.planner_status == "fallback_timeout"
        assert investigation.planner_error == PLANNER_EXECUTION_FAILED
        assert_no_sentinels(investigation.model_dump_json())
    finally:
        orchestration.close()
        service.database.close()


def test_diagnostic_failure_records_stable_code(
    tmp_path: Path, tenant_context: TenantContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(tmp_path)
    orchestration = _orchestration(tmp_path, service, FakeProvider())
    incident = service.create_incident(title="diagnostic failure", tenant=tenant_context)

    def failing_tool(*_args, **_kwargs):
        raise RuntimeError(_poison())

    monkeypatch.setattr("backend.app.agent.nodes.execute_tool", failing_tool)
    try:
        started = _start(orchestration, incident.id, tenant_context)
        investigation = service.get_investigation(
            started.investigation_id, tenant=tenant_context
        )
        state = dict(
            orchestration.agent._get_graph(tenant_context).get_state(
                {"configurable": {"thread_id": investigation.thread_id}}
            ).values
        )
        assert state["tool_errors"] == [
            {"tool": "log_analyzer", "error": DIAGNOSTIC_TOOL_FAILED}
        ]
        assert_no_sentinels(state["tool_errors"])
        assert_no_sentinels(state["error_details"])
        assert_no_sentinels(investigation.model_dump_json())
    finally:
        orchestration.close()
        service.database.close()


# ---------------------------------------------------------------------------
# T10, T11: GET responses after an initial failure
# ---------------------------------------------------------------------------


def _api_app(tmp_path: Path):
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
        llm_provider=FakeProvider(),
    )


def test_investigation_and_history_responses_are_sanitized(tmp_path: Path) -> None:
    app = _api_app(tmp_path)
    with TestClient(app) as client:
        incident = client.post("/api/v1/incidents", json={"title": "boom"}).json()
        orchestration = app.state.orchestration_service

        def failing_investigate(*_args, **_kwargs):
            raise RuntimeError(_poison())

        orchestration.agent.investigate = failing_investigate
        response = client.post(
            f"/api/v1/incidents/{incident['id']}/investigations",
            json={"logs": "ERROR boom"},
        )
        assert response.status_code == 502
        assert_no_sentinels(response.text)

        history = client.get(f"/api/v1/incidents/{incident['id']}/history")
        assert history.status_code == 200
        assert_no_sentinels(history.text)
        investigation_id = history.json()["investigations"][0]["id"]
        assert (
            history.json()["investigations"][0]["last_error"]
            == INVESTIGATION_EXECUTION_FAILED
        )
        failed_events = [
            event
            for event in history.json()["events"]
            if event["event_type"] == "investigation_failed"
        ]
        assert failed_events[0]["metadata"]["error"] == INVESTIGATION_EXECUTION_FAILED

        fetched = client.get(f"/api/v1/investigations/{investigation_id}")
        assert fetched.status_code == 200
        assert fetched.json()["last_error"] == INVESTIGATION_EXECUTION_FAILED
        assert_no_sentinels(fetched.text)


# ---------------------------------------------------------------------------
# T12: approval responses after a resume failure
# ---------------------------------------------------------------------------


def test_approval_responses_are_sanitized(tmp_path: Path) -> None:
    app = _api_app(tmp_path)
    with TestClient(app) as client:
        incident = client.post("/api/v1/incidents", json={"title": "boom"}).json()
        started = client.post(
            f"/api/v1/incidents/{incident['id']}/investigations",
            json={"logs": "ERROR boom"},
        )
        assert started.status_code == 202
        investigation_id = started.json()["investigation_id"]

        def failing_resume(**_kwargs):
            raise RuntimeError(_poison())

        app.state.orchestration_service.agent.resume = failing_resume
        decision = client.post(
            f"/api/v1/investigations/{investigation_id}/approval",
            json={"decision": "approved"},
        )
        assert decision.status_code == 502
        assert_no_sentinels(decision.text)

        approval = client.get(f"/api/v1/investigations/{investigation_id}/approval")
        assert approval.status_code == 200
        assert_no_sentinels(approval.text)

        fetched = client.get(f"/api/v1/investigations/{investigation_id}")
        assert fetched.json()["last_error"] == APPROVAL_RESUME_FAILED
        assert_no_sentinels(fetched.text)

        history = client.get(f"/api/v1/incidents/{incident['id']}/history")
        assert_no_sentinels(history.text)
        resume_failed = [
            event
            for event in history.json()["events"]
            if event["event_type"] == "resume_failed"
        ]
        assert resume_failed[0]["metadata"]["error"] == APPROVAL_RESUME_FAILED


# ---------------------------------------------------------------------------
# T13: MCP error responses stay sanitized
# ---------------------------------------------------------------------------


def test_mcp_tool_errors_are_sanitized(migrated_app_db: Path) -> None:
    def failing_analyze(*_args, **_kwargs):
        raise RuntimeError(_poison())

    async def call():
        deps = create_dependencies(
            db_path=str(migrated_app_db),
            incident_service=IncidentService(db_path=migrated_app_db),
        )
        server = create_server(deps)
        async with InMemoryTransport(server) as streams:
            read, write = streams
            async with ClientSession(read, write) as session:
                await session.initialize()
                return await session.call_tool("analyze_logs", {"log_text": "ERROR boom"})

    with patch.object(mcp_tools, "canonical_analyze_logs", failing_analyze):
        result = anyio.run(call)

    assert result.is_error is True
    rendered = " ".join(getattr(part, "text", "") for part in result.content)
    # The MCP server replaces the internal failure with a fixed client message.
    assert "analyze_logs" in rendered
    assert_no_sentinels(rendered)


# ---------------------------------------------------------------------------
# T14, T15, T16: workflow behaviour is unchanged apart from the persisted value
# ---------------------------------------------------------------------------


def test_retryable_classification_is_stable() -> None:
    timeout = sanitize_exception(LLMTimeoutError(_poison()), stage="planner")
    assert timeout.code == PROVIDER_UNAVAILABLE
    assert timeout.retryable is True
    assert_no_sentinels(timeout.as_metadata())

    terminal = sanitize_exception(RuntimeError(_poison()), stage="planner")
    assert terminal.code == UNEXPECTED_INTERNAL_ERROR
    assert terminal.retryable is False


def test_successful_resume_still_completes(
    tmp_path: Path, tenant_context: TenantContext
) -> None:
    service = _service(tmp_path)
    orchestration = _orchestration(tmp_path, service, FakeProvider())
    incident = service.create_incident(title="recovery", tenant=tenant_context)
    try:
        started = _start(orchestration, incident.id, tenant_context)
        response = orchestration.approve_investigation(
            started.investigation_id, "approved", tenant=tenant_context
        )
        assert response.workflow_status == "completed"
        investigation = service.get_investigation(
            started.investigation_id, tenant=tenant_context
        )
        assert investigation.workflow_status == "completed"
        assert investigation.last_error is None
    finally:
        orchestration.close()
        service.database.close()


# ---------------------------------------------------------------------------
# T17: tenant isolation of persisted error records
# ---------------------------------------------------------------------------


def test_persisted_error_records_stay_tenant_isolated(
    tmp_path: Path, tenant_context: TenantContext
) -> None:
    service = _service(tmp_path)
    orchestration = _orchestration(tmp_path, service, FakeProvider())
    incident = service.create_incident(title="isolated", tenant=tenant_context)

    def failing_investigate(*_args, **_kwargs):
        raise RuntimeError(_poison())

    orchestration.agent.investigate = failing_investigate
    try:
        with pytest.raises(InvestigationStartError):
            _start(orchestration, incident.id, tenant_context)
        investigation = service.list_investigations(incident.id, tenant=tenant_context)[0]
        assert investigation.last_error == INVESTIGATION_EXECUTION_FAILED

        foreign = TenantContext(tenant_id="test-tenant-02", actor_subject="other")
        with pytest.raises(InvestigationNotFoundError):
            service.get_investigation(investigation.id, tenant=foreign)
        with pytest.raises(IncidentNotFoundError):
            service.list_investigations(incident.id, tenant=foreign)
    finally:
        orchestration.close()
        service.database.close()


# ---------------------------------------------------------------------------
# T19: unknown exception classes map to a safe generic code
# ---------------------------------------------------------------------------


def test_unknown_exception_maps_to_generic_code() -> None:
    class TotallyUnknownError(Exception):
        pass

    sanitized = sanitize_exception(TotallyUnknownError(_poison()), stage="diagnostic")
    assert sanitized.code == UNEXPECTED_INTERNAL_ERROR
    assert sanitized.category == "internal"
    assert sanitized.as_text() == UNEXPECTED_INTERNAL_ERROR
    assert_no_sentinels(sanitized.as_metadata())

    # Application-owned codes build the same deterministic representation.
    explicit = make_error("INVESTIGATION_INCOMPLETE", stage="investigation_start")
    assert explicit.as_text() == "INVESTIGATION_INCOMPLETE"
    assert explicit.category == "workflow"
