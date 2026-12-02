"""Central, safe representation of persisted workflow failures.

Tenant-owned records must never carry raw exception text. ``investigations.last_error``,
incident-event ``metadata``, investigation report error lists and MCP error responses
may be read by any authenticated tenant member, so an exception message can expose SQL,
filesystem paths, credentials, provider response bodies or stack traces.

This module is the single place that converts a caught exception into a deterministic,
bounded representation. It only ever returns fixed, application-owned codes and a small
fixed set of classification fields. It never calls ``str(exc)`` or ``repr(exc)``, never
serialises exception attributes and never reads the exception message. Truncation and
substring redaction are deliberately not used: arbitrary exception content cannot be
made safe that way.

Exception classes are mapped explicitly. Unknown exceptions map to
``UNEXPECTED_INTERNAL_ERROR``. The original exception stays available to callers for
internal logging and exception chaining; it is not part of the persisted value.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any

# ---------------------------------------------------------------------------
# Stable error codes. These values are persisted and may be returned by APIs, so
# they are part of the read contract: change them only with a deliberate
# compatibility decision.
# ---------------------------------------------------------------------------

INVESTIGATION_EXECUTION_FAILED = "INVESTIGATION_EXECUTION_FAILED"
INVESTIGATION_INCOMPLETE = "INVESTIGATION_INCOMPLETE"
INVESTIGATION_PERSISTENCE_FAILED = "INVESTIGATION_PERSISTENCE_FAILED"
PLANNER_EXECUTION_FAILED = "PLANNER_EXECUTION_FAILED"
DIAGNOSTIC_TOOL_FAILED = "DIAGNOSTIC_TOOL_FAILED"
RETRIEVAL_FAILED = "RETRIEVAL_FAILED"
CORRELATION_FAILED = "CORRELATION_FAILED"
REPORT_GENERATION_FAILED = "REPORT_GENERATION_FAILED"
APPROVAL_RESUME_FAILED = "APPROVAL_RESUME_FAILED"
RESUME_STATE_UNAVAILABLE = "RESUME_STATE_UNAVAILABLE"
RESUME_PERSISTENCE_FAILED = "RESUME_PERSISTENCE_FAILED"

PROVIDER_UNAVAILABLE = "PROVIDER_UNAVAILABLE"
PROVIDER_INVALID_RESPONSE = "PROVIDER_INVALID_RESPONSE"
PROVIDER_AUTHENTICATION_FAILED = "PROVIDER_AUTHENTICATION_FAILED"
PROVIDER_RATE_LIMITED = "PROVIDER_RATE_LIMITED"
PROVIDER_REFUSED = "PROVIDER_REFUSED"
PROVIDER_MISCONFIGURED = "PROVIDER_MISCONFIGURED"
AI_SERVICE_UNAVAILABLE = "AI_SERVICE_UNAVAILABLE"

DATABASE_WRITE_FAILED = "DATABASE_WRITE_FAILED"
DATABASE_UNAVAILABLE = "DATABASE_UNAVAILABLE"
TENANT_SCHEMA_NOT_READY = "TENANT_SCHEMA_NOT_READY"
MISSING_TENANT_CONTEXT = "MISSING_TENANT_CONTEXT"
TENANT_BOUNDARY_VIOLATION = "TENANT_BOUNDARY_VIOLATION"
UNKNOWN_TENANT = "UNKNOWN_TENANT"
IMMUTABLE_FIELD = "IMMUTABLE_FIELD"
DUPLICATE_RECORD = "DUPLICATE_RECORD"
INVALID_STATE_TRANSITION = "INVALID_STATE_TRANSITION"
INVALID_INPUT = "INVALID_INPUT"
RECORD_NOT_FOUND = "RECORD_NOT_FOUND"
ORCHESTRATION_FAILED = "ORCHESTRATION_FAILED"
UNEXPECTED_INTERNAL_ERROR = "UNEXPECTED_INTERNAL_ERROR"

# ---------------------------------------------------------------------------
# Categories and workflow stages. Both are fixed vocabularies.
# ---------------------------------------------------------------------------

CATEGORY_WORKFLOW = "workflow"
CATEGORY_PROVIDER = "provider"
CATEGORY_DATABASE = "database"
CATEGORY_TENANT = "tenant"
CATEGORY_VALIDATION = "validation"
CATEGORY_INTERNAL = "internal"

STAGE_INVESTIGATION_START = "investigation_start"
STAGE_INVESTIGATION_RESUME = "investigation_resume"
STAGE_RESULT_PERSISTENCE = "result_persistence"
STAGE_EVIDENCE_PERSISTENCE = "evidence_persistence"
STAGE_PLANNER = "planner"
STAGE_DIAGNOSTIC = "diagnostic"
STAGE_RETRIEVAL = "retrieval"
STAGE_REPORT_GENERATION = "report_generation"
STAGE_APPROVAL_RESUME = "approval_resume"

CATEGORY_BY_CODE: dict[str, str] = {
    INVESTIGATION_EXECUTION_FAILED: CATEGORY_WORKFLOW,
    INVESTIGATION_INCOMPLETE: CATEGORY_WORKFLOW,
    INVESTIGATION_PERSISTENCE_FAILED: CATEGORY_WORKFLOW,
    PLANNER_EXECUTION_FAILED: CATEGORY_PROVIDER,
    DIAGNOSTIC_TOOL_FAILED: CATEGORY_WORKFLOW,
    RETRIEVAL_FAILED: CATEGORY_WORKFLOW,
    CORRELATION_FAILED: CATEGORY_WORKFLOW,
    REPORT_GENERATION_FAILED: CATEGORY_PROVIDER,
    APPROVAL_RESUME_FAILED: CATEGORY_WORKFLOW,
    RESUME_STATE_UNAVAILABLE: CATEGORY_WORKFLOW,
    RESUME_PERSISTENCE_FAILED: CATEGORY_WORKFLOW,
    PROVIDER_UNAVAILABLE: CATEGORY_PROVIDER,
    PROVIDER_INVALID_RESPONSE: CATEGORY_PROVIDER,
    PROVIDER_AUTHENTICATION_FAILED: CATEGORY_PROVIDER,
    PROVIDER_RATE_LIMITED: CATEGORY_PROVIDER,
    PROVIDER_REFUSED: CATEGORY_PROVIDER,
    PROVIDER_MISCONFIGURED: CATEGORY_PROVIDER,
    AI_SERVICE_UNAVAILABLE: CATEGORY_PROVIDER,
    DATABASE_WRITE_FAILED: CATEGORY_DATABASE,
    DATABASE_UNAVAILABLE: CATEGORY_DATABASE,
    TENANT_SCHEMA_NOT_READY: CATEGORY_DATABASE,
    MISSING_TENANT_CONTEXT: CATEGORY_TENANT,
    TENANT_BOUNDARY_VIOLATION: CATEGORY_TENANT,
    UNKNOWN_TENANT: CATEGORY_TENANT,
    IMMUTABLE_FIELD: CATEGORY_TENANT,
    DUPLICATE_RECORD: CATEGORY_VALIDATION,
    INVALID_STATE_TRANSITION: CATEGORY_VALIDATION,
    INVALID_INPUT: CATEGORY_VALIDATION,
    RECORD_NOT_FOUND: CATEGORY_VALIDATION,
    ORCHESTRATION_FAILED: CATEGORY_WORKFLOW,
    UNEXPECTED_INTERNAL_ERROR: CATEGORY_INTERNAL,
}

#: Codes whose underlying condition is usually transient. Callers may override
#: this per failure path; the code itself never changes.
RETRYABLE_CODES = frozenset(
    {
        PROVIDER_UNAVAILABLE,
        PROVIDER_RATE_LIMITED,
        AI_SERVICE_UNAVAILABLE,
        DATABASE_UNAVAILABLE,
    }
)


@dataclass(frozen=True)
class SanitizedError:
    """The only error representation allowed in a tenant-owned record.

    ``code`` is a stable application-owned identifier. ``category`` and
    ``workflow_stage`` are fixed vocabularies. Nothing here is derived from the
    exception message.
    """

    code: str
    category: str
    workflow_stage: str
    retryable: bool

    def as_text(self) -> str:
        """Return the string form persisted in ``Investigation.last_error``."""
        return self.code

    def as_metadata(self) -> dict[str, Any]:
        """Return the dict form persisted in event/report error fields."""
        return {
            "code": self.code,
            "category": self.category,
            "workflow_stage": self.workflow_stage,
            "retryable": self.retryable,
        }


def make_error(
    code: str,
    *,
    stage: str,
    category: str | None = None,
    retryable: bool | None = None,
) -> SanitizedError:
    """Build a sanitized error from an application-owned code.

    Used for failures that are detected without a directly matching exception
    (for example an invalid report that never completed the workflow).
    """
    resolved_category = category or CATEGORY_BY_CODE.get(code, CATEGORY_INTERNAL)
    resolved_retryable = code in RETRYABLE_CODES if retryable is None else retryable
    return SanitizedError(
        code=code,
        category=resolved_category,
        workflow_stage=stage,
        retryable=resolved_retryable,
    )


def _classify(exc: BaseException) -> tuple[str, str]:
    """Map an exception class to ``(code, category)``.

    Imports are local so this module never participates in a package import
    cycle (``backend.app.orchestration`` imports its service at package import).
    Only exception types are inspected; the message is never read.
    """
    from backend.app.incidents import exceptions as incident_errors
    from backend.app.llm import exceptions as llm_errors
    from backend.app.orchestration import exceptions as orchestration_errors

    if isinstance(exc, llm_errors.LLMTimeoutError):
        return PROVIDER_UNAVAILABLE, CATEGORY_PROVIDER
    if isinstance(exc, llm_errors.LLMAuthenticationError):
        return PROVIDER_AUTHENTICATION_FAILED, CATEGORY_PROVIDER
    if isinstance(exc, llm_errors.LLMRateLimitError):
        return PROVIDER_RATE_LIMITED, CATEGORY_PROVIDER
    if isinstance(exc, llm_errors.LLMRefusalError):
        return PROVIDER_REFUSED, CATEGORY_PROVIDER
    if isinstance(exc, llm_errors.LLMConfigurationError):
        return PROVIDER_MISCONFIGURED, CATEGORY_PROVIDER
    if isinstance(exc, llm_errors.LLMIncompleteOutputError):
        return PROVIDER_INVALID_RESPONSE, CATEGORY_PROVIDER
    if isinstance(exc, llm_errors.LLMResponseError):
        return PROVIDER_INVALID_RESPONSE, CATEGORY_PROVIDER
    if isinstance(exc, llm_errors.LLMError):
        return PROVIDER_UNAVAILABLE, CATEGORY_PROVIDER

    if isinstance(exc, orchestration_errors.AIServiceUnavailableError):
        return AI_SERVICE_UNAVAILABLE, CATEGORY_PROVIDER
    if isinstance(exc, orchestration_errors.InvestigationStartError):
        return INVESTIGATION_EXECUTION_FAILED, CATEGORY_WORKFLOW
    if isinstance(exc, orchestration_errors.InvestigationResumeError):
        return APPROVAL_RESUME_FAILED, CATEGORY_WORKFLOW
    if isinstance(exc, orchestration_errors.OrchestrationError):
        return ORCHESTRATION_FAILED, CATEGORY_WORKFLOW

    if isinstance(
        exc,
        (
            incident_errors.IncidentNotFoundError,
            incident_errors.TicketNotFoundError,
            incident_errors.InvestigationNotFoundError,
            incident_errors.ApprovalNotFoundError,
            incident_errors.ResolutionNotFoundError,
        ),
    ):
        return RECORD_NOT_FOUND, CATEGORY_VALIDATION
    if isinstance(exc, incident_errors.MissingTenantContextError):
        return MISSING_TENANT_CONTEXT, CATEGORY_TENANT
    if isinstance(exc, incident_errors.TenantSchemaNotReadyError):
        return TENANT_SCHEMA_NOT_READY, CATEGORY_DATABASE
    if isinstance(exc, incident_errors.TenantBoundaryError):
        return TENANT_BOUNDARY_VIOLATION, CATEGORY_TENANT
    if isinstance(exc, incident_errors.UnknownTenantError):
        return UNKNOWN_TENANT, CATEGORY_TENANT
    if isinstance(exc, incident_errors.ImmutableFieldError):
        return IMMUTABLE_FIELD, CATEGORY_TENANT
    if isinstance(exc, incident_errors.DuplicateRecordError):
        return DUPLICATE_RECORD, CATEGORY_VALIDATION
    if isinstance(exc, incident_errors.InvalidStateTransitionError):
        return INVALID_STATE_TRANSITION, CATEGORY_VALIDATION
    if isinstance(exc, incident_errors.InvalidInputError):
        return INVALID_INPUT, CATEGORY_VALIDATION
    if isinstance(exc, incident_errors.DatabaseWriteError):
        return DATABASE_WRITE_FAILED, CATEGORY_DATABASE

    if isinstance(exc, sqlite3.OperationalError):
        return DATABASE_WRITE_FAILED, CATEGORY_DATABASE
    if isinstance(exc, sqlite3.Error):
        return DATABASE_WRITE_FAILED, CATEGORY_DATABASE
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return PROVIDER_UNAVAILABLE, CATEGORY_PROVIDER

    return UNEXPECTED_INTERNAL_ERROR, CATEGORY_INTERNAL


def sanitize_exception(
    exc: BaseException,
    *,
    stage: str,
    code: str | None = None,
    category: str | None = None,
    retryable: bool | None = None,
) -> SanitizedError:
    """Return the safe persisted representation of ``exc``.

    ``code``/``category``/``retryable`` let a workflow path name the failure it
    actually observed (for example ``EVIDENCE_PERSISTENCE_FAILED``) while the
    exception still supplies the fallback classification.
    """
    mapped_code, mapped_category = _classify(exc)
    return make_error(
        code or mapped_code,
        stage=stage,
        category=category or (mapped_category if code is None else None),
        retryable=retryable,
    )


def safe_error_code(
    exc: BaseException,
    *,
    stage: str,
    code: str | None = None,
    category: str | None = None,
    retryable: bool | None = None,
) -> str:
    """Convenience wrapper returning only the stable code."""
    return sanitize_exception(
        exc, stage=stage, code=code, category=category, retryable=retryable
    ).code


__all__ = [
    "SanitizedError",
    "make_error",
    "sanitize_exception",
    "safe_error_code",
    "CATEGORY_BY_CODE",
    "RETRYABLE_CODES",
    "UNEXPECTED_INTERNAL_ERROR",
    "PROVIDER_UNAVAILABLE",
    "DATABASE_WRITE_FAILED",
]
