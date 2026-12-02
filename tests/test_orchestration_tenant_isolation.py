"""Phase 26.3.2 Stage 3: orchestration and approval tenant isolation.

Every test uses a temporary, explicitly migrated, file-backed SQLite database
seeded with two real tenants. Tenant identity always arrives through an
explicit ``TenantContext``; no test relies on an ambient or inferred tenant.
"""

from __future__ import annotations

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import TEST_TENANT_SUBJECT, provision_tenant_database
from fastapi.testclient import TestClient

from backend.app.auth.config import AuthSettings
from backend.app.auth.models import TenantContext
from backend.app.incidents.exceptions import (
    InvalidStateTransitionError,
    InvestigationNotFoundError,
    MissingTenantContextError,
)
from backend.app.incidents.service import IncidentService
from backend.app.main import create_app
from backend.app.orchestration.exceptions import InvestigationResumeError
from backend.app.orchestration.schemas import InvestigationStartRequest
from backend.app.orchestration.service import InvestigationOrchestrationService

TENANT_A = "tenant-a-01"
TENANT_B = "tenant-b-02"

_REPORT = {
    "summary": "pool exhausted",
    "valid": True,
    "citation_valid": True,
    "generation_status": "success",
}


def _context(tenant_id: str) -> TenantContext:
    return TenantContext(tenant_id=tenant_id, actor_subject=TEST_TENANT_SUBJECT)


A = _context(TENANT_A)
B = _context(TENANT_B)


class Principal:
    subject = "alice"


class StubAgent:
    """Deterministic agent double that records every resume invocation."""

    checkpointer = None

    def __init__(self) -> None:
        self.resume_calls: list[dict] = []
        self.resume_error: Exception | None = None
        self.resume_state: dict = {}

    def investigate(self, request, *, tenant=None, thread_id=None, investigation_id=None):
        return {
            "__interrupt__": [{"value": {"type": "approval"}}],
            "investigation_report": dict(_REPORT),
            "execution_status": "pending",
        }

    def resume(self, **kwargs):
        self.resume_calls.append(dict(kwargs))
        if self.resume_error is not None:
            raise self.resume_error
        state = {
            "investigation_report": dict(_REPORT),
            "execution_status": "completed",
            "approval_status": kwargs["decision"],
        }
        state.update(self.resume_state)
        return state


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


def _execute(path: Path, statement: str, params: tuple = ()) -> None:
    connection = sqlite3.connect(str(path))
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(statement, params)
        connection.commit()
    finally:
        connection.close()


def _fetchone(path: Path, statement: str, params: tuple = ()) -> sqlite3.Row:
    connection = sqlite3.connect(str(path))
    connection.row_factory = sqlite3.Row
    try:
        return connection.execute(statement, params).fetchone()
    finally:
        connection.close()


def _counts(path: Path) -> dict[str, int]:
    tables = ("investigations", "approvals", "evidence", "incident_events")
    connection = sqlite3.connect(str(path))
    try:
        return {
            table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in tables
        }
    finally:
        connection.close()


def _client(path: Path, *, tenant_id: str) -> TestClient:
    settings = AuthSettings(
        auth_mode="development",
        dev_auth_enabled=True,
        host="127.0.0.1",
        dev_tenant_id=tenant_id,
    )
    app = create_app(
        db_path=str(path),
        checkpoint_db_path=str(path.parent / "checkpoints.sqlite"),
        auth_settings=settings,
    )
    return TestClient(app)


def _body(response) -> dict:
    body = response.json()
    body["error"].pop("request_id", None)
    return body


@pytest.fixture()
def env(tmp_path):
    path = provision_tenant_database(tmp_path / "app.sqlite", tenant_id=TENANT_A)
    _add_tenant(path, TENANT_B)
    service = IncidentService(db_path=path)
    agent = StubAgent()
    orchestration = InvestigationOrchestrationService(
        incident_service=service, agent=agent
    )
    incident_a = service.create_incident(title="a outage", tenant=A)
    incident_b = service.create_incident(title="b outage", tenant=B)
    started_a = orchestration.start_investigation(
        incident_a.id, InvestigationStartRequest(logs="ERROR a"), tenant=A
    )
    started_b = orchestration.start_investigation(
        incident_b.id, InvestigationStartRequest(logs="ERROR b"), tenant=B
    )
    investigation_a = service.get_investigation(started_a.investigation_id, tenant=A)
    investigation_b = service.get_investigation(started_b.investigation_id, tenant=B)
    approval_a = orchestration.get_approval_for_investigation(
        investigation_a.id, tenant=A
    )
    approval_b = orchestration.get_approval_for_investigation(
        investigation_b.id, tenant=B
    )
    assert approval_a is not None and approval_b is not None
    return SimpleNamespace(
        path=path,
        service=service,
        agent=agent,
        orchestration=orchestration,
        incident_a=incident_a,
        incident_b=incident_b,
        investigation_a=investigation_a,
        investigation_b=investigation_b,
        approval_a=approval_a,
        approval_b=approval_b,
    )


