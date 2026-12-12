"""Finite vocabulary and sanitization for investigation execution events.

Execution events describe what the backend actually did. They are not an audit
log for arbitrary business actions, and they are never constructed in the
frontend. Metadata is bounded and redacted before persistence so a provider
error, a retrieved document title, or an operator-supplied update cannot leak
secrets or grow without limit.
"""

from __future__ import annotations

import json
import re
from typing import Any

from backend.app.investigation_tools.sanitization import redact_text

STAGE_RECEIVED = "received"
STAGE_VALIDATION = "validation"
STAGE_CLASSIFICATION = "classification"
STAGE_RETRIEVAL = "retrieval"
STAGE_PLANNING = "planning"
STAGE_DIAGNOSTICS = "diagnostics"
STAGE_CORRELATION = "correlation"
STAGE_REPORT_GENERATION = "report_generation"
STAGE_REPORT_VALIDATION = "report_validation"
STAGE_HUMAN_REVIEW = "human_review"
STAGE_APPROVAL = "approval"
STAGE_RESUME = "resume"
STAGE_COMPLETION = "completion"

STAGES = frozenset(
    {
        STAGE_RECEIVED,
        STAGE_VALIDATION,
        STAGE_CLASSIFICATION,
        STAGE_RETRIEVAL,
        STAGE_PLANNING,
        STAGE_DIAGNOSTICS,
        STAGE_CORRELATION,
        STAGE_REPORT_GENERATION,
        STAGE_REPORT_VALIDATION,
        STAGE_HUMAN_REVIEW,
        STAGE_APPROVAL,
        STAGE_RESUME,
        STAGE_COMPLETION,
    }
)

STATUS_COMPLETED = "completed"
STATUS_RUNNING = "running"
STATUS_AWAITING_APPROVAL = "awaiting_approval"
STATUS_FAILED = "failed"
STATUS_SKIPPED = "skipped"
STATUS_RESUMING = "resuming"

STATUSES = frozenset(
    {
        STATUS_COMPLETED,
        STATUS_RUNNING,
        STATUS_AWAITING_APPROVAL,
        STATUS_FAILED,
        STATUS_SKIPPED,
        STATUS_RESUMING,
    }
)

EVENT_TYPES = frozenset(
    {
        "approval_decision",
        "approval_pending",
        "diagnostic_tool",
        "evidence_correlated",
        "human_review_requested",
        "incident_classified",
        "investigation_planned",
        "investigation_received",
        "knowledge_retrieved",
        "report_generated",
        "report_validated",
        "request_validation",
        "workflow_finished",
        "workflow_resumed",
    }
)

MAX_METADATA_JSON_CHARS = 8_000
MAX_METADATA_DEPTH = 3
MAX_METADATA_ITEMS = 20
MAX_METADATA_STRING = 500

# These are count fields, not credentials. They are allowed only by exact name
# and only when their values are validated non-negative integers below.
_ALLOWED_USAGE_KEYS = frozenset(
    {"prompt_tokens", "completion_tokens", "total_tokens"}
)

_FORBIDDEN_KEY_PARTS = (
    "api_key",
    "apikey",
    "authorization",
    "connection_string",
    "cookie",
    "dsn",
    "password",
    "prompt",
    "secret",
    "token",
)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _safe_string(value: Any) -> str:
    text = redact_text(value if isinstance(value, str) else str(value))
    text = _CONTROL_CHARS_RE.sub(" ", text)
    return " ".join(text.split())[:MAX_METADATA_STRING]


def _sanitize(value: Any, depth: int) -> Any:
    if depth > MAX_METADATA_DEPTH:
        return "<truncated>"
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if value == value and value not in {float("inf"), float("-inf")} else None
    if isinstance(value, str):
        return _safe_string(value)
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= MAX_METADATA_ITEMS:
                cleaned["_truncated_keys"] = True
                break
            safe_key = _safe_string(key)[:80] or "field"
            if safe_key in _ALLOWED_USAGE_KEYS:
                # Usage counts are numeric facts, not secrets. Do not accept
                # strings, floats, bools or negative values under these names.
                cleaned[safe_key] = (
                    item
                    if isinstance(item, int)
                    and not isinstance(item, bool)
                    and item >= 0
                    else None
                )
            elif any(part in safe_key.lower() for part in _FORBIDDEN_KEY_PARTS):
                cleaned[safe_key] = "<redacted>"
            else:
                cleaned[safe_key] = _sanitize(item, depth + 1)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [_sanitize(item, depth + 1) for item in list(value)[:MAX_METADATA_ITEMS]]
    return _safe_string(value)


def sanitize_event_metadata(metadata: dict[str, Any] | None) -> dict[str, Any]:
    """Return bounded, redacted metadata safe for tenant-visible storage."""
    if not metadata:
        return {}
    cleaned = _sanitize(metadata, 0)
    if not isinstance(cleaned, dict):
        return {"value": cleaned}
    try:
        encoded = json.dumps(cleaned, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return {"truncated": True}
    if len(encoded) > MAX_METADATA_JSON_CHARS:
        keys = sorted(str(key) for key in cleaned)[:MAX_METADATA_ITEMS]
        return {"truncated": True, "keys": keys}
    return cleaned
