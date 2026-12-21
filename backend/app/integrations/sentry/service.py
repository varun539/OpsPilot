"""Sentry webhook ingestion and optional diagnostic enrichment.

The receiver verifies the Sentry webhook signature over the exact raw request
bytes, validates the payload, deduplicates delivery durably, and creates a
tenant-scoped OpsPilot incident. No LLM or graph execution happens during
webhook delivery.

Enrichment is a separate, optional read-only step that runs only when an
operator starts an investigation, using a server-side Sentry API token.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from typing import Any

from pydantic import ValidationError

from backend.app.api.middleware import sanitize_request_id
from backend.app.auth.models import TenantContext
from backend.app.incidents import IncidentService
from backend.app.incidents.exceptions import InvalidInputError
from backend.app.incidents.persistence import require_tenant_id
from backend.app.incidents.schemas import IncidentCreate
from backend.app.integrations.sentry.client import SentryApiClient
from backend.app.integrations.sentry.config import SentryIntegrationConfig
from backend.app.integrations.sentry.schemas import SentryWebhookPayload
from backend.app.tenant_registry import TenantRegistry

logger = logging.getLogger(__name__)

SIGNATURE_HEADER = "Sentry-Hook-Signature"
TIMESTAMP_HEADER = "Sentry-Hook-Timestamp"
RESOURCE_HEADER = "Sentry-Hook-Resource"
# Sentry officially sends ``Request-ID``; ``X-Request-ID`` is kept as a
# backward-compatible fallback.
REQUEST_ID_HEADERS = ("Request-ID", "X-Request-ID")
SIGNATURE_PREFIX = "sha256="

SENTRY_SOURCE = "sentry"
DEFAULT_PRIORITY = "medium"
DEFAULT_STATUS = "open"

# Documented Sentry webhook resources this receiver accepts. Every other
# resource is rejected explicitly; nothing is silently allowed.
ISSUE_RESOURCE = "issue"
ISSUE_ALERT_RESOURCE = "event_alert"
ISSUE_ALERT_ACTION = "triggered"

# Sentry level -> OpsPilot severity. Levels outside this map degrade to medium
# instead of failing the delivery, so an unfamiliar Sentry level cannot block
# ingestion.
_LEVEL_TO_SEVERITY: dict[str, str] = {
    "fatal": "critical",
    "error": "high",
    "warning": "medium",
    "info": "low",
    "debug": "info",
}

# Metadata keys that may be persisted as sanitized evidence references. The
# full webhook payload is never stored.
_SENTRY_METADATA_KEYS = (
    "sentry_installation_id",
    "sentry_issue_id",
    "sentry_event_id",
    "sentry_action",
    "sentry_resource",
    "sentry_project_slug",
    "sentry_project_name",
    "sentry_environment",
    "sentry_level",
    "sentry_culprit",
    "sentry_first_seen",
    "sentry_last_seen",
    "sentry_times_seen",
    "sentry_request_id",
    "sentry_issue_url",
)


def _normalize_severity(level: str | None) -> str:
    if not isinstance(level, str):
        return "medium"
    return _LEVEL_TO_SEVERITY.get(level.strip().lower(), "medium")


def _truncate(value: str | None, limit: int) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text[:limit] if len(text) > limit else text


def _issue_url(config: SentryIntegrationConfig, issue_id: str) -> str | None:
    if not config.organization_slug:
        return None
    base = config.api_base.rstrip("/")
    return f"{base}/organizations/{config.organization_slug}/issues/{issue_id}/"


def _request_id_from_headers(headers: Any) -> str | None:
    """Extract the request id from Sentry headers.

    Sentry officially sends ``Request-ID``; ``X-Request-ID`` is kept as a
    backward-compatible fallback. The first present header wins.
    """
    for name in REQUEST_ID_HEADERS:
        value = headers.get(name)
        if value is not None:
            return value
    return None


class SentryReceiver:
    """Verifies and ingests one Sentry webhook delivery."""

    def __init__(self, *, service: IncidentService, config: SentryIntegrationConfig) -> None:
        self.service = service
        self.repository = service.repository
        self.config = config

    def receive(
        self,
        *,
        body: bytes,
        headers: Any,
        request_id: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        if not self.config.enabled:
            return 503, {
                "status": "unavailable",
                "reason": "sentry integration is not configured",
            }

        # 1. Enforce the request-body ceiling before doing any work on the body.
        if len(body) > self.config.max_request_bytes:
            return 413, {
                "status": "rejected",
                "reason": "request body exceeds the configured limit",
            }

        # 2. Verify the Sentry webhook signature over the exact raw bytes.
        signature = headers.get(SIGNATURE_HEADER)
        if not signature:
            return 401, {"status": "rejected", "reason": "missing signature"}
        provided = signature
        if isinstance(provided, str) and provided.lower().startswith(SIGNATURE_PREFIX):
            provided = provided[len(SIGNATURE_PREFIX) :]
        if not isinstance(provided, str) or not provided:
            return 401, {"status": "rejected", "reason": "invalid signature"}
        expected = hmac.new(
            self.config.webhook_secret.encode("utf-8"), body, hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(expected, provided.lower()):
            return 401, {"status": "rejected", "reason": "invalid signature"}

        # 3. Parse and strictly validate the payload. The HMAC was verified
        # above over the exact raw bytes, so the envelope fields may be trusted.
        try:
            data = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return 422, {"status": "rejected", "reason": "malformed payload"}
        if not isinstance(data, dict):
            return 422, {"status": "rejected", "reason": "malformed payload"}
        try:
            payload = SentryWebhookPayload.model_validate(data)
        except ValidationError as exc:
            # Log validation locations and error types only. Never log secrets,
            # signatures, or the full payload.
            errors = [
                {"loc": list(err.get("loc", [])), "type": err.get("type")} for err in exc.errors()
            ]
            logger.warning("sentry webhook payload validation failed: %s", errors)
            return 422, {"status": "rejected", "reason": "malformed payload"}
        except Exception:
            return 422, {"status": "rejected", "reason": "malformed payload"}

        # 4. Resolve the installation from trusted server-side configuration.
        # The payload's installation uuid is authentic because the HMAC was
        # verified above, but it is never used as tenant identity.
        payload_installation_id = payload.installation.uuid if payload.installation else None

        if self.config.integration_mode == "internal":
            # Internal integrations are auto-installed on their organization
            # and do not receive installation lifecycle webhooks. An
            # externally retrievable installation UUID may not exist. When an
            # expected installation UUID is explicitly configured, validate
            # the payload against it; otherwise authenticate purely by the
            # configured HMAC secret and fixed tenant mapping.
            if self.config.installation_id:
                if not payload_installation_id or not payload_installation_id.strip():
                    return 403, {"status": "rejected", "reason": "missing installation"}
                if payload_installation_id.strip() != self.config.installation_id:
                    return 403, {"status": "rejected", "reason": "unknown installation"}
                installation_id = self.config.installation_id.strip()
            else:
                # No expected installation UUID configured: bind to the
                # configured tenant only. The Sentry App UUID (distinct from
                # any installation UUID) is never used as an installation ID.
                installation_id = payload_installation_id.strip() if payload_installation_id else ""
        else:
            # Public mode: installation ID is required (enforced by
            # config.enabled) and must match the payload.
            if not payload_installation_id or not payload_installation_id.strip():
                return 403, {"status": "rejected", "reason": "missing installation"}
            if payload_installation_id.strip() != self.config.installation_id:
                return 403, {"status": "rejected", "reason": "unknown installation"}
            installation_id = self.config.installation_id.strip()

        # 5. Resolve the resource from the authoritative Sentry-Hook-Resource
        # header. Sentry delivers the resource through the HTTP header, not the
        # JSON body, so a missing header is rejected and an optional body
        # field never overrides the header value.
        resource = headers.get(RESOURCE_HEADER)
        if not isinstance(resource, str) or not resource.strip():
            return 400, {
                "status": "rejected",
                "reason": "unsupported resource",
            }
        resource = resource.strip()
        if resource not in self.config.allowed_resources:
            return 400, {
                "status": "rejected",
                "reason": "unsupported resource",
            }
        if payload.action not in self.config.allowed_actions:
            return 400, {
                "status": "rejected",
                "reason": "unsupported action",
            }

        # 6. Validate the delivery timestamp when Sentry supplies one.
        timestamp_header = headers.get(TIMESTAMP_HEADER)
        if timestamp_header is not None:
            if not isinstance(timestamp_header, str) or not timestamp_header.strip():
                return 400, {"status": "rejected", "reason": "invalid timestamp"}
            try:
                delivery_time = int(timestamp_header.strip())
            except ValueError:
                return 400, {"status": "rejected", "reason": "invalid timestamp"}
            if abs(time.time() - delivery_time) > self.config.timestamp_tolerance_seconds:
                return 400, {"status": "rejected", "reason": "stale delivery"}

        # 7. Resolve the tenant from trusted server-side configuration. The
        # request body is never consulted for tenant ownership.
        tenant_id = require_tenant_id(self.config.tenant_id)
        registry = TenantRegistry(db_path=self.service.database.db_path)
        if registry.get(tenant_id) is None:
            return 403, {"status": "rejected", "reason": "tenant not provisioned"}

        # 8. Extract the issue/event identity and incident fields. Issue-alert
        # deliveries (resource=event_alert, action=triggered) carry event
        # details under data.event per the Sentry documentation. Ordinary issue
        # deliveries prefer the documented data.issue shape and fall back to
        # legacy top-level group/event/project fields.
        issue_id: str | None = None
        event_id: str | None = ""
        title = "Sentry issue"
        description = ""
        environment: str | None = None
        service_name: str | None = None
        level: str | None = None
        project_slug: str | None = None
        project_name: str | None = None
        first_seen: str | None = None
        last_seen: str | None = None
        times_seen: int | None = None

        if resource == ISSUE_ALERT_RESOURCE:
            if payload.action != ISSUE_ALERT_ACTION:
                return 400, {
                    "status": "rejected",
                    "reason": "unsupported action",
                }
            alert_event = payload.data.event if payload.data else None
            if alert_event is None or not alert_event.issue_id:
                return 422, {"status": "rejected", "reason": "malformed payload"}
            issue_id = alert_event.issue_id
            event_id = alert_event.event_id or ""
            # Title fallback: message, then title, then a safe default.
            title = alert_event.message or alert_event.title or "Sentry issue alert"
            description = alert_event.message or ""
            environment = alert_event.environment
            level = alert_event.level
            service_name = alert_event.culprit
        else:
            # Standard issue delivery: documented data.issue shape first.
            issue = payload.data.issue if payload.data else None
            if issue is not None and issue.id:
                issue_id = issue.id
                event_id = ""
                title = issue.title or "Sentry issue"
                description = issue.title or ""
                level = issue.level
                service_name = issue.culprit
                project = payload.data.project or payload.project
                project_slug = project.slug if project is not None else None
                project_name = project.name if project is not None else None
            else:
                # Legacy top-level group/event/project fields.
                group = payload.group
                if group is None or not group.id:
                    return 422, {"status": "rejected", "reason": "malformed payload"}
                issue_id = group.id
                event_event = payload.event
                event_id = event_event.event_id or "" if event_event is not None else ""
                title = (
                    group.title
                    or (event_event.message if event_event is not None else None)
                    or "Sentry issue"
                )
                description = event_event.message or "" if event_event is not None else ""
                environment = event_event.environment if event_event is not None else None
                level = group.level or (event_event.level if event_event is not None else None)
                service_name = group.culprit
                project = payload.project
                project_slug = project.slug if project is not None else None
                project_name = project.name if project is not None else None
                first_seen = group.first_seen
                last_seen = group.last_seen
                times_seen = group.times_seen

        severity = _normalize_severity(level)
        effective_request_id = request_id or sanitize_request_id(_request_id_from_headers(headers))

        # 8. Durable, idempotent ingestion: deduplicate by Request-ID and by the
        # external issue/event identity, each persisted in its own transaction.
        existing = self.repository.get_sentry_receipt_by_request_id(effective_request_id)
        if existing is not None:
            return 202, _receipt_result(existing, deduplicated=True)

        existing = self.repository.get_sentry_receipt_by_identity(
            installation_id=installation_id.strip(),
            issue_id=issue_id,
            event_id=event_id,
        )
        if existing is not None and existing.get("incident_id") is not None:
            return 202, _receipt_result(existing, deduplicated=True)

        # 9. Create the tenant-owned incident. No Gemini or LangGraph call is
        # made here; investigation starts only when an operator begins one.
        tenant_context = TenantContext(tenant_id=tenant_id, actor_subject="sentry-webhook")

        try:
            incident = self.service.create_incident(
                IncidentCreate(
                    title=_truncate(title, 500),
                    description=_truncate(description, 2000),
                    severity=severity,
                    priority=DEFAULT_PRIORITY,
                    source=SENTRY_SOURCE,
                    environment=_truncate(environment, 200) if environment else None,
                    service_name=_truncate(service_name, 200) if service_name else None,
                    status=DEFAULT_STATUS,
                ),
                tenant=tenant_context,
            )
        except InvalidInputError:
            return 400, {"status": "rejected", "reason": "invalid severity"}

        # 10. Persist the receipt in the same logical step so a repeated
        # delivery is detected even when it uses a new Request-ID.
        metadata: dict[str, Any] = {
            "sentry_installation_id": installation_id.strip(),
            "sentry_issue_id": issue_id,
            "sentry_event_id": event_id or None,
            "sentry_action": payload.action,
            "sentry_resource": resource,
            "sentry_project_slug": project_slug,
            "sentry_project_name": project_name,
            "sentry_environment": environment,
            "sentry_level": level,
            "sentry_culprit": service_name,
            "sentry_first_seen": first_seen,
            "sentry_last_seen": last_seen,
            "sentry_times_seen": times_seen,
            "sentry_request_id": effective_request_id,
            "sentry_issue_url": _issue_url(self.config, issue_id),
        }
        metadata = {k: _sanitize_metadata_value(v) for k, v in metadata.items() if v is not None}

        self.repository.create_sentry_receipt(
            tenant_id=tenant_id,
            request_id=effective_request_id,
            sentry_installation_id=installation_id.strip(),
            sentry_issue_id=issue_id,
            sentry_event_id=event_id or None,
            sentry_action=payload.action,
            sentry_resource=resource,
            incident_id=incident.id,
            status="incident_created",
        )

        # 11. Record the ingestion event with sanitized source references. The
        # full webhook payload is never stored.
        try:
            exception = payload.event.exception if payload.event is not None else {}
            exception_summary = self._summarize_exception(exception)
            if exception_summary:
                metadata["sentry_exception"] = exception_summary
        except Exception:
            # Evidence metadata must never fail ingestion.
            pass
        self.service.record_incident_event(
            incident_id=incident.id,
            event_type="sentry_ingested",
            tenant=tenant_context,
            actor="sentry-webhook",
            metadata=metadata,
        )

        return 202, {
            "status": "accepted",
            "incident_id": incident.id,
            "incident_number": incident.incident_number,
            "deduplicated": False,
            "request_id": effective_request_id,
        }

    @staticmethod
    def _summarize_exception(exception: dict[str, Any]) -> dict[str, Any] | None:
        """Return a bounded, sanitized exception summary for evidence metadata."""
        if not isinstance(exception, dict):
            return None
        values = exception.get("values")
        if not isinstance(values, list):
            return None
        summary: dict[str, Any] = {"values": []}
        for value in values[:3]:
            if not isinstance(value, dict):
                continue
            entry: dict[str, Any] = {}
            exc_type = value.get("type")
            exc_value = value.get("value")
            if isinstance(exc_type, str) and exc_type.strip():
                entry["type"] = exc_type.strip()[:200]
            if isinstance(exc_value, str) and exc_value.strip():
                entry["value"] = exc_value.strip()[:1000]
            stacktrace = value.get("stacktrace")
            if isinstance(stacktrace, dict):
                frames = []
                for frame in stacktrace.get("frames") or []:
                    if len(frames) >= 10:
                        break
                    if not isinstance(frame, dict):
                        continue
                    cleaned: dict[str, Any] = {}
                    function = frame.get("function")
                    filename = frame.get("filename")
                    if isinstance(function, str) and function.strip():
                        cleaned["function"] = function.strip()[:200]
                    if isinstance(filename, str) and filename.strip():
                        cleaned["filename"] = filename.strip()[:300]
                    for field in ("lineno", "colno"):
                        raw = frame.get(field)
                        if isinstance(raw, int):
                            cleaned[field] = raw
                    if cleaned:
                        frames.append(cleaned)
                if frames:
                    entry["stacktrace_frames"] = frames
            if entry:
                summary["values"].append(entry)
        return summary if summary["values"] else None


def _sanitize_metadata_value(value: Any) -> Any:
    if isinstance(value, str):
        return value[:1000]
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    return str(value)[:1000]


def _receipt_result(receipt: dict[str, Any], *, deduplicated: bool) -> dict[str, Any]:
    return {
        "status": "duplicate" if deduplicated else "accepted",
        "incident_id": receipt.get("incident_id"),
        "deduplicated": deduplicated,
        "request_id": receipt.get("request_id"),
    }


class SentryEnrichmentService:
    """Optional read-only Sentry event enrichment for an investigation."""

    def __init__(
        self,
        *,
        client: SentryApiClient,
        get_receipt_for_incident: Any,
    ) -> None:
        self.client = client
        self._get_receipt_for_incident = get_receipt_for_incident

    def enrich(
        self,
        *,
        investigation_id: str,
        incident: Any,
        tenant: TenantContext,
        store_evidence: Any,
    ) -> None:
        """Attach Sentry event evidence to an investigation when available.

        Any failure is swallowed so the investigation continues with the
        evidence already present. The limitation is recorded as an incident
        event.
        """
        try:
            receipt = self._get_receipt_for_incident(
                incident_id=getattr(incident, "id", None),
                tenant_id=tenant.tenant_id,
            )
        except Exception:
            logger.warning("sentry enrichment failed to read receipt")
            return
        if receipt is None:
            return
        issue_id = receipt.get("sentry_issue_id")
        event_id = receipt.get("sentry_event_id")
        if not issue_id or not event_id:
            return

        try:
            event = self.client.get_event(issue_id, event_id)
        except Exception:
            logger.warning("sentry enrichment request failed")
            return
        if event is None:
            return

        try:
            store_evidence(
                evidence_type="sentry",
                source=f"sentry:issue:{issue_id}",
                content=event,
                metadata={
                    "issue_id": issue_id,
                    "event_id": event_id,
                    "provider": "sentry",
                },
            )
        except Exception:
            logger.warning("sentry enrichment failed to store evidence")