# 1-3. Scoped reads reach own records and never reveal foreign ones.
def test_tenant_a_reads_own_investigation_through_orchestration(env) -> None:
    fetched = env.orchestration.get_investigation(env.investigation_a.id, tenant=A)
    assert fetched.id == env.investigation_a.id
    assert fetched.incident_id == env.incident_a.id


def test_tenant_a_cannot_read_tenant_b_investigation_through_orchestration(env) -> None:
    with pytest.raises(InvestigationNotFoundError):
        env.orchestration.get_investigation(env.investigation_b.id, tenant=A)
    with pytest.raises(InvestigationNotFoundError):
        env.orchestration.get_approval_for_investigation(
            env.investigation_b.id, tenant=A
        )


def test_tenant_a_cannot_read_tenant_b_approval(env) -> None:
    assert env.orchestration.get_approval(env.approval_b.id, tenant=A) is None


# 4. Foreign and nonexistent approval IDs are indistinguishable.
def test_foreign_and_missing_approval_ids_are_indistinguishable(env) -> None:
    foreign = env.orchestration.get_approval(env.approval_b.id, tenant=A)
    missing = env.orchestration.get_approval("does-not-exist", tenant=A)
    assert foreign is None
    assert missing is None
    assert foreign == missing


# 5. An approval pointing at a different investigation is rejected.
def test_approval_for_different_investigation_is_rejected(env) -> None:
    other = env.service.create_investigation(
        incident_id=env.incident_a.id, tenant=A
    )
    _execute(
        env.path,
        "UPDATE approvals SET investigation_id = ? WHERE id = ?",
        (other.id, env.approval_a.id),
    )
    assert (
        env.orchestration.get_approval_for_investigation(
            env.investigation_a.id, tenant=A
        )
        is None
    )
    with pytest.raises(InvalidStateTransitionError):
        env.orchestration.approve_investigation(
            env.investigation_a.id, "approved", tenant=A
        )
    assert env.agent.resume_calls == []


# 6. An approval pointing at a different incident is rejected.
def test_approval_for_different_incident_is_rejected(env) -> None:
    other = env.service.create_incident(title="a other", tenant=A)
    other_investigation = env.service.create_investigation(
        incident_id=other.id, tenant=A
    )

    # The database trigger already refuses an approval whose investigation and
    # incident disagree, even within one tenant.
    with pytest.raises(sqlite3.IntegrityError):
        _execute(
            env.path,
            "UPDATE approvals SET incident_id = ? WHERE id = ?",
            (other.id, env.approval_a.id),
        )

    # Even a structurally consistent move to another parent is never returned
    # for the originally requested investigation.
    _execute(
        env.path,
        "UPDATE approvals SET incident_id = ?, investigation_id = ? WHERE id = ?",
        (other.id, other_investigation.id, env.approval_a.id),
    )
    assert (
        env.orchestration.get_approval_for_investigation(
            env.investigation_a.id, tenant=A
        )
        is None
    )
    with pytest.raises(InvalidStateTransitionError):
        env.orchestration.approve_investigation(
            env.investigation_a.id, "approved", tenant=A
        )
    assert env.agent.resume_calls == []


# 7-8. Missing tenant context fails before database or checkpoint access.
def test_missing_tenant_fails_before_database_access(env, monkeypatch) -> None:
    accessed = {"repository": 0}

    def forbidden(*args, **kwargs):
        accessed["repository"] += 1
        raise AssertionError("repository accessed without tenant context")

    monkeypatch.setattr(env.service.repository, "get_investigation", forbidden)
    monkeypatch.setattr(env.service.repository, "get_approval", forbidden)

    with pytest.raises(MissingTenantContextError):
        env.orchestration.get_investigation(env.investigation_a.id, tenant=None)
    with pytest.raises(MissingTenantContextError):
        env.orchestration.get_approval(env.approval_a.id, tenant=None)
    with pytest.raises(MissingTenantContextError):
        env.orchestration.get_approval_for_investigation(
            env.investigation_a.id, tenant=None
        )
    with pytest.raises(MissingTenantContextError):
        env.orchestration.approve_investigation(
            env.investigation_a.id, "approved", tenant=None
        )
    assert accessed["repository"] == 0


