"""Validated models for the OpsPilot RAG investigation pipeline."""

from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class EvidenceStatus(str, Enum):
    sufficient = "sufficient"
    insufficient = "insufficient"


class EvidenceStrength(str, Enum):
    low = "low"
    medium = "medium"
    high = "high"


class RiskLevel(str, Enum):
    low = "low"
    medium = "medium"
    high = "high"
    critical = "critical"


class RetrievedEvidence(BaseModel):
    """One evidence chunk supplied to the RAG model."""

    model_config = ConfigDict(extra="allow")

    chunk_id: str = Field(min_length=1)
    doc_id: str = ""
    title: str = ""
    source_path: str = ""
    chunk_text: str
    metadata: dict[str, Any] = Field(default_factory=dict)
    #: Original identifiers preserved for display/audit; ``chunk_id`` and
    #: ``doc_id`` remain the tenant-namespaced internal identities.
    source_doc_id: str = ""
    source_chunk_id: str = ""
    semantic_rank: int | None = None
    bm25_rank: int | None = None
    rrf_score: float | None = None
    final_rank: int | None = None


#: Neutral category used when evidence is insufficient and no root-cause
#: hypothesis is retained. It describes the observed symptom without asserting
#: a cause.
NEUTRAL_INCIDENT_CATEGORY = "API Availability / HTTP 503"


class EvidenceReference(BaseModel):
    """A structured reference to an evidence chunk."""

    model_config = ConfigDict(extra="forbid")

    chunk_id: str = Field(min_length=1)
    doc_id: str = ""
    title: str = ""
    reason: str = ""


