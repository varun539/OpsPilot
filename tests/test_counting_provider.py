"""Regression tests for the shared CountingProvider observability wrapper.

All providers here are deterministic mocks: no network access is performed.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from backend.app.llm.base import LLMResult, LLMUsage
from backend.app.llm.config import LLMConfig
from backend.app.llm.counting_provider import CountingProvider
from backend.app.llm.exceptions import (
    DIAG_HTTP_RESPONSE,
    DIAG_OUTPUT_TRUNCATION,
    DIAG_PYDANTIC_VALIDATION,
    LLMDiagnostic,
    LLMIncompleteOutputError,
    LLMResponseError,
    LLMTimeoutError,
    sanitize_validation_errors,
)
from backend.app.llm.gemini_provider import GeminiProvider
from backend.app.rag.models import InvestigationReport

SECRET = "sk-live-super-secret-value"


class _RecordingProvider:
    """Minimal inner provider double."""

    provider_name = "fake"
    model = "fake-model"

    def __init__(self, *, fail: bool = False, error: Exception | None = None) -> None:
        self.fail = fail
        self.error = error
        self.calls: list[dict[str, Any]] = []

    def generate_structured(self, **kwargs: Any) -> LLMResult:
        self.calls.append(kwargs)
        if self.fail:
            raise self.error or LLMResponseError("boom")
        return LLMResult(
            output={"summary": "ok"},
            model=self.model,
            usage=LLMUsage(prompt_tokens=5, completion_tokens=7, total_tokens=12),
        )


def _fail_provider() -> _RecordingProvider:
    return _RecordingProvider(
        fail=True, error=LLMResponseError("Gemini API request failed (status 503)")
    )


def test_provider_exception_records_safe_error_type_and_code(tmp_path: Path) -> None:
    inner = _fail_provider()
    calls_file = tmp_path / "provider-calls.json"
    provider = CountingProvider(inner, calls_file=calls_file)

    with pytest.raises(LLMResponseError):
        provider.generate_structured(
            system_instructions="s",
            user_input="u",
            output_schema=str,
        )

    assert len(provider.calls) == 1
    record = provider.calls[0]
    assert record["ok"] is False
    assert record["schema"] == "str"
    assert record["error_type"] == "LLMResponseError"
    assert record["error_code"] == "PROVIDER_INVALID_RESPONSE"
    assert isinstance(record["latency_ms"], (int, float))
    assert record["latency_ms"] >= 0
    assert record["model"] == ""
    assert record["usage"] is None

    # No secrets or raw exception text in the persisted record.
    persisted = calls_file.read_text(encoding="utf-8")
    assert "503" not in persisted
    assert "Gemini API request failed" not in persisted
    assert "api_key" not in persisted.lower()


def test_timeout_exception_records_safe_code(tmp_path: Path) -> None:
    inner = _RecordingProvider(fail=True, error=LLMTimeoutError("Gemini timed out"))
    calls_file = tmp_path / "provider-calls.json"
    provider = CountingProvider(inner, calls_file=calls_file)

    with pytest.raises(LLMTimeoutError):
        provider.generate_structured(system_instructions="s", user_input="u", output_schema=str)

    record = provider.calls[0]
    assert record["ok"] is False
    assert record["error_type"] == "LLMTimeoutError"
    assert record["error_code"] == "PROVIDER_UNAVAILABLE"
    assert "timed out" not in calls_file.read_text(encoding="utf-8")


def test_successful_call_records_model_and_usage(tmp_path: Path) -> None:
    inner = _RecordingProvider()
    calls_file = tmp_path / "provider-calls.json"
    provider = CountingProvider(inner, calls_file=calls_file)

    result = provider.generate_structured(
        system_instructions="s", user_input="u", output_schema=str
    )

    assert result.output == {"summary": "ok"}
    assert len(provider.calls) == 1
    record = provider.calls[0]
    assert record["ok"] is True
    assert record["schema"] == "str"
    assert record["model"] == "fake-model"
    assert record["usage"] == {
        "prompt_tokens": 5,
        "completion_tokens": 7,
        "total_tokens": 12,
    }
    assert "error_type" not in record
    assert "error_code" not in record
    assert isinstance(record["latency_ms"], (int, float))
    assert record["latency_ms"] >= 0

    # No error fields leak into the persisted record.
    persisted = calls_file.read_text(encoding="utf-8")
    assert "error_type" not in persisted
    assert "error_code" not in persisted


def test_counting_provider_persists_http_diagnostic(tmp_path: Path) -> None:
    inner = _RecordingProvider()
    inner.fail = True
    exc = LLMResponseError(
        "Gemini API request failed (status 400)",
        diagnostic=LLMDiagnostic(DIAG_HTTP_RESPONSE, http_status=400),
    )
    inner.error = exc
    calls_file = tmp_path / "provider-calls.json"
    provider = CountingProvider(inner, calls_file=calls_file)

    with pytest.raises(LLMResponseError):
        provider.generate_structured(system_instructions="s", user_input="u", output_schema=str)

    record = provider.calls[0]
    assert record["ok"] is False
    assert record["error_type"] == "LLMResponseError"
    assert record["error_code"] == "PROVIDER_INVALID_RESPONSE"
    assert record["diagnostic_category"] == "http_response"
    assert record["http_status"] == 400
    assert "finish_reason" not in record

    # No raw message, body, or credentials persisted. The HTTP status itself is
    # an intended diagnostic field and is asserted above.
    persisted = calls_file.read_text(encoding="utf-8")
    assert "Gemini API request failed" not in persisted


def test_counting_provider_persists_finish_reason_diagnostic(tmp_path: Path) -> None:
    inner = _RecordingProvider()
    inner.fail = True
    exc = LLMIncompleteOutputError(
        "Gemini output was truncated at the token limit",
        diagnostic=LLMDiagnostic(DIAG_OUTPUT_TRUNCATION, finish_reason="MAX_TOKENS"),
    )
    inner.error = exc
    calls_file = tmp_path / "provider-calls.json"
    provider = CountingProvider(inner, calls_file=calls_file)

    with pytest.raises(LLMIncompleteOutputError):
        provider.generate_structured(system_instructions="s", user_input="u", output_schema=str)

    record = provider.calls[0]
    assert record["ok"] is False
    assert record["diagnostic_category"] == "output_truncation"
    assert record["finish_reason"] == "MAX_TOKENS"
    assert "http_status" not in record


def test_validation_error_diagnostic_is_recorded_safely(tmp_path: Path) -> None:
    inner = _RecordingProvider()
    inner.fail = True
    validation_errors = sanitize_validation_errors(
        [
            {
                "loc": ["root_cause_hypotheses", 0, "supporting_chunk_ids"],
                "type": "missing",
                "input": SECRET,
                "ctx": {"secret": SECRET},
            }
        ]
    )
    exc = LLMResponseError(
        "Gemini output failed schema validation",
        diagnostic=LLMDiagnostic(DIAG_PYDANTIC_VALIDATION, validation_errors=validation_errors),
    )
    inner.error = exc
    calls_file = tmp_path / "provider-calls.json"
    provider = CountingProvider(inner, calls_file=calls_file)

    with pytest.raises(LLMResponseError):
        provider.generate_structured(system_instructions="s", user_input="u", output_schema=str)

    record = provider.calls[0]
    assert record["ok"] is False
    assert record["error_type"] == "LLMResponseError"
    assert record["error_code"] == "PROVIDER_INVALID_RESPONSE"
    assert record["diagnostic_category"] == "pydantic_validation_failure"
    assert record["validation_errors"] == [
        {"path": "root_cause_hypotheses.0.supporting_chunk_ids", "type": "missing"}
    ]
    assert record["validation_error_count"] == 1

    # No raw message, secret, or request content persisted.
    persisted = calls_file.read_text(encoding="utf-8")
    assert "Gemini output failed schema validation" not in persisted
    assert SECRET not in persisted


def _gemini_body(text: str) -> dict[str, Any]:
    return {
        "candidates": [
            {
                "content": {"parts": [{"text": text}]},
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 10,
            "candidatesTokenCount": 20,
            "totalTokenCount": 30,
        },
        "modelVersion": "gemini-test-001",
    }


def _missing_citation_payload() -> dict[str, Any]:
    return {
        "summary": "Pool exhaustion likely caused timeouts.",
        "incident_category": "database",
        "affected_components": ["db"],
        "evidence_status": "sufficient",
        "root_cause_hypotheses": [
            {
                "title": "Pool exhaustion",
                "explanation": "Connections were not released.",
                # supporting_chunk_ids is intentionally missing.
                "evidence_strength": "high",
            }
        ],
        "supporting_evidence": [],
        "recommended_actions": [],
        "missing_information": [],
        "limitations": [],
    }


def test_gemini_missing_supporting_chunk_ids_records_full_diagnostic(
    tmp_path: Path,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_gemini_body(json.dumps(_missing_citation_payload())))

    gemini = GeminiProvider(
        config=LLMConfig(
            provider="gemini",
            api_key="gemini-secret-key",
            model="gemini-free-test",
        ),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    calls_file = tmp_path / "provider-calls.json"
    provider = CountingProvider(gemini, calls_file=calls_file)

    try:
        with pytest.raises(LLMResponseError) as excinfo:
            provider.generate_structured(
                system_instructions="Investigate only from evidence.",
                user_input="Synthetic pool exhaustion incident.",
                output_schema=InvestigationReport,
            )
    finally:
        gemini.close()

    record = provider.calls[0]
    assert record["ok"] is False
    assert record["error_code"] == "PROVIDER_INVALID_RESPONSE"
    assert record["diagnostic_category"] == "pydantic_validation_failure"
    assert record["validation_errors"] == [
        {
            "path": "root_cause_hypotheses.0.supporting_chunk_ids",
            "type": "missing",
        }
    ]
    assert record["validation_error_count"] == 1

    # The exception diagnostic and the persisted call record agree, and no
    # raw response content or credentials are persisted.
    assert excinfo.value.diagnostic is not None
    assert excinfo.value.diagnostic.validation_errors == record["validation_errors"]
    persisted = calls_file.read_text(encoding="utf-8")
    assert "root_cause_hypotheses.0.supporting_chunk_ids" in persisted
    assert "Connections were not released" not in persisted
    assert "gemini-secret-key" not in persisted
    assert "api_key" not in persisted.lower()


def test_pydantic_diagnostic_without_entries_still_records_fields(
    tmp_path: Path,
) -> None:
    inner = _RecordingProvider()
    inner.fail = True
    inner.error = LLMResponseError(
        "schema validation failed",
        diagnostic=LLMDiagnostic(DIAG_PYDANTIC_VALIDATION, validation_errors=None),
    )
    calls_file = tmp_path / "provider-calls.json"
    provider = CountingProvider(inner, calls_file=calls_file)

    with pytest.raises(LLMResponseError):
        provider.generate_structured(system_instructions="s", user_input="u", output_schema=str)

    record = provider.calls[0]
    assert record["diagnostic_category"] == "pydantic_validation_failure"
    # The record schema is stable even when a diagnostic omits entries.
    assert record["validation_errors"] == []
    assert record["validation_error_count"] == 0
