from __future__ import annotations

import tempfile
from pathlib import Path
from unittest.mock import MagicMock

from backend.app.agent import InvestigationRequest, OpsPilotAgent
from backend.app.agent.thread_ownership import InMemoryThreadOwnershipResolver
from backend.app.auth.models import TenantContext

TENANT = TenantContext(tenant_id="test-tenant-01", actor_subject="test-operator")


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
        from backend.app.agent.models import InvestigationPlan
        from backend.app.rag.models import InvestigationReport

        if output_schema.__name__ == "InvestigationPlan":
            out = InvestigationPlan(
                selected_tools=[],
                rationale="r",
                available_evidence=[],
                missing_information=[],
                proposed_steps=[],
            )
        else:
            out = InvestigationReport(
                summary="s",
                incident_category="x",
                evidence_status="insufficient",
                root_cause_hypotheses=[],
                supporting_evidence=[],
                recommended_actions=[],
                missing_information=[],
                limitations=[],
            )
        res = MagicMock()
        res.output = out
        res.usage = None
        res.model = "fake"
        return res


def _agent_with_resolver(
    thread_id: str, db_path: Path | None = None, in_memory: bool = False
) -> OpsPilotAgent:
    if in_memory:
        agent = OpsPilotAgent(llm_provider=FakeProvider(), in_memory=True)
    elif db_path is not None:
        agent = OpsPilotAgent(llm_provider=FakeProvider(), db_path=db_path)
    else:
        raise ValueError("either db_path or in_memory must be set")
    resolver = InMemoryThreadOwnershipResolver()
    resolver.register(thread_id, TENANT.tenant_id)
    agent.thread_ownership_resolver = resolver
    return agent


def test_sqlite_resume():
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "cp.sqlite"
        agent = _agent_with_resolver("c1", db_path=db)
        req = InvestigationRequest(question="q")
        agent.investigate(req, thread_id="c1", tenant=TENANT)
        agent.close()
        agent2 = _agent_with_resolver("c1", db_path=db)
        state = agent2.resume(thread_id="c1", decision="approved", tenant=TENANT)
        assert state["execution_status"] == "completed"
        agent2.close()


def test_thread_isolation():
    agent = _agent_with_resolver("a", in_memory=True)
    req = InvestigationRequest(question="q")
    agent.investigate(req, thread_id="a", tenant=TENANT)
    agent.investigate(req, thread_id="b", tenant=TENANT)
    st = agent.resume(thread_id="a", decision="approved", tenant=TENANT)
    assert st["thread_id"] == "a"
