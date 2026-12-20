"""Integration tests for normalized report drafts through every generation path.

All providers are deterministic mocks; no real Gemini or network calls are made.
"""

from __future__ import annotations

from typing import Any

from backend.app.agent.nodes import _synthesize_with_provider
from backend.app.auth.models import TenantContext
from backend.app.llm.base import LLMResult, LLMUsage
from backend.app.rag.generator import RAGService
from backend.app.rag.models import (
    NEUTRAL_INCIDENT_CATEGORY,
    EvidenceStatus,
    InvestigationReportDraft,
)

TENANT = TenantContext(tenant_id="test-tenant-01", actor_subject="test-operator")
EVIDENCE_CHUNK_ID = "KB-008::chunk::0001"


def _evidence(chunk_id: str = EVIDENCE_CHUNK_ID) -> dict[str, Any]:
    return {
        "chunk_id": chunk_id,
        "doc_id": "KB-008",
        "title": "Connection pool",
        "source_path": "data/knowledge_base/KB-008.md",
        "chunk_text": "QueuePool exhausted under load.",
        "metadata": {"tenant_id": TENANT.tenant_id},
        "final_rank": 1,
        "rrf_score": 0.5,
    }


def _hypothesis(
    ids: list[str] | None = None,
    *,
    title: str = "Pool exhaustion",
    explanation: str = "Connections were not released.",
    strength: str = "high",
) -> dict:
    payload = {
        "title": title,
        "explanation": explanation,
        "evidence_strength": strength,
    }
    if ids is not None:
        payload["supporting_chunk_ids"] = ids
    return payload


def _draft_payload(**overrides) -> dict:
    payload = {
        "summary": "Connection pool exhaustion likely caused timeouts.",
        "incident_category": "database",
        "affected_components": ["api", "database"],
        "evidence_status": "sufficient",
        "root_cause_hypotheses": [_hypothesis([EVIDENCE_CHUNK_ID])],
        "supporting_evidence": [
            {
                "chunk_id": EVIDENCE_CHUNK_ID,
                "doc_id": "KB-008",
                "title": "Connection pool",
                "reason": "Evidence supports the hypothesis.",
            }
        ],
        "recommended_actions": [
            {
                "description": "Increase pool size",
                "rationale": "Matches retrieved guidance.",
                "supporting_chunk_ids": [EVIDENCE_CHUNK_ID],
                "risk_level": "medium",
                "requires_human_review": True,
            }
        ],
        "missing_information": [],
        "limitations": [],
    }
    payload.update(overrides)
    return payload


class FakeRetrieval:
    def __init__(self, results: list[dict[str, Any]]) -> None:
        self.results = results
        self.calls: list[dict[str, Any]] = []

    def search(self, question: str, **kwargs: Any) -> list[dict[str, Any]]:
        self.calls.append({"question": question, **kwargs})
        return self.results


class ScriptedProvider:
    provider_name = "scripted"
    model = "scripted-model"

    def __init__(self, report: Any = None, error: Exception | None = None) -> None:
        self.report = report
        self.error = error
        self.calls: list[dict[str, Any]] = []

    def generate_structured(self, **kwargs: Any) -> LLMResult:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return LLMResult(
            output=self.report,
            model=self.model,
            usage=LLMUsage(prompt_tokens=5, completion_tokens=7, total_tokens=12),
        )


def _normalization_metadata(response) -> dict:
    return response.retrieval_metadata["normalization"]


# --- Task 5: RAGService.investigate and investigate_with_evidence ----------


def test_investigate_recovers_missing_supporting_chunk_ids() -> None:
    provider = ScriptedProvider(_draft_payload(root_cause_hypotheses=[_hypothesis(None)]))
    service = RAGService(retrieval_engine=FakeRetrieval([_evidence()]), llm_provider=provider)

    response = service.investigate("Synthetic pool exhaustion", tenant=TENANT, top_k=1)

    assert provider.calls[0]["output_schema"] is InvestigationReportDraft
    assert response.generation_status == "success"
    assert response.valid is True
    assert response.citation_valid is True
    assert response.report.evidence_status.value == "insufficient"
    assert response.report.root_cause_hypotheses == []
    assert any(
        "did not provide verifiable evidence references" in limitation
        for limitation in response.report.limitations
    )
    metadata = _normalization_metadata(response)
    assert metadata["proposed_hypotheses"] == 1
    assert metadata["retained_hypotheses"] == 0
    assert metadata["discarded_hypotheses"] == 1
    assert metadata["all_discarded"] is True
    assert "missing_or_empty_supporting_chunk_ids" in metadata["warnings"]


