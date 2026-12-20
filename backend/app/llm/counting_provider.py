"""Transparent LLM provider wrapper that records real call metrics.

Used by live-demo and live-verification scripts so provider calls are
observable without altering the wrapped provider's behaviour. The wrapper
never retries and never fabricates output.

On a successful call the record carries ``model`` and ``usage``. On a failing
call the record carries ``error_type`` (the exception class name only) and
``error_code`` (the safe, classified error code). Raw exception messages,
request payloads, response bodies, headers and credentials are never recorded.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

from backend.app.error_safety import safe_error_code

from .exceptions import (
    _MAX_DIAGNOSTIC_ERRORS,
    DIAG_PYDANTIC_VALIDATION,
)

logger = logging.getLogger(__name__)


def _safe_validation_entries(entries: Any) -> list[dict[str, str]]:
    """Keep only bounded ``{"path", "type"}`` pairs from a sanitized diagnostic.

    The parser already strips ``input``/``ctx``/``msg``; this filter is a
    persistence-boundary guard so a malformed diagnostic cannot add extra keys
    or unbounded entries to the recorded call.
    """
    safe: list[dict[str, str]] = []
    for entry in entries or []:
        if len(safe) >= _MAX_DIAGNOSTIC_ERRORS:
            break
        if not isinstance(entry, dict):
            continue
        path = entry.get("path")
        error_type = entry.get("type")
        if isinstance(path, str) and isinstance(error_type, str):
            safe.append({"path": path, "type": error_type})
    return safe


class CountingProvider:
    """Transparent wrapper recording real call metrics; never retries."""

    def __init__(self, inner: Any, *, calls_file: Path | None = None) -> None:
        self._inner = inner
        self.calls: list[dict[str, Any]] = []
        self.calls_file = calls_file

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    @property
    def provider_name(self) -> str:
        return str(getattr(self._inner, "provider_name", type(self._inner).__name__))

    @property
    def model(self) -> str:
        return str(getattr(self._inner, "model", ""))

    @property
    def config(self) -> Any:
        return getattr(self._inner, "config", None)

    def close(self) -> None:
        close = getattr(self._inner, "close", None)
        if callable(close):
            close()

    def generate_structured(self, **kwargs: Any) -> Any:
        started = time.perf_counter()
        record: dict[str, Any] = {"ok": False, "schema": ""}
        result = None
        exc: BaseException | None = None
        try:
            result = self._inner.generate_structured(**kwargs)
            record["ok"] = True
            return result
        except Exception as exc_inner:
            exc = exc_inner
            raise
        finally:
            record["latency_ms"] = round((time.perf_counter() - started) * 1000, 1)
            record["schema"] = getattr(kwargs.get("output_schema"), "__name__", "")
            if record["ok"] and result is not None:
                record["model"] = getattr(result, "model", "")
                usage = getattr(result, "usage", None)
                if usage is not None:
                    record["usage"] = {
                        "prompt_tokens": getattr(usage, "prompt_tokens", None),
                        "completion_tokens": getattr(usage, "completion_tokens", None),
                        "total_tokens": getattr(usage, "total_tokens", None),
                    }
                else:
                    record["usage"] = None
            else:
                record["model"] = ""
                record["usage"] = None
                if exc is not None:
                    # Record only the exception type and its safe, classified
                    # error code plus structured diagnostic metadata: never the
                    # message, headers, response body, or credentials.
                    diagnostic = getattr(exc, "diagnostic", None)
                    record["error_type"] = type(exc).__name__
                    record["error_code"] = safe_error_code(exc, stage="llm_call")
                    if diagnostic is not None:
                        record["diagnostic_category"] = diagnostic.category
                        if diagnostic.category == DIAG_PYDANTIC_VALIDATION:
                            if diagnostic.validation_errors is None:
                                logger.warning("pydantic diagnostic has no bounded error entries")
                        if (
                            diagnostic.validation_errors is not None
                            or diagnostic.category == DIAG_PYDANTIC_VALIDATION
                        ):
                            # Pydantic-category records always carry both keys,
                            # even when the diagnostic has no bounded entries, so
                            # consumers never see a category without its detail.
                            validation_errors = _safe_validation_entries(
                                diagnostic.validation_errors or []
                            )
                            record["validation_errors"] = validation_errors
                            record["validation_error_count"] = len(validation_errors)
                        if diagnostic.http_status is not None:
                            record["http_status"] = diagnostic.http_status
                        if diagnostic.finish_reason is not None:
                            record["finish_reason"] = diagnostic.finish_reason
            self.calls.append(record)
            if self.calls_file is not None:
                try:
                    self.calls_file.write_text(json.dumps(self.calls, indent=2), encoding="utf-8")
                except OSError:
                    pass