class RootCauseHypothesis(BaseModel):
    """A possible root cause, explicitly tied to evidence."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, description="Short title of the hypothesis.")
    explanation: str = Field(
        min_length=1, description="Explanation of why this hypothesis is plausible."
    )
    supporting_chunk_ids: list[str] = Field(
        min_length=1,
        description=(
            "Non-empty list of exact chunk_id values copied from the supplied "
            "evidence that support this hypothesis. Every ID must exist in the "
            "retrieved evidence; do not invent, abbreviate, or substitute IDs."
        ),
    )
    evidence_strength: EvidenceStrength = Field(
        description="Strength of the supporting evidence: low, medium, or high."
    )


class RecommendedAction(BaseModel):
    """A recommended next step. Production actions are never auto-executed."""

    model_config = ConfigDict(extra="forbid")

    description: str = Field(min_length=1, description="Description of the recommended action.")
    rationale: str = Field(min_length=1, description="Reasoning for the recommended action.")
    supporting_chunk_ids: list[str] = Field(
        default_factory=list,
        description=(
            "Exact chunk_id values copied from the supplied evidence that support "
            "this action. Do not invent or substitute IDs."
        ),
    )
    risk_level: RiskLevel = Field(description="Risk level: low, medium, high, or critical.")
    requires_human_review: bool = True

    @field_validator("requires_human_review")
    @classmethod
    def _review_required(cls, value: bool) -> bool:
        if value is not True:
            raise ValueError("recommended actions must require human review")
        return value


class InvestigationReport(BaseModel):
    """Structured investigation output produced by the LLM."""

    model_config = ConfigDict(extra="forbid")

    summary: str = Field(min_length=1, description="Brief summary of the investigation findings.")
    incident_category: str = Field(min_length=1, description="Category of the incident.")
    affected_components: list[str] = Field(
        default_factory=list, description="List of affected component names."
    )
    evidence_status: EvidenceStatus = Field(
        description=(
            "Whether the evidence is sufficient to support a conclusion: "
            "'sufficient' or 'insufficient'."
        )
    )
    root_cause_hypotheses: list[RootCauseHypothesis] = Field(
        default_factory=list,
        description=(
            "List of root-cause hypotheses. Every hypothesis must include a "
            "non-empty supporting_chunk_ids list of exact evidence chunk IDs."
        ),
    )
    supporting_evidence: list[EvidenceReference | str] = Field(
        default_factory=list, description="Structured evidence references cited in the report."
    )
    recommended_actions: list[RecommendedAction] = Field(
        default_factory=list,
        description="Recommended next steps, each requiring human review.",
    )
    missing_information: list[str] = Field(
        default_factory=list, description="Information missing to reach a conclusion."
    )
    limitations: list[str] = Field(
        default_factory=list, description="Limitations of the investigation."
    )

    @model_validator(mode="after")
    def _validate_evidence_rules(self) -> "InvestigationReport":
        if self.evidence_status == EvidenceStatus.insufficient and self.root_cause_hypotheses:
            raise ValueError("insufficient evidence cannot include root-cause hypotheses")
        for hypothesis in self.root_cause_hypotheses:
            if not hypothesis.supporting_chunk_ids:
                raise ValueError("root-cause hypothesis requires supporting chunk ids")
        return self


class RootCauseHypothesisDraft(BaseModel):
    """LLM-boundary hypothesis that tolerates missing or empty citations.

    This is a dedicated draft DTO for provider output. It is not the persisted
    domain model: ``InvestigationReport`` and ``RootCauseHypothesis`` keep their
    strict non-empty citation requirement and are used for every persisted or
    returned report.
    """

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, description="Short title of the hypothesis.")
    explanation: str = Field(
        min_length=1, description="Explanation of why this hypothesis is plausible."
    )
    supporting_chunk_ids: list[str] | None = Field(
        default=None,
        description=(
            "DRAFT-ONLY boundary: the field may be missing, null, or empty so the "
            "model output can be inspected safely. Exact allowed chunk IDs are "
            "enforced deterministically by the report normalizer before a strict "
            "InvestigationReport is constructed. Never persist this draft directly."
        ),
    )
    evidence_strength: EvidenceStrength = Field(
        description="Strength of the supporting evidence: low, medium, or high."
    )


class InvestigationReportDraft(BaseModel):
    """Dedicated LLM-boundary DTO for a structured investigation report draft.

    It mirrors the regular fields of :class:`InvestigationReport` but permits a
    missing, null, or empty ``supporting_chunk_ids`` list on draft hypotheses.
    The draft is not the persisted domain model: the shared normalizer discards
    unverifiable hypotheses and constructs a strict :class:`InvestigationReport`.
    """

    model_config = ConfigDict(extra="forbid")

    summary: str = Field(min_length=1, description="Brief summary of the investigation findings.")
    incident_category: str = Field(min_length=1, description="Category of the incident.")
    affected_components: list[str] = Field(
        default_factory=list, description="List of affected component names."
    )
    evidence_status: EvidenceStatus = Field(
        description=(
            "Whether the evidence is sufficient to support a conclusion: "
            "'sufficient' or 'insufficient'."
        )
    )
    root_cause_hypotheses: list[RootCauseHypothesisDraft] = Field(
        default_factory=list,
        description=(
            "Proposed root-cause hypotheses. Hypotheses without verifiable, "
            "exact evidence references are discarded before final validation."
        ),
    )
    supporting_evidence: list[EvidenceReference | str] = Field(
        default_factory=list, description="Structured evidence references cited in the report."
    )
    recommended_actions: list[RecommendedAction] = Field(
        default_factory=list,
        description="Recommended next steps, each requiring human review.",
    )
    missing_information: list[str] = Field(
        default_factory=list, description="Information missing to reach a conclusion."
    )
    limitations: list[str] = Field(
        default_factory=list, description="Limitations of the investigation."
    )


class RAGResponse(BaseModel):
    """Final validated response returned by the RAG service."""

    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1)
    report: InvestigationReport
    retrieved_evidence: list[RetrievedEvidence] = Field(default_factory=list)
    source_references: list[dict[str, Any]] = Field(default_factory=list)
    retrieval_metadata: dict[str, Any] = Field(default_factory=dict)
    provider: str = ""
    model: str = ""
    usage: dict[str, Any] | None = None
    generation_status: str
    valid: bool
    citation_valid: bool
    validation_errors: list[str] = Field(default_factory=list)
