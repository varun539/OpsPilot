"""Tests for RAG orchestration."""

from __future__ import annotations

import pytest

from backend.app.auth.models import TenantContext
from backend.app.llm.base import LLMResult
from backend.app.rag.generator import RAGService
from backend.app.rag.models import InvestigationReport
from backend.app.rag.prompts import SYSTEM_PROMPT, build_user_prompt

TENANT = TenantContext("test-tenant-01", "test-operator")


class FakeRetrieval:
    def __init__(self, results):
        self.results = results
        self.calls = []

    def search(self, question, **kwargs):
        self.calls.append((question, kwargs))
        return self.results


class FakeProvider:
    def __init__(self, report=None, error=None):
        self.model = "fake-model"
        self.report = report
        self.error = error
        self.calls = []

    def generate_structured(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return LLMResult(output=self.report, model=self.model, usage={"total_tokens": 10})


def _report(chunk_id="c1"):
    return InvestigationReport.model_validate(
        {
            "summary": "Likely pool exhaustion.",
            "incident_category": "database",
            "affected_components": ["db"],
            "evidence_status": "sufficient",
            "root_cause_hypotheses": [
                {
                    "title": "Pool exhaustion",
                    "explanation": "Connections not released.",
                    "supporting_chunk_ids": [chunk_id],
                    "evidence_strength": "medium",
                }
            ],
            "recommended_actions": [
                {
                    "description": "Inspect pool",
                    "rationale": "Evidence supports inspection.",
                    "supporting_chunk_ids": [chunk_id],
                    "risk_level": "low",
                    "requires_human_review": True,
                }
            ],
            "missing_information": [],
            "limitations": [],
        }
    )


def _evidence():
    return [
        {
            "chunk_id": "c1",
            "doc_id": "KB-008",
            "title": "Pool",
            "source_path": "docs/pool.md",
            "chunk_text": "QueuePool exhausted.",
            "metadata": {},
            "final_rank": 1,
            "rrf_score": 0.5,
        }
    ]


def test_retrieval_to_context_and_generation():
    retrieval = FakeRetrieval(_evidence())
    provider = FakeProvider(report=_report())
    service = RAGService(retrieval_engine=retrieval, llm_provider=provider)
    response = service.investigate("pool exhausted", top_k=3, tenant=TENANT)
    assert response.generation_status == "success"
    assert response.valid is True
    assert response.citation_valid is True
    assert response.retrieved_evidence[0].chunk_id == "c1"
    assert response.retrieval_metadata["retrieved_count"] == 1
    assert provider.calls


def test_insufficient_evidence_empty_retrieval():
    retrieval = FakeRetrieval([])
    provider = FakeProvider(report=_report())
    service = RAGService(retrieval_engine=retrieval, llm_provider=provider)
    response = service.investigate("unknown issue", tenant=TENANT)
    assert response.generation_status == "insufficient_evidence"
    assert response.report.evidence_status.value == "insufficient"
    assert provider.calls == []


def test_provider_error():
    retrieval = FakeRetrieval(_evidence())
    provider = FakeProvider(error=RuntimeError("boom"))
    service = RAGService(retrieval_engine=retrieval, llm_provider=provider)
    response = service.investigate("pool exhausted", tenant=TENANT)
    assert response.generation_status == "provider_error"
    assert response.valid is False
    # Persisted/returned report errors carry a stable code, not provider text.
    assert response.validation_errors[0] == "REPORT_GENERATION_FAILED"
    assert "boom" not in response.validation_errors[0]


def test_invalid_citations():
    retrieval = FakeRetrieval(_evidence())
    provider = FakeProvider(report=_report(chunk_id="unknown"))
    service = RAGService(retrieval_engine=retrieval, llm_provider=provider)
    response = service.investigate("pool exhausted", tenant=TENANT)
    assert response.generation_status == "citation_validation_failed"
    assert response.citation_valid is False
    assert response.valid is False


def test_repeated_requests():
    retrieval = FakeRetrieval(_evidence())
    provider = FakeProvider(report=_report())
    service = RAGService(retrieval_engine=retrieval, llm_provider=provider)
    r1 = service.investigate("q1", tenant=TENANT)
    r2 = service.investigate("q2", tenant=TENANT)
    assert r1.question == "q1"
    assert r2.question == "q2"


def test_metadata_preservation():
    retrieval = FakeRetrieval(_evidence())
    provider = FakeProvider(report=_report())
    service = RAGService(retrieval_engine=retrieval, llm_provider=provider)
    response = service.investigate("pool exhausted", filters={"doc_id": "KB-008"}, tenant=TENANT)
    assert response.retrieval_metadata["filters"] == {"doc_id": "KB-008"}


def test_invalid_question():
    service = RAGService(retrieval_engine=FakeRetrieval([]), llm_provider=FakeProvider())
    with pytest.raises(ValueError):
        service.investigate("   ", tenant=TENANT)


def test_system_prompt_mandates_supporting_chunk_ids():
    assert "supporting_chunk_ids" in SYSTEM_PROMPT
    assert "MUST contain a non-empty" in SYSTEM_PROMPT
    assert "Never omit this field" in SYSTEM_PROMPT
    assert "exact ``chunk_id``" in SYSTEM_PROMPT
    assert "do not invent" in SYSTEM_PROMPT.lower() or "Do not invent" in SYSTEM_PROMPT
    assert "evidence_status" in SYSTEM_PROMPT


def test_build_user_prompt_includes_allowed_chunk_ids():
    prompt = build_user_prompt(
        "question",
        "[EVIDENCE 1]\nchunk_id: c1\n",
        allowed_chunk_ids=["c1", "c2"],
    )
    assert "Allowed evidence chunk IDs" in prompt
    assert "c1" in prompt
    assert "c2" in prompt


def test_build_user_prompt_omits_allowed_ids_when_none():
    prompt = build_user_prompt("question", "[EVIDENCE 1]\nchunk_id: c1\n")
    assert "Allowed evidence chunk IDs" not in prompt


def test_generator_supplies_allowed_chunk_ids_in_prompt():
    class CapturingProvider:
        def __init__(self):
            self.model = "fake"
            self.captured_prompt = None

        def generate_structured(self, **kwargs):
            self.captured_prompt = kwargs.get("user_input", "")
            return LLMResult(
                output=_report_dict(),
                model=self.model,
                usage={"total_tokens": 10},
            )

    retrieval = FakeRetrieval(_evidence())
    provider = CapturingProvider()
    service = RAGService(retrieval_engine=retrieval, llm_provider=provider)
    response = service.investigate("pool exhausted", top_k=3, tenant=TENANT)
    assert response.generation_status == "success"
    assert provider.captured_prompt is not None
    assert "Allowed evidence chunk IDs" in provider.captured_prompt
    assert "c1" in provider.captured_prompt


def _report_dict():
    return {
        "summary": "Likely pool exhaustion.",
        "incident_category": "database",
        "affected_components": ["db"],
        "evidence_status": "sufficient",
        "root_cause_hypotheses": [
            {
                "title": "Pool exhaustion",
                "explanation": "Connections not released.",
                "supporting_chunk_ids": ["c1"],
                "evidence_strength": "medium",
            }
        ],
        "recommended_actions": [
            {
                "description": "Inspect pool",
                "rationale": "Evidence supports inspection.",
                "supporting_chunk_ids": ["c1"],
                "risk_level": "low",
                "requires_human_review": True,
            }
        ],
        "missing_information": [],
        "limitations": [],
    }
