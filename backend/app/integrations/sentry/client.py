"""Read-only Sentry API client for optional diagnostic enrichment.

Only the configured Sentry origin may be contacted, and only the documented
issue-event endpoint is used. Requests carry a server-side token that is never
returned to the frontend. Responses are bounded and sanitized before they are
treated as evidence.
"""

from __future__ import annotations

import json
import logging
from typing import Any
from urllib.parse import urlparse

import httpx

from backend.app.investigation_tools.sanitization import redact_text

logger = logging.getLogger(__name__)

_DEFAULT_SENTRY_API_BASE = "https://sentry.io/api/0/"
_DEFAULT_TIMEOUT_SECONDS = 10.0
_DEFAULT_MAX_RESPONSE_BYTES = 1_048_576  # 1 MiB

_MAX_EVENT_ID_CHARS = 100
_MAX_MESSAGE_CHARS = 2000
_MAX_VALUE_CHARS = 2000
_MAX_FRAMES = 10
_MAX_VALUES = 5


def _safe(value: Any, limit: int) -> str | None:
    if value is None:
        return None
    text = redact_text(str(value))
    return text[:limit] or None


class SentryApiClient:
    """Minimal read-only client for Sentry's issue-event endpoint.

    Outbound requests are restricted to the configured Sentry origin. URLs are
    built from trusted configuration only; nothing supplied in a webhook
    payload is ever fetched.
    """

    def __init__(
        self,
        *,
        api_token: str,
        organization_slug: str,
        api_base: str = _DEFAULT_SENTRY_API_BASE,
        timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
        max_response_bytes: int = _DEFAULT_MAX_RESPONSE_BYTES,
        http_client: httpx.Client | None = None,
    ) -> None:
        if not api_token or not organization_slug:
            raise ValueError("api_token and organization_slug are required")
        parsed = urlparse(api_base)
        if not parsed.scheme or not parsed.hostname:
            raise ValueError("api_base must include scheme and host")
        self.api_token = api_token
        self.organization_slug = organization_slug
        self.api_base = api_base.rstrip("/")
        self.origin_host = (parsed.hostname or "").lower()
        self.timeout_seconds = float(timeout_seconds)
        self.max_response_bytes = int(max_response_bytes)
        self._http_client = http_client

    def _open_client(self) -> httpx.Client:
        if self._http_client is not None:
            return self._http_client
        return httpx.Client(timeout=self.timeout_seconds)

    def get_event(self, issue_id: str, event_id: str) -> dict[str, Any] | None:
        """Fetch one Sentry event for an issue, or None when unavailable.

        Failures are swallowed so an investigation can continue with the
        evidence that is already present.
        """
        if not issue_id or not event_id:
            return None
        url = (
            f"{self.api_base}/organizations/{self.organization_slug}/"
            f"issues/{issue_id}/events/{event_id}/"
        )
        # Defensive origin restriction: only the configured Sentry origin may
        # ever be contacted.
        if (urlparse(url).hostname or "").lower() != self.origin_host:
            logger.warning("sentry api request blocked: origin mismatch")
            return None

        client = self._open_client()
        owned = self._http_client is None
        try:
            response = client.get(
                url,
                headers={
                    "Authorization": f"Bearer {self.api_token}",
                    "Accept": "application/json",
                },
            )
            if response.status_code >= 400:
                return None
            content = response.content
            if len(content) > self.max_response_bytes:
                return None
            if not content:
                return None
            data = json.loads(content.decode("utf-8"))
        except Exception:
            # Network, timeout, or payload errors: enrichment is optional.
            return None
        finally:
            if owned:
                client.close()
        if not isinstance(data, dict):
            return None
        return _sanitize_sentry_event(data)


def _sanitize_sentry_event(data: dict[str, Any]) -> dict[str, Any]:
    """Reduce a Sentry event to bounded, sanitized evidence fields."""
    safe: dict[str, Any] = {}
    event_id = _safe(data.get("event_id"), _MAX_EVENT_ID_CHARS)
    if event_id:
        safe["event_id"] = event_id
    message = _safe(data.get("message"), _MAX_MESSAGE_CHARS)
    if message:
        safe["message"] = message
    for field in ("level", "environment", "platform", "timestamp"):
        value = _safe(data.get(field), 200)
        if value:
            safe[field] = value

    exception = data.get("exception")
    if isinstance(exception, dict):
        safe_exception: dict[str, Any] = {}
        exc_type = _safe(exception.get("type"), 200)
        if exc_type:
            safe_exception["type"] = exc_type
        values = exception.get("values")
        if isinstance(values, list):
            cleaned_values = []
            for value in values[:_MAX_VALUES]:
                if not isinstance(value, dict):
                    continue
                cleaned_value: dict[str, Any] = {}
                exc_value = _safe(value.get("value"), _MAX_VALUE_CHARS)
                if exc_value:
                    cleaned_value["value"] = exc_value
                vtype = _safe(value.get("type"), 200)
                if vtype:
                    cleaned_value["type"] = vtype
                stacktrace = value.get("stacktrace")
                if isinstance(stacktrace, dict):
                    frames = []
                    for frame in stacktrace.get("frames") or []:
                        if len(frames) >= _MAX_FRAMES:
                            break
                        if not isinstance(frame, dict):
                            continue
                        cleaned_frame: dict[str, Any] = {}
                        function = _safe(frame.get("function"), 200)
                        if function:
                            cleaned_frame["function"] = function
                        filename = _safe(frame.get("filename"), 300)
                        if filename:
                            cleaned_frame["filename"] = filename
                        for lineno_field in ("lineno", "colno"):
                            raw = frame.get(lineno_field)
                            if isinstance(raw, int):
                                cleaned_frame[lineno_field] = raw
                        frames.append(cleaned_frame)
                    if frames:
                        cleaned_value["stacktrace_frames"] = frames
                if cleaned_value:
                    cleaned_values.append(cleaned_value)
            if cleaned_values:
                safe_exception["values"] = cleaned_values
        if safe_exception:
            safe["exception"] = safe_exception

    return safe