def test_missing_tenant_fails_before_checkpoint_access(env, monkeypatch) -> None:
    def forbidden(**kwargs):
        raise AssertionError("checkpoint resumed without tenant context")

    monkeypatch.setattr(env.agent, "resume", forbidden)
    with pytest.raises(MissingTenantContextError):
        env.orchestration.approve_investigation(
            env.investigation_a.id, "approved", tenant=None
        )
    assert (
        env.service.get_investigation(
            env.investigation_a.id, tenant=A
        ).workflow_status
        == "awaiting_approval"
    )


# 9-11. Cross-tenant resume is refused with no workflow mutation.
def test_tenant_a_cannot_resume_tenant_b_investigation(env) -> None:
    with pytest.raises(InvestigationNotFoundError):
        env.orchestration.approve_investigation(
            env.investigation_b.id,
            "approved",
            principal=Principal(),
            tenant=A,
        )
    assert env.agent.resume_calls == []
    assert (
        env.service.get_investigation(
            env.investigation_b.id, tenant=B
        ).workflow_status
        == "awaiting_approval"
    )


def test_tenant_a_cannot_decide_tenant_b_approval(env) -> None:
    before = _fetchone(
        env.path, "SELECT status FROM approvals WHERE id = ?", (env.approval_b.id,)
    )
    with pytest.raises(InvestigationNotFoundError):
        env.orchestration.approve_investigation(
            env.investigation_b.id, "rejected", tenant=A
        )
    after = _fetchone(
        env.path, "SELECT status FROM approvals WHERE id = ?", (env.approval_b.id,)
    )
    assert before["status"] == after["status"] == "pending"


def test_cross_tenant_resume_performs_no_workflow_mutation(env) -> None:
    before_counts = _counts(env.path)
    before_status = _fetchone(
        env.path,
        "SELECT workflow_status FROM investigations WHERE id = ?",
        (env.investigation_b.id,),
    )["workflow_status"]
    with pytest.raises(InvestigationNotFoundError):
        env.orchestration.approve_investigation(
            env.investigation_b.id, "approved", tenant=A
        )
    assert _counts(env.path) == before_counts
    after_status = _fetchone(
        env.path,
        "SELECT workflow_status FROM investigations WHERE id = ?",
        (env.investigation_b.id,),
    )["workflow_status"]
    assert after_status == before_status == "awaiting_approval"
    assert env.agent.resume_calls == []


# 12. A valid same-tenant approval still resumes and persists.
def test_valid_same_tenant_approval_resumes(env) -> None:
    response = env.orchestration.approve_investigation(
        env.investigation_a.id,
        "approved",
        reason="verified",
        principal=Principal(),
        tenant=A,
    )
    assert response.workflow_status == "completed"
    assert response.approval_status == "approved"
    assert len(env.agent.resume_calls) == 1
    assert (
        env.agent.resume_calls[0]["thread_id"] == env.investigation_a.thread_id
    )

    completed = env.service.get_investigation(env.investigation_a.id, tenant=A)
    assert completed.workflow_status == "completed"
    assert completed.status == "completed"
    approval = env.orchestration.get_approval_for_investigation(
        env.investigation_a.id, tenant=A
    )
    assert approval.status == "approved"
    # Tenant B's workflow is untouched.
    assert (
        env.service.get_investigation(
            env.investigation_b.id, tenant=B
        ).workflow_status
        == "awaiting_approval"
    )


# 13. The invocation tenant is retained through internal persistence callbacks.
def test_tenant_context_retained_through_internal_callbacks(env, monkeypatch) -> None:
    seen: list[str] = []
    original_event = env.service.record_incident_event
    original_update = env.service.update_investigation

    def event_spy(incident_id, event_type, **kwargs):
        seen.append(kwargs["tenant"].tenant_id)
        return original_event(incident_id, event_type, **kwargs)

    def update_spy(investigation_id, data=None, **kwargs):
        seen.append(kwargs["tenant"].tenant_id)
        return original_update(investigation_id, data, **kwargs)

    monkeypatch.setattr(env.service, "record_incident_event", event_spy)
    monkeypatch.setattr(env.service, "update_investigation", update_spy)

    env.orchestration.approve_investigation(
        env.investigation_a.id,
        "approved",
        principal=Principal(),
        tenant=A,
    )
    assert seen
    assert set(seen) == {TENANT_A}