def test_investigate_with_evidence_recovers_empty_supporting_chunk_ids() -> None:
    provider = ScriptedProvider(_draft_payload(root_cause_hypotheses=[_hypothesis([])]))
    service = RAGService(retrieval_engine=FakeRetrieval([_evidence()]), llm_provider=provider)

    response = service.investigate_with_evidence(
        "Synthetic pool exhaustion",
        [_evidence()],
        tenant=TENANT,
    )

    assert provider.calls[0]["output_schema"] is InvestigationReportDraft
    assert response.generation_status == "success"
    assert response.report.evidence_status.value == "insufficient"
    assert response.report.root_cause_hypotheses == []
    assert response.report.incident_category == NEUTRAL_INCIDENT_CATEGORY
    metadata = _normalization_metadata(response)
    assert metadata["discarded_missing_or_empty"] == 1
    assert metadata["all_discarded"] is True
    assert "neutral_incident_category" in metadata["warnings"]


def test_partial_retention_through_generation() -> None:
    provider = ScriptedProvider(
        _draft_payload(
            root_cause_hypotheses=[
                _hypothesis([EVIDENCE_CHUNK_ID], title="Supported hypothesis"),
                _hypothesis(["fabricated"], title="Fabricated hypothesis"),
            ]
        )
    )
    service = RAGService(retrieval_engine=FakeRetrieval([_evidence()]), llm_provider=provider)

    response = service.investigate("Synthetic pool exhaustion", tenant=TENANT, top_k=1)

    assert response.generation_status == "success"
    assert response.report.evidence_status.value == "sufficient"
    assert [h.title for h in response.report.root_cause_hypotheses] == ["Supported hypothesis"]
    assert [h.supporting_chunk_ids for h in response.report.root_cause_hypotheses] == [
        [EVIDENCE_CHUNK_ID]
    ]
    assert response.report.incident_category == "database"
    metadata = _normalization_metadata(response)
    assert metadata["proposed_hypotheses"] == 2
    assert metadata["retained_hypotheses"] == 1
    assert metadata["discarded_hypotheses"] == 1
    assert metadata["discarded_unknown_or_fabricated"] == 1
    assert metadata["all_discarded"] is False
    assert any(
        "1 proposed root-cause hypothesis" in limitation
        for limitation in response.report.limitations
    )


def test_all_discarded_through_generation() -> None:
    provider = ScriptedProvider(
        _draft_payload(
            root_cause_hypotheses=[
                _hypothesis(["unknown"], title="Unknown"),
                _hypothesis([], title="Empty"),
                _hypothesis(None, title="Missing"),
            ]
        )
    )
    service = RAGService(retrieval_engine=FakeRetrieval([_evidence()]), llm_provider=provider)

    response = service.investigate("Synthetic pool exhaustion", tenant=TENANT, top_k=1)

    assert response.generation_status == "success"
    assert response.report.evidence_status.value == "insufficient"
    assert response.report.root_cause_hypotheses == []
    assert any(
        "did not provide verifiable evidence references" in limitation
        for limitation in response.report.limitations
    )
    metadata = _normalization_metadata(response)
    assert metadata["proposed_hypotheses"] == 3
    assert metadata["retained_hypotheses"] == 0
    assert metadata["discarded_hypotheses"] == 3
    assert metadata["all_discarded"] is True


def test_insufficient_input_discards_hypotheses_through_generation() -> None:
    provider = ScriptedProvider(
        _draft_payload(
            evidence_status="insufficient",
            root_cause_hypotheses=[
                _hypothesis([EVIDENCE_CHUNK_ID], title="Valid-looking"),
                _hypothesis(["unknown"], title="Unknown"),
            ],
        )
    )
    service = RAGService(retrieval_engine=FakeRetrieval([_evidence()]), llm_provider=provider)

    response = service.investigate("Synthetic pool exhaustion", tenant=TENANT, top_k=1)

    assert response.generation_status == "success"
    assert response.report.evidence_status.value == "insufficient"
    assert response.report.root_cause_hypotheses == []
    metadata = _normalization_metadata(response)
    assert metadata["discarded_insufficient_input"] == 2
    assert metadata["discarded_missing_or_empty"] == 0
    assert metadata["discarded_unknown_or_fabricated"] == 0
    assert metadata["all_discarded"] is True
    assert response.report.incident_category == NEUTRAL_INCIDENT_CATEGORY
    assert "neutral_incident_category" in metadata["warnings"]


