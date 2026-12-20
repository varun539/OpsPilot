"""Deterministic normalization between LLM report drafts and the strict model.

The LLM boundary may emit a draft with missing or empty citation lists. This
module is the single shared boundary that:

* keeps only hypotheses whose ``supporting_chunk_ids`` are present, non-empty,
  and exactly equal to IDs in the caller-provided allowed evidence set;
* discards hypotheses with missing, fabricated, altered, or unknown IDs without
  inventing replacements;
* converts the result into the strict :class:`InvestigationReport`, re-running
  all Pydantic validators and leaving unrelated invalid fields to fail loudly;
* records safe, bounded counts and warning codes for observability and review.

No raw provider content, prompts, exception messages, or secrets are logged or
included in the result.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Iterable

from pydantic import ValidationError

from .models import (
    NEUTRAL_INCIDENT_CATEGORY,
    EvidenceStatus,
    InvestigationReport,
    InvestigationReportDraft,
    RootCauseHypothesis,
)

logger = logging.getLogger(__name__)

#: Safe, machine-readable warning codes. These values are persisted in
#: normalization metadata and workflow events; they never contain report content.
WARN_MISSING_OR_EMPTY = "missing_or_empty_supporting_chunk_ids"
WARN_UNKNOWN_OR_FABRICATED = "unknown_or_fabricated_supporting_chunk_ids"
WARN_INSUFFICIENT_INPUT = "insufficient_evidence_input"
WARN_ALL_DISCARDED = "all_hypotheses_discarded"
WARN_NEUTRAL_CATEGORY = "neutral_incident_category"


class ReportNormalizationError(ValueError):
    """Raised when a draft cannot be converted into the strict report.

    This is a boundary failure, not a reason to silently drop unrelated fields.
    Callers should surface the existing provider/validation failure behavior.
    """


@dataclass(frozen=True)
class NormalizationResult:
    """Normalized report plus safe observability metadata."""

    report: InvestigationReport
    proposed_hypotheses: int
    retained_hypotheses: int
    discarded_hypotheses: int
    discarded_missing_or_empty: int
    discarded_unknown_or_fabricated: int
    discarded_insufficient_input: int
    all_discarded: bool
    warnings: tuple[str, ...]

    def to_metadata(self) -> dict[str, Any]:
        """Return a JSON-safe, content-free metadata block."""
        return {
            "proposed_hypotheses": self.proposed_hypotheses,
            "retained_hypotheses": self.retained_hypotheses,
            "discarded_hypotheses": self.discarded_hypotheses,
            "discarded_missing_or_empty": self.discarded_missing_or_empty,
            "discarded_unknown_or_fabricated": self.discarded_unknown_or_fabricated,
            "discarded_insufficient_input": self.discarded_insufficient_input,
            "all_discarded": self.all_discarded,
            "warnings": list(self.warnings),
        }


def coerce_report_draft(output: Any) -> InvestigationReportDraft:
    """Coerce a provider result into the draft boundary DTO.

    Strict :class:`InvestigationReport` instances and plain mappings are both
    accepted so existing provider doubles and already-validated outputs keep
    working. Anything that does not satisfy the draft boundary is a boundary
    failure; unrelated fields are never dropped.
    """
    if isinstance(output, InvestigationReportDraft):
        return output
    if isinstance(output, dict):
        try:
            return InvestigationReportDraft.model_validate(output)
        except ValidationError as exc:
            raise ReportNormalizationError("provider output failed draft validation") from exc
    if isinstance(output, InvestigationReport):
        try:
            return InvestigationReportDraft.model_validate(output.model_dump(mode="json"))
        except ValidationError as exc:
            raise ReportNormalizationError("provider output failed draft validation") from exc
    if hasattr(output, "model_dump"):
        try:
            return InvestigationReportDraft.model_validate(output.model_dump(mode="json"))
        except Exception as exc:
            raise ReportNormalizationError("provider output failed draft validation") from exc
    raise ReportNormalizationError("provider output was not a structured report")


def normalize_report_draft(
    draft: InvestigationReportDraft,
    allowed_chunk_ids: Iterable[str],
) -> NormalizationResult:
    """Return a strict report containing only verifiable hypotheses.

    ``allowed_chunk_ids`` must be the exact IDs from the prepared evidence
    context (for example ``EvidenceContext.allowed_chunk_ids``). Matching is
    exact string equality; no IDs are inferred, inferred associations, or
    invented.
    """
    allowed = {str(chunk_id) for chunk_id in allowed_chunk_ids if chunk_id}
    proposed = list(draft.root_cause_hypotheses)
    kept: list[RootCauseHypothesis] = []
    missing_or_empty = 0
    unknown_or_fabricated = 0
    insufficient_input = 0

    if draft.evidence_status == EvidenceStatus.insufficient:
        # The model itself says the evidence is insufficient: retain none of
        # its proposed hypotheses, even if some IDs happen to be valid.
        insufficient_input = len(proposed)
    else:
        for hypothesis in proposed:
            ids = hypothesis.supporting_chunk_ids
            if ids is None or not ids:
                missing_or_empty += 1
                continue
            if any(not chunk_id or chunk_id not in allowed for chunk_id in ids):
                unknown_or_fabricated += 1
                continue
            kept.append(
                RootCauseHypothesis(
                    title=hypothesis.title,
                    explanation=hypothesis.explanation,
                    supporting_chunk_ids=list(ids),
                    evidence_strength=hypothesis.evidence_strength,
                )
            )

    discarded_total = missing_or_empty + unknown_or_fabricated + insufficient_input
    all_discarded = bool(proposed) and not kept
    new_status = EvidenceStatus.insufficient if all_discarded else draft.evidence_status
    # Never retain a definitive root-cause category when the final report is
    # insufficient and no hypothesis survived normalization.
    neutralized_category = new_status == EvidenceStatus.insufficient and not kept

    limitations = list(draft.limitations)
    missing_information = list(draft.missing_information)
    if neutralized_category and draft.incident_category != NEUTRAL_INCIDENT_CATEGORY:
        limitations.append(
            "Incident category is neutral because no root-cause hypotheses were retained."
        )

    if all_discarded:
        if draft.evidence_status == EvidenceStatus.insufficient:
            limitations.append(
                "The model reported insufficient evidence; proposed root-cause "
                "hypotheses were not retained."
            )
        else:
            limitations.append(
                "The model did not provide verifiable evidence references for its "
                "hypotheses; all proposed root-cause hypotheses were discarded."
            )
        missing_information.append(
            "Verifiable evidence references for the proposed root-cause hypotheses."
        )
    elif discarded_total > 0:
        limitations.append(
            f"{discarded_total} proposed root-cause hypothesis(es) were discarded "
            "because they referenced evidence that was not retrieved or was not "
            "an exact chunk ID; only hypotheses with verifiable evidence are retained."
        )

    warnings: list[str] = []
    if missing_or_empty:
        warnings.append(WARN_MISSING_OR_EMPTY)
    if unknown_or_fabricated:
        warnings.append(WARN_UNKNOWN_OR_FABRICATED)
    if insufficient_input:
        warnings.append(WARN_INSUFFICIENT_INPUT)
    if all_discarded:
        warnings.append(WARN_ALL_DISCARDED)
    if neutralized_category and draft.incident_category != NEUTRAL_INCIDENT_CATEGORY:
        warnings.append(WARN_NEUTRAL_CATEGORY)

    payload = draft.model_dump(mode="json")
    payload["root_cause_hypotheses"] = [hypothesis.model_dump(mode="json") for hypothesis in kept]
    if neutralized_category:
        payload["incident_category"] = NEUTRAL_INCIDENT_CATEGORY
    payload["evidence_status"] = new_status.value
    payload["missing_information"] = missing_information
    payload["limitations"] = limitations

    try:
        # Constructing/validating the strict model re-runs every existing
        # Pydantic validator, including the insufficient/hypothesis rule.
        report = InvestigationReport.model_validate(payload)
    except ValidationError as exc:
        # A draft that passed the boundary but still cannot become a strict
        # report is a boundary failure. Do not discard unrelated fields.
        raise ReportNormalizationError("normalized draft failed strict report validation") from exc

    result = NormalizationResult(
        report=report,
        proposed_hypotheses=len(proposed),
        retained_hypotheses=len(kept),
        discarded_hypotheses=discarded_total,
        discarded_missing_or_empty=missing_or_empty,
        discarded_unknown_or_fabricated=unknown_or_fabricated,
        discarded_insufficient_input=insufficient_input,
        all_discarded=all_discarded,
        warnings=tuple(warnings),
    )
    logger.info(
        "normalized report draft: proposed=%d retained=%d discarded=%d "
        "all_discarded=%s warnings=%s",
        len(proposed),
        len(kept),
        discarded_total,
        all_discarded,
        list(warnings),
    )
    return result


def normalize_generated_report(
    output: Any,
    allowed_chunk_ids: Iterable[str],
) -> NormalizationResult:
    """Coerce a provider result and normalize it against allowed evidence IDs."""
    draft = coerce_report_draft(output)
    return normalize_report_draft(draft, allowed_chunk_ids)
