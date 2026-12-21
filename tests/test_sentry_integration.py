"""Tests for the Sentry-to-OpsPilot incident ingestion integration (Task 8).

Covers the webhook receiver, durable idempotent ingestion, incident creation,
optional Sentry API enrichment, and investigation wiring. Tests exercise the
``SentryReceiver`` and ``SentryEnrichmentService`` directly (deterministic, no
HTTP server) plus one end-to-end route test through ``TestClient``.

The webhook contract follows the official Sentry documentation: installation
identity is resolved from ``installation.uuid`` in the payload and compared
against trusted server-side configuration; ``Sentry-Hook-Installation`` is not
a documented webhook header and is not used.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time

import pytest
from fastapi.testclient import TestClient

from backend.app.auth.models import TenantContext
from backend.app.incidents.database import ApplicationDatabase
from backend.app.incidents.schemas import IncidentCreate
from backend.app.incidents.service import IncidentService
from backend.app.integrations.sentry.client import SentryApiClient
from backend.app.integrations.sentry.config import SentryIntegrationConfig
from backend.app.integrations.sentry.schemas import SentryWebhookPayload
from backend.app.integrations.sentry.service import (
    SentryEnrichmentService,
    SentryReceiver,
    _normalize_severity,
)
from backend.app.storage.migrations import run_migration

TEST_TENANT_ID = "test-tenant-01"
TEST_TENANT_SUBJECT = "test-operator"
INSTALLATION_ID = "sentry-installation-1"
WEBHOOK_SECRET = "test-webhook-secret"
API_TOKEN = "test-api-token"
ORG_SLUG = "test-org"


def _make_body(payload: dict) -> bytes:
    return json.dumps(payload).encode("utf-8")


def _signature(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def _payload(**overrides) -> dict:
    """Ordinary issue event payload (top-level group/event/project)."""
    base = {
        "installation": {"uuid": INSTALLATION_ID},
        "project": {"id": "proj-1", "slug": "my-app", "name": "My App"},
        "group": {
            "id": "issue-42",
            "title": "Database connection timeout",
            "culprit": "app.db.connect",
            "level": "error",
            "type": "error",
            "status": "unresolved",
            "metadata": {},
            "first_seen": "2024-01-01T00:00:00Z",
            "last_seen": "2024-01-02T00:00:00Z",
            "times_seen": 5,
        },
        "event": {
            "event_id": "evt-abc123",
            "message": "Timeout connecting to primary",
            "level": "error",
            "environment": "production",
            "timestamp": "2024-01-02T00:00:00Z",
        },
        "action": "created",
        "resource": "issue",
        "actor": {"id": "actor-1", "name": "Sentry", "identifier": "sentry"},
    }
    base.update(overrides)
    return base


def _alert_payload(**overrides) -> dict:
    """Documented issue-alert payload (resource=event_alert, action=triggered)."""
    base = {
        "installation": {"uuid": INSTALLATION_ID},
        "action": "triggered",
        "resource": "event_alert",
        "actor": {"id": "actor-1", "name": "Sentry", "identifier": "sentry"},
        "data": {
            "event": {
                "event_id": "evt-alert-1",
                "issue_id": "issue-alert-42",
                "message": "Alert: high error rate",
                "level": "error",
                "environment": "production",
                "web_url": "https://sentry.io/organizations/test-org/issues/issue-alert-42/events/evt-alert-1/",
                "issue_url": "https://sentry.io/organizations/test-org/issues/issue-alert-42/",
            }
        },
    }
    base.update(overrides)
    return base


def _provision_db(tmp_path):
    path = tmp_path / "app.sqlite"
    ApplicationDatabase(path).initialize()
    run_migration(str(path))
    import sqlite3
    from datetime import datetime, timezone

    connection = sqlite3.connect(str(path))
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        exists = connection.execute(
            "SELECT 1 FROM tenants WHERE id = ?", (TEST_TENANT_ID,)
        ).fetchone()
        if exists is None:
            connection.execute(
                "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
                (TEST_TENANT_ID, "active", datetime.now(timezone.utc).isoformat()),
            )
        connection.commit()
    finally:
        connection.close()
    return path


def _service(db_path):
    return IncidentService(db_path=str(db_path))


def _config(**overrides) -> SentryIntegrationConfig:
    data = dict(
        webhook_secret=WEBHOOK_SECRET,
        installation_id=INSTALLATION_ID,
        tenant_id=TEST_TENANT_ID,
        api_token=API_TOKEN,
        organization_slug=ORG_SLUG,
    )
    data.update(overrides)
    return SentryIntegrationConfig(**data)


def _tenant_context() -> TenantContext:
    return TenantContext(tenant_id=TEST_TENANT_ID, actor_subject=TEST_TENANT_SUBJECT)


def _receiver(db_path, **config_overrides) -> SentryReceiver:
    return SentryReceiver(service=_service(db_path), config=_config(**config_overrides))


def _headers(*, signature=None, timestamp=None, resource="issue") -> dict:
    h = {}
    if signature is not None:
        h["Sentry-Hook-Signature"] = signature
    if timestamp is not None:
        h["Sentry-Hook-Timestamp"] = str(timestamp)
    if resource is not None:
        h["Sentry-Hook-Resource"] = resource
    return h


class TestConfig:
    def test_enabled_when_fully_configured(self):
        assert _config().enabled is True

    def test_disabled_without_secret(self):
        assert _config(webhook_secret=None).enabled is False

    def test_disabled_without_installation(self):
        assert _config(installation_id=None).enabled is False

    def test_disabled_without_tenant(self):
        assert _config(tenant_id=None).enabled is False

    def test_repr_masks_secrets(self):
        text = repr(_config())
        assert "test-webhook-secret" not in text
        assert "test-api-token" not in text
        assert "test-org" not in text
        assert "enabled=True" in text

    def test_defaults(self):
        cfg = _config()
        assert cfg.allowed_resources == frozenset({"issue", "event_alert"})
        assert "created" in cfg.allowed_actions
        assert "triggered" in cfg.allowed_actions
        assert cfg.api_base == "https://sentry.io/api/0/"
        assert cfg.max_request_bytes == 262_144
        assert cfg.timestamp_tolerance_seconds == 300


class TestSchemas:
    def test_valid_payload(self):
        model = SentryWebhookPayload.model_validate(_payload())
        assert model.installation.uuid == INSTALLATION_ID
        assert model.group.id == "issue-42"
        assert model.event.event_id == "evt-abc123"
        assert model.action == "created"
        assert model.resource == "issue"

    def test_valid_alert_payload(self):
        model = SentryWebhookPayload.model_validate(_alert_payload())
        assert model.installation.uuid == INSTALLATION_ID
        assert model.data is not None
        assert model.data.event is not None
        assert model.data.event.issue_id == "issue-alert-42"
        assert model.data.event.event_id == "evt-alert-1"
        assert model.action == "triggered"
        assert model.resource == "event_alert"

    def test_unknown_top_level_key_rejected(self):
        data = _payload()
        data["rogue"] = "value"
        with pytest.raises(Exception):
            SentryWebhookPayload.model_validate(data)

    def test_missing_installation_rejected(self):
        data = _payload()
        del data["installation"]
        with pytest.raises(Exception):
            SentryWebhookPayload.model_validate(data)

    def test_installation_without_uuid_rejected(self):
        data = _payload()
        data["installation"] = {"id": INSTALLATION_ID}
        with pytest.raises(Exception):
            SentryWebhookPayload.model_validate(data)

    def test_empty_action_rejected(self):
        data = _payload(action="")
        with pytest.raises(Exception):
            SentryWebhookPayload.model_validate(data)


class TestSeverityMapping:
    @pytest.mark.parametrize(
        "level,expected",
        [
            ("fatal", "critical"),
            ("error", "high"),
            ("warning", "medium"),
            ("info", "low"),
            ("debug", "info"),
            ("unknown", "medium"),
            (None, "medium"),
            ("", "medium"),
        ],
    )
    def test_map(self, level, expected):
        assert _normalize_severity(level) == expected


class TestReceiverUnit:
    def test_valid_webhook_creates_incident(self, tmp_path):
        db_path = _provision_db(tmp_path)
        body = _make_body(_payload())
        receiver = _receiver(db_path)
        status, result = receiver.receive(
            body=body,
            headers=_headers(signature=_signature(WEBHOOK_SECRET, body)),
            request_id="req-1",
        )
        assert status == 202
        assert result["status"] == "accepted"
        assert result["deduplicated"] is False
        assert result["request_id"] == "req-1"
        incident_id = result["incident_id"]
        assert incident_id is not None

        incident = _service(db_path).get_incident(incident_id, tenant=_tenant_context())
        assert incident.title == "Database connection timeout"
        assert incident.source == "sentry"
        assert incident.severity == "high"
        assert incident.service_name == "app.db.connect"
        assert incident.environment == "production"

    def test_valid_alert_creates_incident_from_data_event(self, tmp_path):
        db_path = _provision_db(tmp_path)
        body = _make_body(_alert_payload())
        receiver = _receiver(db_path)
        status, result = receiver.receive(
            body=body,
            headers=_headers(
                signature=_signature(WEBHOOK_SECRET, body),
                resource="event_alert",
            ),
            request_id="req-alert-1",
        )
        assert status == 202
        assert result["status"] == "accepted"
        assert result["deduplicated"] is False
        incident_id = result["incident_id"]
        assert incident_id is not None

        incident = _service(db_path).get_incident(incident_id, tenant=_tenant_context())
        assert incident.title == "Alert: high error rate"
        assert incident.source == "sentry"
        assert incident.severity == "high"
        assert incident.environment == "production"

        receipt = _service(db_path).repository.get_sentry_receipt_by_request_id("req-alert-1")
        assert receipt is not None
        assert receipt["sentry_issue_id"] == "issue-alert-42"
        assert receipt["sentry_event_id"] == "evt-alert-1"
        assert receipt["sentry_resource"] == "event_alert"
        assert receipt["sentry_action"] == "triggered"

    def test_missing_signature(self, tmp_path):
        db_path = _provision_db(tmp_path)
        body = _make_body(_payload())
        status, result = _receiver(db_path).receive(body=body, headers=_headers(signature=None))
        assert status == 401
        assert result["reason"] == "missing signature"

    def test_invalid_signature(self, tmp_path):
        db_path = _provision_db(tmp_path)
        body = _make_body(_payload())
        status, result = _receiver(db_path).receive(
            body=body,
            headers=_headers(signature=_signature("wrong-secret", body)),
        )
        assert status == 401
        assert result["reason"] == "invalid signature"

    def test_modified_body_fails_signature(self, tmp_path):
        db_path = _provision_db(tmp_path)
        original = _make_body(_payload())
        tampered = _make_body(_payload(group={"title": "tampered"}))
        status, result = _receiver(db_path).receive(
            body=tampered,
            headers=_headers(signature=_signature(WEBHOOK_SECRET, original)),
        )
        assert status == 401
        assert result["reason"] == "invalid signature"

    def test_not_configured_returns_503(self, tmp_path):
        db_path = _provision_db(tmp_path)
        body = _make_body(_payload())
        status, result = _receiver(db_path, webhook_secret=None).receive(
            body=body, headers=_headers(signature="x")
        )
        assert status == 503
        assert result["status"] == "unavailable"

    def test_malformed_payload(self, tmp_path):
        db_path = _provision_db(tmp_path)
        status, result = _receiver(db_path).receive(
            body=b"{not json",
            headers=_headers(signature=_signature(WEBHOOK_SECRET, b"{not json")),
        )
        assert status == 422
        assert result["reason"] == "malformed payload"

    def test_non_dict_payload(self, tmp_path):
        db_path = _provision_db(tmp_path)
        body = json.dumps([1, 2, 3]).encode("utf-8")
        status, result = _receiver(db_path).receive(
            body=body,
            headers=_headers(signature=_signature(WEBHOOK_SECRET, body)),
        )
        assert status == 422
        assert result["reason"] == "malformed payload"

    def test_missing_installation_object(self, tmp_path):
        db_path = _provision_db(tmp_path)
        body = _make_body(_payload(installation=None))
        status, result = _receiver(db_path).receive(
            body=body,
            headers=_headers(signature=_signature(WEBHOOK_SECRET, body)),
        )
        assert status == 422
        assert result["reason"] == "malformed payload"

    def test_unknown_installation_uuid(self, tmp_path):
        db_path = _provision_db(tmp_path)
        body = _make_body(_payload(installation={"uuid": "bogus-installation"}))
        status, result = _receiver(db_path).receive(
            body=body,
            headers=_headers(signature=_signature(WEBHOOK_SECRET, body)),
        )
        assert status == 403
        assert result["reason"] == "unknown installation"

    def test_installation_spoofing_rejected(self, tmp_path):
        """A valid signature over a payload whose installation uuid does not
        match the configured installation is rejected."""
        db_path = _provision_db(tmp_path)
        body = _make_body(_payload(installation={"uuid": "spoofed-installation"}))
        status, result = _receiver(db_path).receive(
            body=body,
            headers=_headers(signature=_signature(WEBHOOK_SECRET, body)),
        )
        assert status == 403
        assert result["reason"] == "unknown installation"

    def test_tenant_not_provisioned(self, tmp_path):
        db_path = _provision_db(tmp_path)
        body = _make_body(_payload())
        status, result = _receiver(db_path, tenant_id="missing-tenant").receive(
            body=body,
            headers=_headers(signature=_signature(WEBHOOK_SECRET, body)),
        )
        assert status == 403
        assert result["reason"] == "tenant not provisioned"

    def test_body_exceeds_limit(self, tmp_path):
        db_path = _provision_db(tmp_path)
        body = _make_body(_payload())
        status, result = _receiver(db_path, max_request_bytes=1).receive(
            body=body,
            headers=_headers(signature=_signature(WEBHOOK_SECRET, body)),
        )
        assert status == 413
        assert result["reason"] == "request body exceeds the configured limit"

    def test_stale_timestamp(self, tmp_path):
        db_path = _provision_db(tmp_path)
        body = _make_body(_payload())
        status, result = _receiver(db_path).receive(
            body=body,
            headers=_headers(
                signature=_signature(WEBHOOK_SECRET, body),
                timestamp=int(time.time()) - 1000,
            ),
        )
        assert status == 400
        assert result["reason"] == "stale delivery"

    def test_unknown_severity_degrades_to_medium(self, tmp_path):
        db_path = _provision_db(tmp_path)
        body = _make_body(_payload(group={"id": "issue-42", "level": "critical"}))
        status, result = _receiver(db_path).receive(
            body=body,
            headers=_headers(signature=_signature(WEBHOOK_SECRET, body)),
            request_id="req-sev",
        )
        assert status == 202
        incident_id = result["incident_id"]
        incident = _service(db_path).get_incident(incident_id, tenant=_tenant_context())
        assert incident.severity == "medium"

    def test_unsupported_resource(self, tmp_path):
        db_path = _provision_db(tmp_path)
        body = _make_body(_payload(resource="issue"))
        status, result = _receiver(db_path).receive(
            body=body,
            headers=_headers(
                signature=_signature(WEBHOOK_SECRET, body),
                resource="transaction",
            ),
        )
        assert status == 400
        assert result["reason"] == "unsupported resource"

    def test_unsupported_action(self, tmp_path):
        db_path = _provision_db(tmp_path)
        body = _make_body(_payload(action="ping"))
        status, result = _receiver(db_path).receive(
            body=body,
            headers=_headers(signature=_signature(WEBHOOK_SECRET, body)),
        )
        assert status == 400
        assert result["reason"] == "unsupported action"

    def test_unsupported_alert_action(self, tmp_path):
        db_path = _provision_db(tmp_path)
        body = _make_body(_alert_payload(action="resolved"))
        status, result = _receiver(db_path).receive(
            body=body,
            headers=_headers(
                signature=_signature(WEBHOOK_SECRET, body),
                resource="event_alert",
            ),
        )
        assert status == 400
        assert result["reason"] == "unsupported action"

    def test_alert_missing_data_event(self, tmp_path):
        db_path = _provision_db(tmp_path)
        body = _make_body(_alert_payload(data=None))
        status, result = _receiver(db_path).receive(
            body=body,
            headers=_headers(
                signature=_signature(WEBHOOK_SECRET, body),
                resource="event_alert",
            ),
        )
        assert status == 422
        assert result["reason"] == "malformed payload"

    def test_alert_missing_issue_id(self, tmp_path):
        db_path = _provision_db(tmp_path)
        body = _make_body(_alert_payload(data={"event": {"event_id": "evt-x"}}))
        status, result = _receiver(db_path).receive(
            body=body,
            headers=_headers(
                signature=_signature(WEBHOOK_SECRET, body),
                resource="event_alert",
            ),
        )
        assert status == 422
        assert result["reason"] == "malformed payload"

    def test_duplicate_request_id(self, tmp_path):
        db_path = _provision_db(tmp_path)
        body = _make_body(_payload())
        receiver = _receiver(db_path)
        status, result = receiver.receive(
            body=body,
            headers=_headers(signature=_signature(WEBHOOK_SECRET, body)),
            request_id="req-dup",
        )
        assert status == 202
        assert result["deduplicated"] is False

        status, result = receiver.receive(
            body=body,
            headers=_headers(signature=_signature(WEBHOOK_SECRET, body)),
            request_id="req-dup",
        )
        assert status == 202
        assert result["deduplicated"] is True
        assert result["incident_id"] is not None

    def test_repeated_issue_delivery_different_request_id(self, tmp_path):
        db_path = _provision_db(tmp_path)
        body = _make_body(_payload())
        receiver = _receiver(db_path)
        status, result = receiver.receive(
            body=body,
            headers=_headers(signature=_signature(WEBHOOK_SECRET, body)),
            request_id="req-a",
        )
        assert result["deduplicated"] is False
        incident_id = result["incident_id"]

        body_b = _make_body(_payload())
        status, result = receiver.receive(
            body=body_b,
            headers=_headers(signature=_signature(WEBHOOK_SECRET, body_b)),
            request_id="req-b",
        )
        assert status == 202
        assert result["deduplicated"] is True
        assert result["incident_id"] == incident_id

    def test_incident_owned_by_configured_tenant(self, tmp_path):
        db_path = _provision_db(tmp_path)
        body = _make_body(_payload())
        status, result = _receiver(db_path).receive(
            body=body,
            headers=_headers(signature=_signature(WEBHOOK_SECRET, body)),
        )
        assert status == 202
        incident_id = result["incident_id"]
        incident = _service(db_path).get_incident(incident_id, tenant=_tenant_context())
        assert incident.tenant_id == TEST_TENANT_ID

    def test_full_payload_never_stored(self, tmp_path):
        db_path = _provision_db(tmp_path)
        body = _make_body(_payload())
        status, result = _receiver(db_path).receive(
            body=body,
            headers=_headers(signature=_signature(WEBHOOK_SECRET, body)),
            request_id="req-sanitize",
        )
        assert status == 202
        incident_id = result["incident_id"]
        # Receipt holds only sanitized references, not the full payload.
        receipt = _service(db_path).repository.get_sentry_receipt_by_request_id("req-sanitize")
        assert receipt is not None
        assert receipt["sentry_issue_id"] == "issue-42"
        assert receipt["sentry_event_id"] == "evt-abc123"
        assert "sentry_exception" not in receipt
        # The incident event metadata has bounded exception summary, not raw payload.
        events = _service(db_path).repository.list_incident_events(
            incident_id, tenant_id=TEST_TENANT_ID
        )
        sentry_events = [e for e in events if e.event_type == "sentry_ingested"]
        assert len(sentry_events) == 1
        metadata = sentry_events[0].metadata or {}
        assert metadata.get("sentry_issue_id") == "issue-42"
        assert metadata.get("sentry_event_id") == "evt-abc123"
        # No full webhook body anywhere in stored metadata.
        stored = json.dumps(metadata)
        assert "Database connection timeout" not in stored
        assert "Timeout connecting to primary" not in stored

    def test_valid_alert_with_resource_only_in_header(self, tmp_path):
        """Sentry delivers resource via the Sentry-Hook-Resource header, not the body."""
        db_path = _provision_db(tmp_path)
        payload = _alert_payload()
        payload.pop("resource", None)
        body = _make_body(payload)
        receiver = _receiver(db_path)
        status, result = receiver.receive(
            body=body,
            headers=_headers(
                signature=_signature(WEBHOOK_SECRET, body),
                resource="event_alert",
            ),
            request_id="req-alert-header",
        )
        assert status == 202
        assert result["status"] == "accepted"
        assert result["deduplicated"] is False
        incident_id = result["incident_id"]
        assert incident_id is not None
        incident = _service(db_path).get_incident(incident_id, tenant=_tenant_context())
        assert incident.title == "Alert: high error rate"
        assert incident.severity == "high"
        assert incident.environment == "production"
        receipt = _service(db_path).repository.get_sentry_receipt_by_request_id("req-alert-header")
        assert receipt is not None
        assert receipt["sentry_issue_id"] == "issue-alert-42"
        assert receipt["sentry_event_id"] == "evt-alert-1"
        assert receipt["sentry_resource"] == "event_alert"
        assert receipt["sentry_action"] == "triggered"

    def test_body_resource_never_overrides_header(self, tmp_path):
        """An optional body-supplied resource never overrides the authoritative header."""
        db_path = _provision_db(tmp_path)
        payload = _payload(resource="transaction")
        body = _make_body(payload)
        status, result = _receiver(db_path).receive(
            body=body,
            headers=_headers(
                signature=_signature(WEBHOOK_SECRET, body),
                resource="issue",
            ),
            request_id="req-body-override",
        )
        assert status == 202
        assert result["status"] == "accepted"

    def test_valid_event_with_additional_sentry_fields(self, tmp_path):
        """Valid Sentry fields OpsPilot does not consume are ignored, not rejected."""
        db_path = _provision_db(tmp_path)
        payload = _alert_payload()
        payload["data"]["event"]["extra_metric"] = 999
        payload["data"]["event"]["tags"] = {"environment": "production"}
        payload["actor"]["extra_actor_field"] = "ignored"
        body = _make_body(payload)
        status, result = _receiver(db_path).receive(
            body=body,
            headers=_headers(
                signature=_signature(WEBHOOK_SECRET, body),
                resource="event_alert",
            ),
            request_id="req-extra-fields",
        )
        assert status == 202
        assert result["status"] == "accepted"
        incident_id = result["incident_id"]
        assert incident_id is not None

    def test_alert_with_triggered_rule_and_issue_alert_fields(self, tmp_path):
        """The documented data.triggered_rule and data.issue_alert fields are accepted.

        ``data.triggered_rule`` is a string per the official Sentry contract;
        the previous object form remains accepted for backward compatibility.
        """
        db_path = _provision_db(tmp_path)
        payload = _alert_payload()
        payload["data"]["triggered_rule"] = "High error rate"
        payload["data"]["issue_alert"] = {
            "title": "My alert",
            "settings": {"email": True},
        }
        body = _make_body(payload)
        status, result = _receiver(db_path).receive(
            body=body,
            headers=_headers(
                signature=_signature(WEBHOOK_SECRET, body),
                resource="event_alert",
            ),
            request_id="req-rule-alert",
        )
        assert status == 202
        assert result["status"] == "accepted"
        incident_id = result["incident_id"]
        assert incident_id is not None

    def test_alert_with_legacy_triggered_rule_object(self, tmp_path):
        """Backward compatibility: the legacy object form of
        ``data.triggered_rule`` ({id, name}) is still accepted.
        """
        db_path = _provision_db(tmp_path)
        payload = _alert_payload()
        payload["data"]["triggered_rule"] = {"id": "rule-1", "name": "High error rate"}
        body = _make_body(payload)
        status, result = _receiver(db_path).receive(
            body=body,
            headers=_headers(
                signature=_signature(WEBHOOK_SECRET, body),
                resource="event_alert",
            ),
            request_id="req-legacy-rule",
        )
        assert status == 202
        assert result["status"] == "accepted"
        incident_id = result["incident_id"]
        assert incident_id is not None

    def test_realistic_issue_alert_creates_incident_and_receipt(self, tmp_path):
        """A realistic Sentry Issue Alert delivery is accepted and persisted.

        Covers the documented payload shape: ``action: triggered``,
        ``installation.uuid``, ``actor``, ``data.event`` fields, and
        ``data.triggered_rule`` as a string plus ``data.issue_alert.title``
        and ``settings``.
        """
        db_path = _provision_db(tmp_path)
        payload = {
            "installation": {"uuid": INSTALLATION_ID},
            "action": "triggered",
            "actor": {"id": "actor-1", "name": "Sentry", "identifier": "sentry"},
            "data": {
                "event": {
                    "event_id": "evt-alert-1",
                    "issue_id": "issue-alert-42",
                    "message": "Alert: high error rate",
                    "level": "error",
                    "environment": "production",
                    "title": "High error rate",
                    "culprit": "app.db.connect",
                    "issue_url": "https://sentry.io/organizations/test-org/issues/issue-alert-42/",
                    "web_url": "https://sentry.io/organizations/test-org/issues/issue-alert-42/events/evt-alert-1/",
                },
                "triggered_rule": "High error rate",
                "issue_alert": {
                    "title": "My alert",
                    "settings": {"email": True, "threshold": 5},
                },
            },
        }
        body = _make_body(payload)
        status, result = _receiver(db_path).receive(
            body=body,
            headers=_headers(
                signature=_signature(WEBHOOK_SECRET, body),
                resource="event_alert",
            ),
            request_id="req-realistic-alert",
        )
        assert status == 202
        assert result["status"] == "accepted"
        assert result["deduplicated"] is False
        incident_id = result["incident_id"]
        assert incident_id is not None

        incident = _service(db_path).get_incident(incident_id, tenant=_tenant_context())
        assert incident.title == "Alert: high error rate"
        assert incident.source == "sentry"
        assert incident.severity == "high"
        assert incident.environment == "production"
        assert incident.service_name == "app.db.connect"

        receipt = _service(db_path).repository.get_sentry_receipt_by_request_id(
            "req-realistic-alert"
        )
        assert receipt is not None
        assert receipt["sentry_issue_id"] == "issue-alert-42"
        assert receipt["sentry_event_id"] == "evt-alert-1"
        assert receipt["sentry_resource"] == "event_alert"
        assert receipt["sentry_action"] == "triggered"

        # Duplicate delivery with the same request id returns the original incident.
        status, result = _receiver(db_path).receive(
            body=body,
            headers=_headers(
                signature=_signature(WEBHOOK_SECRET, body),
                resource="event_alert",
            ),
            request_id="req-realistic-alert",
        )
        assert status == 202
        assert result["deduplicated"] is True
        assert result["incident_id"] == incident_id

    def test_missing_resource_header(self, tmp_path):
        db_path = _provision_db(tmp_path)
        body = _make_body(_payload())
        status, result = _receiver(db_path).receive(
            body=body,
            headers=_headers(
                signature=_signature(WEBHOOK_SECRET, body),
                resource=None,
            ),
            request_id="req-no-resource",
        )
        assert status == 400
        assert result["reason"] == "unsupported resource"

    def test_request_id_prefers_request_id_over_x_request_id(self, tmp_path):
        """Sentry officially sends Request-ID; X-Request-ID is only a fallback."""
        db_path = _provision_db(tmp_path)
        body = _make_body(_payload())
        receiver = _receiver(db_path)
        headers = _headers(signature=_signature(WEBHOOK_SECRET, body))
        headers["Request-ID"] = "req-primary"
        headers["X-Request-ID"] = "req-fallback"
        status, result = receiver.receive(body=body, headers=headers)
        assert status == 202
        assert result["status"] == "accepted"
        assert result["request_id"] == "req-primary"
        assert result["deduplicated"] is False

    def test_request_id_falls_back_to_x_request_id(self, tmp_path):
        db_path = _provision_db(tmp_path)
        body = _make_body(_payload())
        receiver = _receiver(db_path)
        headers = _headers(signature=_signature(WEBHOOK_SECRET, body))
        headers["X-Request-ID"] = "req-fallback-only"
        status, result = receiver.receive(body=body, headers=headers)
        assert status == 202
        assert result["status"] == "accepted"
        assert result["request_id"] == "req-fallback-only"

    def test_valid_issue_webhook_using_data_issue(self, tmp_path):
        """Standard issue webhook using the documented data.issue shape."""
        db_path = _provision_db(tmp_path)
        payload = {
            "installation": {"uuid": INSTALLATION_ID},
            "action": "created",
            "resource": "issue",
            "actor": {"id": "actor-1", "name": "Sentry", "identifier": "sentry"},
            "data": {
                "issue": {
                    "id": "issue-data-42",
                    "title": "Database connection timeout",
                    "culprit": "app.db.connect",
                    "level": "error",
                },
                "project": {"id": "proj-1", "slug": "my-app", "name": "My App"},
            },
        }
        body = _make_body(payload)
        status, result = _receiver(db_path).receive(
            body=body,
            headers=_headers(
                signature=_signature(WEBHOOK_SECRET, body),
                resource="issue",
            ),
            request_id="req-data-issue",
        )
        assert status == 202
        assert result["status"] == "accepted"
        incident_id = result["incident_id"]
        assert incident_id is not None
        incident = _service(db_path).get_incident(incident_id, tenant=_tenant_context())
        assert incident.title == "Database connection timeout"
        assert incident.source == "sentry"
        assert incident.severity == "high"
        assert incident.service_name == "app.db.connect"
        assert incident.environment is None
        receipt = _service(db_path).repository.get_sentry_receipt_by_request_id("req-data-issue")
        assert receipt is not None
        assert receipt["sentry_issue_id"] == "issue-data-42"
        assert receipt["sentry_event_id"] == ""
        assert receipt["sentry_resource"] == "issue"
        assert receipt["sentry_action"] == "created"
        # Project information is recorded in the sentry_ingested incident event
        # metadata, not on the receipt row.
        events = _service(db_path).repository.list_incident_events(
            incident_id, tenant_id=TEST_TENANT_ID
        )
        sentry_events = [e for e in events if e.event_type == "sentry_ingested"]
        assert len(sentry_events) == 1
        metadata = sentry_events[0].metadata or {}
        assert metadata.get("sentry_project_slug") == "my-app"
        assert metadata.get("sentry_project_name") == "My App"
        assert metadata.get("sentry_issue_id") == "issue-data-42"
        assert metadata.get("sentry_culprit") == "app.db.connect"


class TestInternalIntegrationMode:
    """Internal Sentry integrations are auto-installed on their organization
    and do not receive installation lifecycle webhooks. An externally
    retrievable installation UUID may not exist, so installation validation is
    optional and authentication rests on the configured HMAC secret plus the
    fixed tenant mapping.
    """

    def test_enabled_without_installation_id(self):
        cfg = _config(integration_mode="internal", installation_id=None)
        assert cfg.integration_mode == "internal"
        assert cfg.enabled is True

    def test_disabled_without_secret(self):
        assert _config(integration_mode="internal", webhook_secret=None).enabled is False

    def test_disabled_without_tenant(self):
        assert _config(integration_mode="internal", tenant_id=None).enabled is False

    def test_app_uuid_distinct_from_installation_id(self):
        cfg = _config(
            integration_mode="internal",
            installation_id="sentry-installation-1",
            app_uuid="ed83f388-9308-43b9-b08f-3b189512f058",
        )
        assert cfg.app_uuid != cfg.installation_id
        assert cfg.app_uuid == "ed83f388-9308-43b9-b08f-3b189512f058"

    def test_valid_webhook_creates_incident_without_installation_id(self, tmp_path):
        db_path = _provision_db(tmp_path)
        body = _make_body(_payload())
        receiver = _receiver(
            db_path,
            integration_mode="internal",
            installation_id=None,
        )
        status, result = receiver.receive(
            body=body,
            headers=_headers(signature=_signature(WEBHOOK_SECRET, body)),
            request_id="req-internal-1",
        )
        assert status == 202
        assert result["status"] == "accepted"
        assert result["deduplicated"] is False
        incident_id = result["incident_id"]
        assert incident_id is not None

        incident = _service(db_path).get_incident(incident_id, tenant=_tenant_context())
        assert incident.title == "Database connection timeout"
        assert incident.source == "sentry"
        assert incident.severity == "high"
        assert incident.tenant_id == TEST_TENANT_ID

    def test_valid_webhook_with_payload_installation_id_stored(self, tmp_path):
        db_path = _provision_db(tmp_path)
        body = _make_body(_payload())
        receiver = _receiver(
            db_path,
            integration_mode="internal",
            installation_id=None,
        )
        status, result = receiver.receive(
            body=body,
            headers=_headers(signature=_signature(WEBHOOK_SECRET, body)),
            request_id="req-internal-2",
        )
        assert status == 202
        receipt = _service(db_path).repository.get_sentry_receipt_by_request_id("req-internal-2")
        assert receipt is not None
        # Payload installation uuid is stored when no configured installation ID.
        assert receipt["sentry_installation_id"] == INSTALLATION_ID

    def test_invalid_signature_rejected(self, tmp_path):
        db_path = _provision_db(tmp_path)
        body = _make_body(_payload())
        status, result = _receiver(
            db_path, integration_mode="internal", installation_id=None
        ).receive(
            body=body,
            headers=_headers(signature=_signature("wrong-secret", body)),
        )
        assert status == 401
        assert result["reason"] == "invalid signature"

    def test_missing_signature_rejected(self, tmp_path):
        db_path = _provision_db(tmp_path)
        body = _make_body(_payload())
        status, result = _receiver(
            db_path, integration_mode="internal", installation_id=None
        ).receive(body=body, headers=_headers(signature=None))
        assert status == 401
        assert result["reason"] == "missing signature"

    def test_configured_installation_valid_match(self, tmp_path):
        db_path = _provision_db(tmp_path)
        body = _make_body(_payload())
        receiver = _receiver(
            db_path,
            integration_mode="internal",
            installation_id=INSTALLATION_ID,
        )
        status, result = receiver.receive(
            body=body,
            headers=_headers(signature=_signature(WEBHOOK_SECRET, body)),
            request_id="req-internal-3",
        )
        assert status == 202
        assert result["status"] == "accepted"

    def test_configured_installation_mismatch_rejected(self, tmp_path):
        db_path = _provision_db(tmp_path)
        body = _make_body(_payload(installation={"uuid": "bogus-installation"}))
        status, result = _receiver(
            db_path,
            integration_mode="internal",
            installation_id=INSTALLATION_ID,
        ).receive(
            body=body,
            headers=_headers(signature=_signature(WEBHOOK_SECRET, body)),
        )
        assert status == 403
        assert result["reason"] == "unknown installation"

    def test_configured_installation_missing_in_payload_rejected(self, tmp_path):
        db_path = _provision_db(tmp_path)
        body = _make_body(_payload(installation=None))
        status, result = _receiver(
            db_path,
            integration_mode="internal",
            installation_id=INSTALLATION_ID,
        ).receive(
            body=body,
            headers=_headers(signature=_signature(WEBHOOK_SECRET, body)),
        )
        assert status == 422
        assert result["reason"] == "malformed payload"

    def test_stale_timestamp_rejected(self, tmp_path):
        db_path = _provision_db(tmp_path)
        body = _make_body(_payload())
        status, result = _receiver(
            db_path, integration_mode="internal", installation_id=None
        ).receive(
            body=body,
            headers=_headers(
                signature=_signature(WEBHOOK_SECRET, body),
                timestamp=int(time.time()) - 1000,
            ),
        )
        assert status == 400
        assert result["reason"] == "stale delivery"

    def test_duplicate_request_id_deduplicated(self, tmp_path):
        db_path = _provision_db(tmp_path)
        body = _make_body(_payload())
        receiver = _receiver(db_path, integration_mode="internal", installation_id=None)
        status, result = receiver.receive(
            body=body,
            headers=_headers(signature=_signature(WEBHOOK_SECRET, body)),
            request_id="req-internal-dedup",
        )
        assert status == 202
        assert result["deduplicated"] is False

        status, result = receiver.receive(
            body=body,
            headers=_headers(signature=_signature(WEBHOOK_SECRET, body)),
            request_id="req-internal-dedup",
        )
        assert status == 202
        assert result["deduplicated"] is True
        assert result["incident_id"] is not None

    def test_repeated_issue_different_request_id_deduplicated(self, tmp_path):
        db_path = _provision_db(tmp_path)
        body = _make_body(_payload())
        receiver = _receiver(db_path, integration_mode="internal", installation_id=None)
        status, result = receiver.receive(
            body=body,
            headers=_headers(signature=_signature(WEBHOOK_SECRET, body)),
            request_id="req-internal-a",
        )
        assert result["deduplicated"] is False
        incident_id = result["incident_id"]

        body_b = _make_body(_payload())
        status, result = receiver.receive(
            body=body_b,
            headers=_headers(signature=_signature(WEBHOOK_SECRET, body_b)),
            request_id="req-internal-b",
        )
        assert status == 202
        assert result["deduplicated"] is True
        assert result["incident_id"] == incident_id

    def test_payload_tenant_never_trusted(self, tmp_path):
        """The incident is always owned by the configured tenant, never by any
        tenant-like data supplied in the Sentry payload."""
        db_path = _provision_db(tmp_path)
        body = _make_body(_payload())
        receiver = _receiver(db_path, integration_mode="internal", installation_id=None)
        status, result = receiver.receive(
            body=body,
            headers=_headers(signature=_signature(WEBHOOK_SECRET, body)),
            request_id="req-internal-tenant",
        )
        assert status == 202
        incident_id = result["incident_id"]
        incident = _service(db_path).get_incident(incident_id, tenant=_tenant_context())
        assert incident.tenant_id == TEST_TENANT_ID

    def test_tenant_isolation_cross_tenant_lookup_denied(self, tmp_path):
        """A receipt created for the configured tenant is not visible under a
        different tenant ID."""
        db_path = _provision_db(tmp_path)
        body = _make_body(_payload())
        receiver = _receiver(db_path, integration_mode="internal", installation_id=None)
        status, result = receiver.receive(
            body=body,
            headers=_headers(signature=_signature(WEBHOOK_SECRET, body)),
            request_id="req-internal-iso",
        )
        assert status == 202
        incident_id = result["incident_id"]

        # Lookup under a different tenant must not find the receipt.
        other_tenant = TenantContext(tenant_id="other-tenant", actor_subject="attacker")
        receipt = _service(db_path).repository.get_sentry_receipt_for_incident(
            incident_id=incident_id, tenant_id="other-tenant"
        )
        assert receipt is None
        # Incidents are tenant-scoped; fetching under another tenant fails.
        from backend.app.incidents.exceptions import IncidentNotFoundError

        with pytest.raises(IncidentNotFoundError):
            _service(db_path).get_incident(incident_id, tenant=other_tenant)


class TestReceiverIntegrationViaRoute:
    def _client(self, db_path):
        from backend.app.auth.config import AuthSettings
        from backend.app.main import create_app

        settings = AuthSettings(
            auth_mode="development",
            dev_auth_enabled=True,
            host="127.0.0.1",
            dev_tenant_id=TEST_TENANT_ID,
        )
        app = create_app(
            db_path=str(db_path),
            checkpoint_db_path=str(db_path.parent / "checkpoints.sqlite"),
            auth_settings=settings,
        )
        return TestClient(app)

    def test_end_to_end_webhook(self, tmp_path, monkeypatch):
        db_path = _provision_db(tmp_path)
        monkeypatch.setenv("OPSPILOT_SENTRY_WEBHOOK_SECRET", WEBHOOK_SECRET)
        monkeypatch.setenv("OPSPILOT_SENTRY_INSTALLATION_ID", INSTALLATION_ID)
        monkeypatch.setenv("OPSPILOT_SENTRY_TENANT_ID", TEST_TENANT_ID)
        client = self._client(db_path)
        body = _make_body(_payload())
        response = client.post(
            "/api/v1/integrations/sentry/webhook",
            content=body,
            headers={
                "Sentry-Hook-Signature": _signature(WEBHOOK_SECRET, body),
                "Sentry-Hook-Resource": "issue",
                "X-Request-ID": "req-e2e",
            },
        )
        assert response.status_code == 202
        payload = response.json()
        assert payload["status"] == "accepted"
        assert payload["deduplicated"] is False
        assert payload["incident_id"] is not None
        # Repeat with same request id -> duplicate.
        response = client.post(
            "/api/v1/integrations/sentry/webhook",
            content=body,
            headers={
                "Sentry-Hook-Signature": _signature(WEBHOOK_SECRET, body),
                "Sentry-Hook-Resource": "issue",
                "X-Request-ID": "req-e2e",
            },
        )
        assert response.status_code == 202
        assert response.json()["deduplicated"] is True

    def test_end_to_end_alert_webhook(self, tmp_path, monkeypatch):
        db_path = _provision_db(tmp_path)
        monkeypatch.setenv("OPSPILOT_SENTRY_WEBHOOK_SECRET", WEBHOOK_SECRET)
        monkeypatch.setenv("OPSPILOT_SENTRY_INSTALLATION_ID", INSTALLATION_ID)
        monkeypatch.setenv("OPSPILOT_SENTRY_TENANT_ID", TEST_TENANT_ID)
        client = self._client(db_path)
        body = _make_body(_alert_payload())
        response = client.post(
            "/api/v1/integrations/sentry/webhook",
            content=body,
            headers={
                "Sentry-Hook-Signature": _signature(WEBHOOK_SECRET, body),
                "Sentry-Hook-Resource": "event_alert",
                "X-Request-ID": "req-e2e-alert",
            },
        )
        assert response.status_code == 202
        payload = response.json()
        assert payload["status"] == "accepted"
        assert payload["deduplicated"] is False
        assert payload["incident_id"] is not None

    def test_missing_secret_returns_503(self, tmp_path, monkeypatch):
        db_path = _provision_db(tmp_path)
        monkeypatch.delenv("OPSPILOT_SENTRY_WEBHOOK_SECRET", raising=False)
        client = self._client(db_path)
        body = _make_body(_payload())
        response = client.post(
            "/api/v1/integrations/sentry/webhook",
            content=body,
            headers={"Sentry-Hook-Signature": "x"},
        )
        assert response.status_code == 503

    def test_end_to_end_internal_mode_without_installation_id(self, tmp_path, monkeypatch):
        db_path = _provision_db(tmp_path)
        monkeypatch.setenv("OPSPILOT_SENTRY_WEBHOOK_SECRET", WEBHOOK_SECRET)
        monkeypatch.setenv("OPSPILOT_SENTRY_TENANT_ID", TEST_TENANT_ID)
        monkeypatch.setenv("OPSPILOT_SENTRY_INTEGRATION_MODE", "internal")
        monkeypatch.delenv("OPSPILOT_SENTRY_INSTALLATION_ID", raising=False)
        client = self._client(db_path)
        body = _make_body(_payload())
        response = client.post(
            "/api/v1/integrations/sentry/webhook",
            content=body,
            headers={
                "Sentry-Hook-Signature": _signature(WEBHOOK_SECRET, body),
                "Sentry-Hook-Resource": "issue",
                "X-Request-ID": "req-e2e-internal",
            },
        )
        assert response.status_code == 202
        payload = response.json()
        assert payload["status"] == "accepted"
        assert payload["deduplicated"] is False
        assert payload["incident_id"] is not None


class TestApiClient:
    def test_builds_event_url(self):
        captured = {}

        class FakeResponse:
            status_code = 200
            content = b'{"event_id":"evt-1"}'

        class FakeClient:
            def get(self, url, *, headers):
                captured["url"] = url
                captured["headers"] = headers
                return FakeResponse()

        client = SentryApiClient(
            api_token=API_TOKEN,
            organization_slug=ORG_SLUG,
            http_client=FakeClient(),
        )
        event = client.get_event("issue-42", "evt-abc123")
        assert event == {"event_id": "evt-1"}
        assert "organizations/test-org/issues/issue-42/events/evt-abc123/" in captured["url"]
        assert captured["headers"]["Authorization"] == f"Bearer {API_TOKEN}"

    def test_swallows_network_failure(self):
        class FakeClient:
            def get(self, *args, **kwargs):
                raise OSError("down")

        client = SentryApiClient(
            api_token=API_TOKEN, organization_slug=ORG_SLUG, http_client=FakeClient()
        )
        assert client.get_event("issue-42", "evt-x") is None

    def test_sanitization_bounds_values(self):
        payload_bytes = json.dumps(
            {
                "event_id": "evt-1",
                "message": "x" * 5000,
                "level": "error",
                "exception": {
                    "values": [
                        {
                            "type": "ValueError",
                            "value": "y" * 5000,
                            "stacktrace": {
                                "frames": [
                                    {"function": "f" * 500, "filename": "g" * 500, "lineno": 1}
                                ]
                                * 100
                            },
                        }
                    ]
                },
            }
        ).encode("utf-8")

        class FakeResponse:
            status_code = 200
            content = payload_bytes

        class FakeClient:
            def get(self, *args, **kwargs):
                return FakeResponse()

        client = SentryApiClient(
            api_token=API_TOKEN, organization_slug=ORG_SLUG, http_client=FakeClient()
        )
        event = client.get_event("issue-42", "evt-abc123")
        assert event["event_id"] == "evt-1"
        assert len(event["message"]) <= 2000
        exc = event["exception"]
        assert len(exc["values"][0]["value"]) <= 2000
        assert len(exc["values"][0]["stacktrace_frames"]) <= 10
        assert len(exc["values"][0]["stacktrace_frames"][0]["function"]) <= 200


class TestEnrichmentService:
    def test_enrich_success_stores_evidence(self, tmp_path):
        db_path = _provision_db(tmp_path)
        service = _service(db_path)
        incident = service.create_incident(
            IncidentCreate(title="t", severity="medium", source="sentry"),
            tenant=_tenant_context(),
        )
        receipt_repo = service.repository
        receipt_repo.create_sentry_receipt(
            tenant_id=TEST_TENANT_ID,
            request_id="req-enrich",
            sentry_installation_id=INSTALLATION_ID,
            sentry_issue_id="issue-42",
            sentry_event_id="evt-abc123",
            sentry_action="created",
            sentry_resource="issue",
            incident_id=incident.id,
            status="incident_created",
        )

        calls = []

        def store_evidence(evidence_type, source, content, metadata):
            calls.append((evidence_type, source, content, metadata))

        class FakeResponse:
            status_code = 200
            content = b'{"event_id":"evt-abc123","message":"hi"}'

        class FakeClient:
            def get(self, *args, **kwargs):
                return FakeResponse()

        enrichment = SentryEnrichmentService(
            client=SentryApiClient(
                api_token=API_TOKEN,
                organization_slug=ORG_SLUG,
                http_client=FakeClient(),
            ),
            get_receipt_for_incident=receipt_repo.get_sentry_receipt_for_incident,
        )
        enrichment.enrich(
            investigation_id="inv-1",
            incident=incident,
            tenant=_tenant_context(),
            store_evidence=store_evidence,
        )
        assert len(calls) == 1
        assert calls[0][0] == "sentry"
        assert calls[0][1] == "sentry:issue:issue-42"

    def test_enrich_swallows_client_failure(self, tmp_path):
        db_path = _provision_db(tmp_path)
        service = _service(db_path)
        incident = service.create_incident(
            IncidentCreate(title="t", severity="medium", source="sentry"),
            tenant=_tenant_context(),
        )
        service.repository.create_sentry_receipt(
            tenant_id=TEST_TENANT_ID,
            request_id="req-enrich-2",
            sentry_installation_id=INSTALLATION_ID,
            sentry_issue_id="issue-42",
            sentry_event_id="evt-abc123",
            sentry_action="created",
            sentry_resource="issue",
            incident_id=incident.id,
            status="incident_created",
        )

        calls = []

        def store_evidence(evidence_type, source, content, metadata):
            calls.append((evidence_type, source, content, metadata))

        enrichment = SentryEnrichmentService(
            client=SentryApiClient(api_token=API_TOKEN, organization_slug=ORG_SLUG),
            get_receipt_for_incident=service.repository.get_sentry_receipt_for_incident,
        )
        # No HTTP client configured -> network error swallowed.
        enrichment.enrich(
            investigation_id="inv-2",
            incident=incident,
            tenant=_tenant_context(),
            store_evidence=store_evidence,
        )
        assert calls == []

    def test_enrich_no_receipt_is_noop(self, tmp_path):
        db_path = _provision_db(tmp_path)
        service = _service(db_path)
        incident = service.create_incident(
            IncidentCreate(title="t", severity="medium", source="sentry"),
            tenant=_tenant_context(),
        )
        calls = []

        def store_evidence(evidence_type, source, content, metadata):
            calls.append((evidence_type, source, content, metadata))

        enrichment = SentryEnrichmentService(
            client=SentryApiClient(api_token=API_TOKEN, organization_slug=ORG_SLUG),
            get_receipt_for_incident=service.repository.get_sentry_receipt_for_incident,
        )
        enrichment.enrich(
            investigation_id="inv-3",
            incident=incident,
            tenant=_tenant_context(),
            store_evidence=store_evidence,
        )
        assert calls == []
