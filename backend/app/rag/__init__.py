"""Retrieval-augmented investigation pipeline for OpsPilot."""

from __future__ import annotations

from .citation_validator import CitationValidationError, CitationValidator
from .context_builder import ContextBuilder, EvidenceContext, build_context
from .generator import RAGService
from .models import (
    NEUTRAL_INCIDENT_CATEGORY,
    EvidenceReference,
    EvidenceStatus,
    EvidenceStrength,
    InvestigationReport,
    InvestigationReportDraft,
    RAGResponse,
    RecommendedAction,
    RetrievedEvidence,
    RiskLevel,
    RootCauseHypothesis,
    RootCauseHypothesisDraft,
)
from .normalization import (
    NormalizationResult,
    ReportNormalizationError,
    normalize_generated_report,
    normalize_report_draft,
)
from .prompts import SYSTEM_PROMPT

__all__ = [
    "CitationValidator",
    "CitationValidationError",
    "ContextBuilder",
    "build_context",
    "EvidenceContext",
    "RAGService",
    "EvidenceStatus",
    "EvidenceStrength",
    "InvestigationReport",
    "InvestigationReportDraft",
    "NEUTRAL_INCIDENT_CATEGORY",
    "RAGResponse",
    "RetrievedEvidence",
    "RiskLevel",
    "RootCauseHypothesis",
    "RootCauseHypothesisDraft",
    "RecommendedAction",
    "EvidenceReference",
    "ReportNormalizationError",
    "NormalizationResult",
    "normalize_generated_report",
    "normalize_report_draft",
    "SYSTEM_PROMPT",
]
