"""Safe validation diagnostics for structured-output parsing.

All providers here are deterministic doubles: no network access is performed.
"""

from __future__ import annotations

import json

import pytest

from backend.app.llm.exceptions import (
    DIAG_PYDANTIC_VALIDATION,
    LLMResponseError,
    sanitize_validation_errors,
)
from backend.app.llm.parsing import parse_structured_output
from backend.app.rag.models import InvestigationReport

SECRET = "sk-live-super-secret-value"


def _parse(text: str):
    return parse_structured_output(text, InvestigationReport, provider_label="gemini")


def _error(text: str) -> LLMResponseError:
    with pytest.raises(LLMResponseError) as exc:
        _parse(text)
    return exc.value


def _base_payload(**overrides) -> dict:
    payload = {
        "summary": "Connection pool exhaustion likely caused timeouts.",
        "incident_category": "database",
        "affected_components": ["api", "database"],
        "evidence_status": "sufficient",
        "root_cause_hypotheses": [
            {
                "title": "Pool exhaustion",
                "explanation": "Connections were not released.",
                "supporting_chunk_ids": ["KB-008::chunk::0001"],
                "evidence_strength": "high",
            }
        ],
        "recommended_actions": [
            {
                "description": "Increase pool size",
                "rationale": "Matches retrieved guidance.",
                "supporting_chunk_ids": ["KB-008::chunk::0001"],
                "risk_level": "medium",
                "requires_human_review": True,
            }
        ],
        "missing_information": [],
        "limitations": [],
    }
    payload.update(overrides)
    return payload


# --- Task 4: missing required fields -------------------------------------


def test_missing_required_fields_records_safe_paths():
    payload = _base_payload()
    del payload["incident_category"]
    exc = _error(json.dumps(payload))
    errors = exc.diagnostic.validation_errors
    assert errors is not None
    assert {"path": "incident_category", "type": "missing"} in errors
    for entry in errors:
        assert set(entry) == {"path", "type"}


def test_missing_supporting_chunk_ids_is_identified():
    payload = _base_payload()
    del payload["root_cause_hypotheses"][0]["supporting_chunk_ids"]
    exc = _error(json.dumps(payload))
    errors = exc.diagnostic.validation_errors
    assert errors is not None
    assert {
        "path": "root_cause_hypotheses.0.supporting_chunk_ids",
        "type": "missing",
    } in errors
    # Client-facing sanitized error code is preserved.
    from backend.app.error_safety import safe_error_code

    assert safe_error_code(exc, stage="llm_call") == "PROVIDER_INVALID_RESPONSE"


# --- Task 4: invalid enum values -----------------------------------------


def test_invalid_enum_records_type_code():
    payload = _base_payload(evidence_status="maybe")
    exc = _error(json.dumps(payload))
    errors = exc.diagnostic.validation_errors
    assert errors is not None
    assert {"path": "evidence_status", "type": "enum"} in errors


# --- Task 4: invalid nested hypothesis objects ---------------------------


def test_extra_field_in_hypothesis_is_rejected():
    payload = _base_payload()
    payload["root_cause_hypotheses"][0]["unsupported_field"] = "leaked"
    exc = _error(json.dumps(payload))
    errors = exc.diagnostic.validation_errors
    assert errors is not None
    assert {
        "path": "root_cause_hypotheses.0.unsupported_field",
        "type": "extra_forbidden",
    } in errors


def test_nested_hypothesis_missing_required_field():
    payload = _base_payload()
    del payload["root_cause_hypotheses"][0]["explanation"]
    exc = _error(json.dumps(payload))
    errors = exc.diagnostic.validation_errors
    assert errors is not None
    assert {"path": "root_cause_hypotheses.0.explanation", "type": "missing"} in errors


# --- Task 4: custom evidence validation failures (model validator) -------


def test_insufficient_evidence_with_hypotheses_is_rejected():
    payload = _base_payload(evidence_status="insufficient")
    exc = _error(json.dumps(payload))
    assert exc.diagnostic.category == DIAG_PYDANTIC_VALIDATION
    errors = exc.diagnostic.validation_errors or []
    for entry in errors:
        assert set(entry) == {"path", "type"}
    # No exception text or request content survives in the diagnostic.
    assert "insufficient evidence cannot include" not in json.dumps(errors)


# --- Task 4: diagnostic sanitization and secret-leak prevention ----------


def test_diagnostic_excludes_input_ctx_and_secret_values():
    payload = _base_payload(evidence_status=SECRET)
    exc = _error(json.dumps(payload))
    recorded = json.dumps(exc.diagnostic.validation_errors)
    assert SECRET not in recorded
    assert "input" not in recorded
    assert "ctx" not in recorded
    for entry in exc.diagnostic.validation_errors or []:
        assert set(entry) == {"path", "type"}


def test_path_segments_are_sanitized():
    # A field name with unsafe characters is collapsed to identifier-safe text.
    payload = _base_payload()
    payload["root_cause_hypotheses"][0]["weird field!"] = "x"
    exc = _error(json.dumps(payload))
    errors = exc.diagnostic.validation_errors or []
    assert any(
        entry["type"] == "extra_forbidden" and "weird_field_" in entry["path"] for entry in errors
    )
    assert SECRET not in json.dumps(errors)


def test_validation_error_count_is_limited():
    errors = [
        {"loc": [f"field_{i}"], "type": "missing", "input": SECRET, "ctx": {"k": SECRET}}
        for i in range(25)
    ]
    recorded = sanitize_validation_errors(errors)
    assert len(recorded) == 10
    assert all(set(entry) == {"path", "type"} for entry in recorded)
    assert SECRET not in json.dumps(recorded)
    assert all(entry["path"] == f"field_{i}" for i, entry in enumerate(recorded[:10]))
