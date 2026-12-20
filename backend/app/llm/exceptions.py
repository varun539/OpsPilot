"""Exceptions raised by OpsPilot LLM providers."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable

# ---------------------------------------------------------------------------
# Safe, machine-readable diagnostic categories. These values may be persisted
# in observability records; they never contain exception messages, response
# bodies, headers, credentials or raw prompts.
# ---------------------------------------------------------------------------
DIAG_HTTP_RESPONSE = "http_response"
DIAG_TRANSPORT_ERROR = "transport_error"
DIAG_NON_JSON = "non_json_response"
DIAG_MISSING_CANDIDATE = "missing_candidate"
DIAG_REFUSAL = "refusal"
DIAG_OUTPUT_TRUNCATION = "output_truncation"
DIAG_EMPTY_OUTPUT = "empty_output"
DIAG_INVALID_JSON = "invalid_json"
DIAG_PYDANTIC_VALIDATION = "pydantic_validation_failure"

#: Maximum number of validation errors recorded in a single diagnostic.
#: Bounds record size and prevents a single failure from flooding diagnostics.
_MAX_DIAGNOSTIC_ERRORS = 10
#: Segments of a Pydantic error ``loc`` may contain arbitrary strings; only
#: identifier-safe characters are kept so paths can be persisted without
#: leaking request or response content.
_SEGMENT_RE = re.compile(r"[^A-Za-z0-9_-]")
_MAX_SEGMENT_LEN = 100


def sanitize_validation_errors(
    errors: Iterable[Any], limit: int = _MAX_DIAGNOSTIC_ERRORS
) -> list[dict[str, str]]:
    """Return safe, bounded ``{"path", "type}`` entries from Pydantic errors.

    Only the error ``loc`` (converted to a dotted path) and the error ``type``
    code are kept. ``input``, ``ctx``, ``msg`` and every other field that can
    echo request content, response content or exception text are deliberately
    dropped. Each path segment is sanitized to identifier-safe characters and
    length-bounded; the total number of entries is capped by ``limit``.
    """
    entries: list[dict[str, str]] = []
    for error in errors or []:
        if len(entries) >= limit:
            break
        if not isinstance(error, dict):
            continue
        loc = error.get("loc") or ()
        segments = [_sanitize_path_segment(segment) for segment in loc]
        path = ".".join(segment for segment in segments if segment)
        error_type = error.get("type")
        if not path or not isinstance(error_type, str):
            continue
        entries.append({"path": path, "type": error_type})
    return entries


def _sanitize_path_segment(segment: Any) -> str:
    text = str(segment)
    text = _SEGMENT_RE.sub("_", text)
    return text[:_MAX_SEGMENT_LEN]


@dataclass(frozen=True)
class LLMDiagnostic:
    """Structured, safe diagnostic metadata for an LLM provider failure.

    ``category`` is a fixed vocabulary. ``http_status`` is recorded only for
    failures where an HTTP response was actually received (the status code is
    not a secret). ``finish_reason`` is recorded only for candidate-level
    finish reasons. ``validation_errors`` carries only safe, bounded
    ``{"path", "type"}`` entries derived from a Pydantic ``ValidationError``:
    nothing here is derived from the exception message.
    """

    category: str
    http_status: int | None = None
    finish_reason: str | None = None
    validation_errors: list[dict[str, str]] | None = None


class LLMError(Exception):
    """Base class for provider failures.

    Carries an optional :class:`LLMDiagnostic` that classifies the failure
    stage without exposing the exception message, response body or credentials.
    Client-visible sanitized error codes are still derived solely from the
    exception class (see ``backend.app.error_safety._classify``).
    """

    def __init__(self, *args: Any, diagnostic: LLMDiagnostic | None = None) -> None:
        super().__init__(*args)
        self.diagnostic = diagnostic


class LLMConfigurationError(LLMError):
    """Raised when provider configuration is missing or invalid."""


class LLMTimeoutError(LLMError):
    """Raised when a provider request times out."""


class LLMAuthenticationError(LLMError):
    """Raised when provider authentication fails."""


class LLMRateLimitError(LLMError):
    """Raised when a provider rate limit or free-tier quota is exhausted."""


class LLMRefusalError(LLMError):
    """Raised when the provider refuses to produce output."""


class LLMIncompleteOutputError(LLMError):
    """Raised when the provider response is incomplete or unparsed."""


class LLMResponseError(LLMError):
    """Raised when provider output cannot be interpreted."""
