from __future__ import annotations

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


def _agent_with_resolver(thread_id: str) -> OpsPilotAgent:
    agent = OpsPilotAgent(llm_provider=FakeProvider(), in_memory=True)
    resolver = InMemoryThreadOwnershipResolver()
    resolver.register(thread_id, TENANT.tenant_id)
    agent.thread_ownership_resolver = resolver
    return agent


def test_resume_approved():
    agent = _agent_with_resolver("h1")
    req = InvestigationRequest(question="q")
    agent.investigate(req, thread_id="h1", tenant=TENANT)
    state = agent.resume(thread_id="h1", decision="approved", tenant=TENANT)
    assert state["approval_status"] == "approved"
    assert state["execution_status"] == "completed"


def test_resume_rejected():
    agent = _agent_with_resolver("h2")
    req = InvestigationRequest(question="q")
    agent.investigate(req, thread_id="h2", tenant=TENANT)
    state = agent.resume(thread_id="h2", decision="rejected", tenant=TENANT)
    assert state["approval_status"] == "rejected"
    assert state["execution_status"] == "rejected"


def test_invalid_decision():
    agent = _agent_with_resolver("h3")
    req = InvestigationRequest(question="q")
    agent.investigate(req, thread_id="h3", tenant=TENANT)
    state = agent.resume(thread_id="h3", decision="maybe", tenant=TENANT)
    assert state["approval_status"] == "invalid"
    assert state["execution_status"] == "failed"