# 14. Graph state cannot override the invocation tenant.
def test_graph_state_tenant_cannot_override_invocation_context(env) -> None:
    env.agent.resume_state = {
        "tenant_id": TENANT_B,
        "tenant": B,
        "investigation_id": env.investigation_b.id,
        "configurable": {"tenant_id": TENANT_B},
    }
    response = env.orchestration.approve_investigation(
        env.investigation_a.id, "approved", tenant=A
    )
    assert response.workflow_status == "completed"

    persisted = _fetchone(
        env.path,
        "SELECT tenant_id, workflow_status FROM investigations WHERE id = ?",
        (env.investigation_a.id,),
    )
    assert persisted["tenant_id"] == TENANT_A
    assert persisted["workflow_status"] == "completed"
    foreign = _fetchone(
        env.path,
        "SELECT tenant_id, workflow_status FROM investigations WHERE id = ?",
        (env.investigation_b.id,),
    )
    assert foreign["tenant_id"] == TENANT_B
    assert foreign["workflow_status"] == "awaiting_approval"


# 15-16. Resume output and failure persistence stay tenant-scoped.
def test_resume_output_persistence_is_tenant_scoped(env) -> None:
    env.orchestration.approve_investigation(
        env.investigation_a.id, "approved", tenant=A
    )
    connection = sqlite3.connect(str(env.path))
    connection.row_factory = sqlite3.Row
    try:
        rows = connection.execute(
            "SELECT tenant_id FROM evidence WHERE investigation_id = ?",
            (env.investigation_a.id,),
        ).fetchall()
        assert all(row["tenant_id"] == TENANT_A for row in rows)
        foreign_rows = connection.execute(
            "SELECT tenant_id FROM evidence WHERE investigation_id = ?",
            (env.investigation_b.id,),
        ).fetchall()
        assert all(row["tenant_id"] == TENANT_B for row in foreign_rows)
    finally:
        connection.close()


def test_resume_failure_persistence_is_tenant_scoped(env) -> None:
    env.agent.resume_error = RuntimeError("failure with api_key=super-secret")
    with pytest.raises(InvestigationResumeError):
        env.orchestration.approve_investigation(
            env.investigation_a.id, "approved", tenant=A
        )

    failed = env.service.get_investigation(env.investigation_a.id, tenant=A)
    assert failed.workflow_status == "resume_failed"
    assert failed.last_error
    assert "super-secret" not in failed.last_error
    assert (
        _fetchone(
            env.path,
            "SELECT tenant_id FROM investigations WHERE id = ?",
            (env.investigation_a.id,),
        )["tenant_id"]
        == TENANT_A
    )
    # Tenant B remains in its pre-resume state.
    assert (
        env.service.get_investigation(
            env.investigation_b.id, tenant=B
        ).workflow_status
        == "awaiting_approval"
    )
    events_b = env.service.list_incident_events(env.incident_b.id, tenant=B)
    assert all(event.event_type != "resume_failed" for event in events_b)


# 17. Concurrent decisions still allow exactly one winner.
def test_concurrent_approval_decisions_allow_one_winner(env) -> None:
    barrier = threading.Barrier(2)

    def decide():
        barrier.wait()
        try:
            env.orchestration.approve_investigation(
                env.investigation_a.id,
                "approved",
                principal=Principal(),
                tenant=A,
            )
            return "ok"
        except InvalidStateTransitionError:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(decide) for _ in range(2)]
        results = [future.result() for future in futures]

    assert sorted(results) == ["conflict", "ok"]
    assert len(env.agent.resume_calls) == 1
    approval = env.orchestration.get_approval_for_investigation(
        env.investigation_a.id, tenant=A
    )
    assert approval.status == "approved"


# 18. Public API failures stay sanitized and foreign lookups are 404.
def test_public_approval_errors_are_sanitized(env) -> None:
    with _client(env.path, tenant_id=TENANT_A) as client:
        own = client.get(f"/api/v1/investigations/{env.investigation_a.id}/approval")
        foreign = client.get(
            f"/api/v1/investigations/{env.investigation_b.id}/approval"
        )
        missing = client.get("/api/v1/investigations/does-not-exist/approval")

    assert own.status_code == 200
    assert own.json()["id"] == env.approval_a.id
    assert foreign.status_code == missing.status_code == 404
    assert _body(foreign) == _body(missing)
    for response in (foreign, missing):
        lowered = response.text.lower()
        for leaked in (TENANT_A, TENANT_B, env.investigation_b.id):
            assert leaked.lower() not in lowered
        assert "sqlite" not in lowered
        assert "select " not in lowered
        assert "traceback" not in lowered
