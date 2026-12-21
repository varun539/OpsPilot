"""Backend-only configuration for the Sentry integration pilot.

All values are resolved from environment variables. Secret values are never
included in error messages or in the object representation.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Final, FrozenSet

_DEFAULT_SENTRY_API_BASE: Final = "https://sentry.io/api/0/"
_DEFAULT_MAX_REQUEST_BYTES: Final = 262_144  # 256 KiB
_DEFAULT_TIMESTAMP_TOLERANCE_SECONDS: Final = 300

_DEFAULT_ALLOWED_RESOURCES: Final = frozenset({"issue", "event_alert"})
_DEFAULT_ALLOWED_ACTIONS: Final = frozenset(
    {
        "created",
        "regression",
        "resolved",
        "ignored",
        "unignored",
        "deleted",
        "bookmarked",
        "unbookmarked",
        "merged",
        "unmerged",
        "triggered",
    }
)


def _env(name: str) -> str:
    return os.getenv(name, "").strip()


def _bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _csv(value: str | None, default: FrozenSet[str]) -> FrozenSet[str]:
    if not value:
        return default
    return frozenset(item.strip() for item in value.split(",") if item.strip())


@dataclass(frozen=True)
class SentryIntegrationConfig:
    """Server-side configuration for the pilot Sentry integration.

    Two integration modes are supported:

    * ``public`` (default): a publicly installed Sentry app. Requires an
      explicitly configured installation UUID, which is validated against
      ``installation.uuid`` in every webhook payload.
    * ``internal``: an internal Sentry integration automatically installed on
      its organization. Internal integrations do not receive
      installation/uninstallation lifecycle webhooks and an externally
      retrievable installation UUID may not exist. An installation UUID is
      optional; when explicitly configured it is validated against the
      payload, otherwise the HMAC-verified payload is authenticated purely by
      the configured webhook secret and the fixed tenant mapping.

    The tenant mapping is always server-side (``OPSPILOT_SENTRY_TENANT_ID``)
    and is never accepted from the request payload. The Sentry App UUID
    (``OPSPILOT_SENTRY_APP_UUID``) and the installation UUID are distinct
    identities and are never conflated.
    """

    webhook_secret: str | None = None
    """Sentry integration Client Secret used to verify webhook signatures.

    Sentry signs each webhook delivery with HMAC-SHA256 over the raw request
    body using the integration's Client Secret. This value is compared against
    the ``Sentry-Hook-Signature`` header before any payload field is trusted.
    """
    installation_id: str | None = None
    """Trusted Sentry installation UUID.

    Required in ``public`` mode. Optional in ``internal`` mode: when set, the
    payload's ``installation.uuid`` is compared against it; when unset, no
    installation validation is performed beyond HMAC authentication.
    """
    tenant_id: str | None = None
    """OpsPilot tenant owned by this Sentry integration.

    Bound to every incident and receipt created from a verified webhook.
    Never accepted from the request payload.
    """
    integration_mode: str = "public"
    """Integration mode: ``"public"`` or ``"internal"``.

    ``public`` requires a configured installation UUID. ``internal`` does
    not, because internal integrations are auto-installed on their
    organization.
    """
    app_uuid: str | None = None
    """Sentry App UUID.

    Distinct from the installation UUID. Recorded for identification only;
    never used as an installation UUID and never trusted from the payload.
    """
    api_token: str | None = None
    organization_slug: str | None = None
    allowed_resources: FrozenSet[str] = field(default_factory=lambda: _DEFAULT_ALLOWED_RESOURCES)
    allowed_actions: FrozenSet[str] = field(default_factory=lambda: _DEFAULT_ALLOWED_ACTIONS)
    api_base: str = field(default_factory=lambda: _DEFAULT_SENTRY_API_BASE)
    max_request_bytes: int = field(default_factory=lambda: _DEFAULT_MAX_REQUEST_BYTES)
    timestamp_tolerance_seconds: int = field(
        default_factory=lambda: _DEFAULT_TIMESTAMP_TOLERANCE_SECONDS
    )

    @classmethod
    def from_env(cls) -> "SentryIntegrationConfig":
        max_request_bytes = _DEFAULT_MAX_REQUEST_BYTES
        raw = _env("OPSPILOT_SENTRY_MAX_REQUEST_BYTES")
        if raw:
            try:
                parsed = int(raw)
                if parsed >= 0:
                    max_request_bytes = parsed
            except ValueError:
                pass

        tolerance = _DEFAULT_TIMESTAMP_TOLERANCE_SECONDS
        raw = _env("OPSPILOT_SENTRY_TIMESTAMP_TOLERANCE_SECONDS")
        if raw:
            try:
                parsed = int(raw)
                if parsed >= 0:
                    tolerance = parsed
            except ValueError:
                pass

        return cls(
            webhook_secret=_env("OPSPILOT_SENTRY_WEBHOOK_SECRET") or None,
            installation_id=_env("OPSPILOT_SENTRY_INSTALLATION_ID") or None,
            tenant_id=_env("OPSPILOT_SENTRY_TENANT_ID") or None,
            integration_mode=_env("OPSPILOT_SENTRY_INTEGRATION_MODE") or "public",
            app_uuid=_env("OPSPILOT_SENTRY_APP_UUID") or None,
            api_token=_env("OPSPILOT_SENTRY_API_TOKEN") or None,
            organization_slug=_env("OPSPILOT_SENTRY_ORGANIZATION_SLUG") or None,
            allowed_resources=_csv(
                _env("OPSPILOT_SENTRY_ALLOWED_RESOURCES"), _DEFAULT_ALLOWED_RESOURCES
            ),
            allowed_actions=_csv(_env("OPSPILOT_SENTRY_ALLOWED_ACTIONS"), _DEFAULT_ALLOWED_ACTIONS),
            api_base=_env("OPSPILOT_SENTRY_API_BASE") or _DEFAULT_SENTRY_API_BASE,
            max_request_bytes=max_request_bytes,
            timestamp_tolerance_seconds=tolerance,
        )

    @property
    def enabled(self) -> bool:
        """True when the integration is configured for webhook ingestion.

        ``public`` mode requires webhook secret, installation ID, and tenant ID.
        ``internal`` mode requires webhook secret and tenant ID only; the
        installation ID is optional because internal integrations are
        auto-installed on their organization.
        """
        if not self.webhook_secret or not self.tenant_id:
            return False
        if self.integration_mode == "internal":
            return True
        return bool(self.installation_id)

    def __repr__(self) -> str:
        # Secret and token values are never echoed.
        return (
            "SentryIntegrationConfig("
            f"enabled={self.enabled}, "
            f"installation_id=***, tenant_id=***, "
            f"api_token_set={bool(self.api_token)}, "
            f"organization_slug=***, "
            f"allowed_resources={sorted(self.allowed_resources)}, "
            f"allowed_actions={sorted(self.allowed_actions)}, "
            f"max_request_bytes={self.max_request_bytes}, "
            f"timestamp_tolerance_seconds={self.timestamp_tolerance_seconds})"
        )
