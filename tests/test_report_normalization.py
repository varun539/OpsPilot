"""Regression tests for the deterministic LLM report draft boundary.

All inputs are in-memory and deterministic: no network or provider access.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from backend.app.rag.citation_validator import CitationValidator
from backend.app.rag.models import (
    NEUTRAL_INCIDENT_CATEGORY,
    EvidenceStatus,
    InvestigationReport,
    InvestigationReportDraft,
)
from backend.app.rag.normalization import (
    WARN_ALL_DISCARDED,
    WARN_MISSING_OR_EMPTY,
    WARN_NEUTRAL_CATEGORY,
    WARN_UNKNOWN_OR_FABRICATED,
    ReportNormalizationError,
    normalize_generated_report,
    normalize_report_draft,
)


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
    # Omit the key entirely to test the missing-field boundary.
    if ids is not None:
        payload["supporting_chunk_ids"] = ids
    return payload


def _draft_payload(**overrides) -> dict:
    payload = {
        "summary": "Connection pool exhaustion likely caused timeouts.",
        "incident_category": "database",
        "affected_components": ["api", "database"],
        "evidence_status": "sufficient",
        "root_cause_hypotheses": [_hypothesis(["c1"])],
        "supporting_evidence": [
            {
                "chunk_id": "c1",
                "doc_id": "KB-008",
                "title": "Connection pool",
                "reason": "Evidence supports the hypothesis.",
            }
        ],
        "recommended_actions": [
            {
                "description": "Increase pool size",
                "rationale": "Matches retrieved guidance.",
                "supporting_chunk_ids": ["c1"],
                "risk_level": "medium",
                "requires_human_review": True,
            }
        ],
        "missing_information": [],
        "limitations": [],
    }
    payload.update(overrides)
    return payload


def _draft(**overrides) -> InvestigationReportDraft:
    return InvestigationReportDraft.model_validate(_draft_payload(**overrides))


# --- Task 2: the draft boundary permits missing/empty citations ----------


def test_draft_permits_missing_and_empty_ids_but_strict_report_does_not() -> None:
    missing = InvestigationReportDraft.model_validate(
        _draft_payload(root_cause_hypotheses=[_hypothesis(None)])
    )
    assert missing.root_cause_hypotheses[0].supporting_chunk_ids is None

    empty = InvestigationReportDraft.model_validate(
        _draft_payload(root_cause_hypotheses=[_hypothesis([])])
    )
    assert empty.root_cause_hypotheses[0].supporting_chunk_ids == []

    with pytest.raises(ValidationError):
        InvestigationReport.model_validate(
            _draft_payload(root_cause_hypotheses=[_hypothesis(None)])
        )
    with pytest.raises(ValidationError):
        InvestigationReport.model_validate(_draft_payload(root_cause_hypotheses=[_hypothesis([])]))


# --- Task 3: deterministic hypothesis discard rules -----------------------


def test_missing_supporting_chunk_ids_is_discarded() -> None:
    result = normalize_report_draft(_draft(root_cause_hypotheses=[_hypothesis(None)]), ["c1"])

    assert result.all_discarded is True
    assert result.proposed_hypotheses == 1
    assert result.retained_hypotheses == 0
    assert result.discarded_missing_or_empty == 1
    assert result.discarded_unknown_or_fabricated == 0
    assert result.discarded_insufficient_input == 0
    assert result.report.evidence_status == EvidenceStatus.insufficient
    assert result.report.root_cause_hypotheses == []
    assert any(
        "did not provide verifiable evidence references" in limitation
        for limitation in result.report.limitations
    )
    assert any(
        "Verifiable evidence references" in item for item in result.report.missing_information
    )
    assert WARN_MISSING_OR_EMPTY in result.warnings
    assert WARN_ALL_DISCARDED in result.warnings
    metadata = result.to_metadata()
    assert metadata["discarded_hypotheses"] == 1
    assert metadata["all_discarded"] is True


def test_empty_supporting_chunk_ids_is_discarded() -> None:
    result = normalize_report_draft(_draft(root_cause_hypotheses=[_hypothesis([])]), ["c1"])

    assert result.all_discarded is True
    assert result.discarded_missing_or_empty == 1
    assert result.report.evidence_status == EvidenceStatus.insufficient
    assert result.report.root_cause_hypotheses == []


def test_unknown_chunk_ids_are_discarded() -> None:
    result = normalize_report_draft(_draft(root_cause_hypotheses=[_hypothesis(["c2"])]), ["c1"])

    assert result.all_discarded is True
    assert result.discarded_unknown_or_fabricated == 1
    assert result.discarded_missing_or_empty == 0
    assert result.report.evidence_status == EvidenceStatus.insufficient
    assert result.report.root_cause_hypotheses == []
    assert WARN_UNKNOWN_OR_FABRICATED in result.warnings


def test_modified_chunk_ids_are_discarded() -> None:
    draft = _draft(
        root_cause_hypotheses=[
            _hypothesis(["KB-008::chunk::0001-x"]),
            _hypothesis(["kb-008::chunk::0001"]),
        ]
    )
    result = normalize_report_draft(draft, ["KB-008::chunk::0001"])

    assert result.all_discarded is True
    assert result.discarded_unknown_or_fabricated == 2
    assert result.report.root_cause_hypotheses == []


def test_empty_string_ids_are_discarded() -> None:
    result = normalize_report_draft(_draft(root_cause_hypotheses=[_hypothesis([""])]), ["c1"])

    assert result.all_discarded is True
    assert result.discarded_unknown_or_fabricated == 1


def test_valid_evidence_references_are_retained_exactly() -> None:
    draft = _draft(
        root_cause_hypotheses=[
            _hypothesis(["c1", "c2"], title="Pool and CPU pressure"),
        ]
    )
    result = normalize_report_draft(draft, ["c1", "c2"])

    assert result.all_discarded is False
    assert result.proposed_hypotheses == 1
    assert result.retained_hypotheses == 1
    assert result.discarded_hypotheses == 0
    assert result.warnings == ()
    assert result.report.evidence_status == EvidenceStatus.sufficient
    assert [h.supporting_chunk_ids for h in result.report.root_cause_hypotheses] == [["c1", "c2"]]
    # Re-validation of the strict model succeeds.
    assert InvestigationReport.model_validate(result.report.model_dump(mode="json"))


def test_multiple_hypotheses_only_some_supported() -> None:
    draft = _draft(
        root_cause_hypotheses=[
            _hypothesis(["c1"], title="Supported hypothesis"),
            _hypothesis(["c2"], title="Fabricated hypothesis"),
        ]
    )
    result = normalize_report_draft(draft, ["c1"])

    assert result.all_discarded is False
    assert result.proposed_hypotheses == 2
    assert result.retained_hypotheses == 1
    assert result.discarded_hypotheses == 1
    assert result.discarded_unknown_or_fabricated == 1
    assert [h.title for h in result.report.root_cause_hypotheses] == ["Supported hypothesis"]
    assert result.report.evidence_status == EvidenceStatus.sufficient
    assert result.report.incident_category == draft.incident_category
    assert any(
        "1 proposed root-cause hypothesis" in limitation for limitation in result.report.limitations
    )
    metadata = result.to_metadata()
    assert metadata["retained_hypotheses"] == 1
    assert metadata["discarded_hypotheses"] == 1
    assert metadata["discarded_unknown_or_fabricated"] == 1


def test_all_discarded_sets_insufficient_and_preserves_other_fields() -> None:
    draft = _draft(
        root_cause_hypotheses=[
            _hypothesis(["missing"], title="Fabricated one"),
            _hypothesis([], title="Empty citations"),
            _hypothesis(None, title="Missing citations"),
        ]
    )
    result = normalize_report_draft(draft, ["c1"])

    assert result.all_discarded is True
    assert result.proposed_hypotheses == 3
    assert result.retained_hypotheses == 0
    assert result.discarded_missing_or_empty == 2
    assert result.discarded_unknown_or_fabricated == 1
    assert result.report.evidence_status == EvidenceStatus.insufficient
    assert result.report.root_cause_hypotheses == []
    # Unrelated valid report information is preserved, but a definitive
    # root-cause category must not survive when no hypothesis is retained.
    assert result.report.summary == draft.summary
    assert result.report.incident_category == NEUTRAL_INCIDENT_CATEGORY
    assert result.report.incident_category != draft.incident_category
    assert result.report.affected_components == draft.affected_components
    assert [a.description for a in result.report.recommended_actions] == ["Increase pool size"]
    assert any(
        "did not provide verifiable evidence references" in limitation
        for limitation in result.report.limitations
    )
    assert any(
        "Incident category is neutral" in limitation for limitation in result.report.limitations
    )
    assert WARN_NEUTRAL_CATEGORY in result.warnings
    assert any(
        "Verifiable evidence references" in item for item in result.report.missing_information
    )
    # Discarded hypothesis text is not retained as a root cause.
    assert "Fabricated one" not in [
        hypothesis.title for hypothesis in result.report.root_cause_hypotheses
    ]


def test_supported_hypotheses_retain_specific_category() -> None:
    draft = _draft(
        incident_category="database_pool",
        root_cause_hypotheses=[
            _hypothesis(["c1"], title="Supported hypothesis"),
            _hypothesis(["unknown"], title="Unsupported hypothesis"),
        ],
    )
    result = normalize_report_draft(draft, ["c1"])

    assert result.retained_hypotheses == 1
    assert result.discarded_hypotheses == 1
    assert result.report.evidence_status == EvidenceStatus.sufficient
    assert result.report.incident_category == "database_pool"
    assert WARN_NEUTRAL_CATEGORY not in result.warnings


def test_insufficient_with_zero_hypotheses_uses_neutral_category() -> None:
    draft = _draft(
        incident_category="database_pool",
        evidence_status="insufficient",
        root_cause_hypotheses=[],
    )
    result = normalize_report_draft(draft, ["c1"])

    assert result.proposed_hypotheses == 0
    assert result.retained_hypotheses == 0
    assert result.report.evidence_status == EvidenceStatus.insufficient
    assert result.report.incident_category == NEUTRAL_INCIDENT_CATEGORY
    assert WARN_NEUTRAL_CATEGORY in result.warnings
    assert any(
        "Incident category is neutral" in limitation for limitation in result.report.limitations
    )


def test_insufficient_input_discards_all_proposed_hypotheses() -> None:
    draft = _draft(
        evidence_status="insufficient",
        root_cause_hypotheses=[
            _hypothesis(["c1"], title="Valid-looking but rejected"),
            _hypothesis(["c2"], title="Also rejected"),
        ],
        missing_information=["More logs needed"],
    )
    result = normalize_report_draft(draft, ["c1"])

    assert result.all_discarded is True
    assert result.retained_hypotheses == 0
    assert result.discarded_insufficient_input == 2
    assert result.discarded_missing_or_empty == 0
    assert result.discarded_unknown_or_fabricated == 0
    assert result.report.evidence_status == EvidenceStatus.insufficient
    assert result.report.root_cause_hypotheses == []
    assert result.report.missing_information[0] == "More logs needed"
    assert any(
        "reported insufficient evidence" in limitation for limitation in result.report.limitations
    )
    assert WARN_ALL_DISCARDED in result.warnings
    assert "insufficient_evidence_input" in result.warnings
    assert result.report.incident_category == NEUTRAL_INCIDENT_CATEGORY
    assert WARN_NEUTRAL_CATEGORY in result.warnings


def test_empty_proposed_hypotheses_do_not_force_insufficient() -> None:
    result = normalize_report_draft(_draft(root_cause_hypotheses=[]), ["c1"])

    assert result.proposed_hypotheses == 0
    assert result.retained_hypotheses == 0
    assert result.discarded_hypotheses == 0
    assert result.all_discarded is False
    assert result.report.evidence_status == EvidenceStatus.sufficient
    assert result.report.root_cause_hypotheses == []


def test_empty_allowed_ids_discard_all_hypotheses() -> None:
    result = normalize_report_draft(_draft(), [])

    assert result.all_discarded is True
    assert result.report.evidence_status == EvidenceStatus.insufficient
    assert result.report.root_cause_hypotheses == []


def test_normalizer_does_not_mutate_the_input_draft() -> None:
    draft = _draft(
        root_cause_hypotheses=[
            _hypothesis(["c1"], title="Supported"),
            _hypothesis(["c2"], title="Fabricated"),
        ]
    )
    normalize_report_draft(draft, ["c1"])

    assert len(draft.root_cause_hypotheses) == 2
    assert draft.root_cause_hypotheses[0].supporting_chunk_ids == ["c1"]
    assert draft.root_cause_hypotheses[1].supporting_chunk_ids == ["c2"]


# --- Task 4: unrelated failures remain failures ---------------------------


def test_unrelated_invalid_field_is_not_silently_dropped() -> None:
    payload = _draft_payload(
        recommended_actions=[
            {
                "description": "Do something",
                "rationale": "Rationale",
                "supporting_chunk_ids": ["c1"],
                "risk_level": "low",
                "requires_human_review": False,
            }
        ]
    )
    with pytest.raises(ValidationError):
        InvestigationReportDraft.model_validate(payload)

    with pytest.raises(ReportNormalizationError):
        normalize_generated_report(payload, ["c1"])


def test_invalid_evidence_status_is_not_silently_normalized() -> None:
    with pytest.raises(ValidationError):
        InvestigationReportDraft.model_validate(_draft_payload(evidence_status="maybe"))
    with pytest.raises(ReportNormalizationError):
        normalize_generated_report(_draft_payload(evidence_status="maybe"), ["c1"])


# --- Task 4/6: CitationValidator remains authoritative --------------------


def test_citation_validator_rejects_fabricated_action_surviving_normalization() -> None:
    draft = _draft(
        root_cause_hypotheses=[_hypothesis(["c1"])],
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
    result = normalize_report_draft(draft, ["c1"])

    # The valid hypothesis survives; the action is not silently dropped.
    assert result.retained_hypotheses == 1
    assert result.discarded_hypotheses == 0
    assert result.report.evidence_status == EvidenceStatus.sufficient

    validation = CitationValidator().validate(
        result.report,
        [{"chunk_id": "c1", "chunk_text": "genuine evidence"}],
    )
    assert validation.valid is False
    assert validation.unknown_ids == {"fabricated"}
    assert any("fabricated" in error for error in validation.errors)