def test_valid_report_still_success_with_zero_discards() -> None:
    provider = ScriptedProvider(_draft_payload())
    service = RAGService(retrieval_engine=FakeRetrieval([_evidence()]), llm_provider=provider)

    response = service.investigate("Synthetic pool exhaustion", tenant=TENANT, top_k=1)

    assert provider.calls[0]["output_schema"] is InvestigationReportDraft
    assert response.generation_status == "success"
    assert response.report.evidence_status.value == "sufficient"
    assert [h.supporting_chunk_ids for h in response.report.root_cause_hypotheses] == [
        [EVIDENCE_CHUNK_ID]
    ]
    metadata = _normalization_metadata(response)
    assert metadata["proposed_hypotheses"] == 1
    assert metadata["retained_hypotheses"] == 1
    assert metadata["discarded_hypotheses"] == 0
    assert metadata["all_discarded"] is False
    assert metadata["warnings"] == []
    assert response.report.incident_category == "database"


def test_unrelated_invalid_field_is_provider_error() -> None:
    provider = ScriptedProvider(
        _draft_payload(
            recommended_actions=[
                {
                    "description": "Inspect pool",
                    "rationale": "Evidence supports inspection.",
                    "supporting_chunk_ids": [EVIDENCE_CHUNK_ID],
                    "risk_level": "low",
                    "requires_human_review": False,
                }
            ]
        )
    )
    service = RAGService(retrieval_engine=FakeRetrieval([_evidence()]), llm_provider=provider)

    response = service.investigate("Synthetic pool exhaustion", tenant=TENANT, top_k=1)

    assert response.generation_status == "provider_error"
    assert response.valid is False
    assert response.validation_errors == ["REPORT_GENERATION_FAILED"]
    # The invalid draft is not repaired by dropping the offending action.
    assert "normalization" not in response.retrieval_metadata


def test_citation_validator_still_rejects_fabricated_action() -> None:
    provider = ScriptedProvider(
        _draft_payload(
            root_cause_hypotheses=[_hypothesis([EVIDENCE_CHUNK_ID])],
            recommended_actions=[
                {
                    "description": "Inspect pool",
                    "rationale": "Evidence supports inspection.",
                    "supporting_chunk_ids": ["fabricated"],
                    "risk_level": "low",
                    "requires_human_review": True,
                }
            ],
        )
    )
    service = RAGService(retrieval_engine=FakeRetrieval([_evidence()]), llm_provider=provider)

    response = service.investigate("Synthetic pool exhaustion", tenant=TENANT, top_k=1)

    assert response.generation_status == "citation_validation_failed"
    assert response.valid is False
    assert response.citation_valid is False
    assert any("fabricated" in error for error in response.validation_errors)
    # The valid hypothesis survives normalization; only citation validation
    # rejects the unrelated fabricated action.
    metadata = _normalization_metadata(response)
    assert metadata["retained_hypotheses"] == 1
    assert metadata["discarded_hypotheses"] == 0
    assert response.report.root_cause_hypotheses[0].supporting_chunk_ids == [EVIDENCE_CHUNK_ID]


def test_no_evidence_uses_neutral_category() -> None:
    provider = ScriptedProvider(_draft_payload())
    service = RAGService(retrieval_engine=FakeRetrieval([]), llm_provider=provider)

    response = service.investigate("Synthetic pool exhaustion", tenant=TENANT, top_k=1)

    assert response.generation_status == "insufficient_evidence"
    assert response.report.evidence_status == EvidenceStatus.insufficient
    assert response.report.incident_category == NEUTRAL_INCIDENT_CATEGORY
    assert response.report.root_cause_hypotheses == []
    assert provider.calls == []


# --- Task 5: Agent _synthesize_with_provider ------------------------------


def test_agent_synthesize_with_provider_recovers_missing_ids() -> None:
    provider = ScriptedProvider(_draft_payload(root_cause_hypotheses=[_hypothesis(None)]))

    response = _synthesize_with_provider(
        provider,
        "Synthetic pool exhaustion",
        [_evidence()],
        {},
        None,
    )

    assert provider.calls[0]["output_schema"] is InvestigationReportDraft
    assert response.generation_status == "success"
    assert response.report.evidence_status.value == "insufficient"
    assert response.report.root_cause_hypotheses == []
    assert response.report.incident_category == NEUTRAL_INCIDENT_CATEGORY
    metadata = _normalization_metadata(response)
    assert metadata["discarded_hypotheses"] == 1
    assert "neutral_incident_category" in metadata["warnings"]
    assert metadata["all_discarded"] is True
