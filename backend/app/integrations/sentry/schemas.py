"""Strict Pydantic models for Sentry webhook payloads.

Only the fields OpsPilot consumes are typed. The top-level envelope forbids
unknown keys so a malformed or adversarial payload is rejected before it is
interpreted. Nested models keep the fields we read and ignore the rest, which
keeps the model compatible with real Sentry deliveries while still validating
the shape of every consumed field.

The documented Sentry webhook envelope carries ``action``, ``actor``, ``data``
and ``installation.uuid``. ``Sentry-Hook-Installation`` is not a documented
webhook header, so installation identity is resolved from the payload and
compared against trusted server-side configuration.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class SentryInstallation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    uuid: str = Field(min_length=1)


class SentryProject(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str | None = None
    slug: str | None = Field(default=None, max_length=200)
    name: str | None = Field(default=None, max_length=200)
    platform: str | None = Field(default=None, max_length=100)


class SentryGroup(BaseModel):
    """One Sentry issue (group). Present on ordinary issue deliveries."""

    model_config = ConfigDict(extra="forbid")

    id: str | None = Field(default=None, min_length=1)
    title: str | None = Field(default=None, max_length=1000)
    culprit: str | None = Field(default=None, max_length=500)
    level: str | None = Field(default=None, max_length=50)
    type: str | None = Field(default=None, max_length=50)
    status: str | None = Field(default=None, max_length=50)
    metadata: dict[str, Any] | None = None
    first_seen: str | None = Field(default=None, max_length=100)
    last_seen: str | None = Field(default=None, max_length=100)
    times_seen: int | None = Field(default=None, ge=0)


class SentryEvent(BaseModel):
    """One Sentry event."""

    model_config = ConfigDict(extra="forbid")

    event_id: str | None = Field(default=None, max_length=100)
    message: str | None = Field(default=None, max_length=5000)
    level: str | None = Field(default=None, max_length=50)
    environment: str | None = Field(default=None, max_length=200)
    timestamp: str | None = Field(default=None, max_length=100)
    exception: dict[str, Any] | None = None
    stacktrace: dict[str, Any] | None = None


class SentryDataEvent(BaseModel):
    """The event embedded in ``data.event`` on issue-alert deliveries."""

    model_config = ConfigDict(extra="forbid")

    event_id: str | None = Field(default=None, max_length=100)
    issue_id: str | None = Field(default=None, max_length=100)
    message: str | None = Field(default=None, max_length=5000)
    level: str | None = Field(default=None, max_length=50)
    environment: str | None = Field(default=None, max_length=200)
    web_url: str | None = Field(default=None, max_length=1000)
    issue_url: str | None = Field(default=None, max_length=1000)


class SentryData(BaseModel):
    """The ``data`` envelope of a Sentry webhook delivery."""

    model_config = ConfigDict(extra="forbid")

    event: SentryDataEvent | None = None


class SentryActor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str | None = Field(default=None, max_length=100)
    name: str | None = Field(default=None, max_length=200)
    identifier: str | None = Field(default=None, max_length=200)
    type: str | None = Field(default=None, max_length=100)
    ip_address: str | None = Field(default=None, max_length=100)


class SentryWebhookPayload(BaseModel):
    """The validated envelope of a Sentry webhook delivery."""

    model_config = ConfigDict(extra="forbid")

    installation: SentryInstallation
    project: SentryProject | None = None
    group: SentryGroup | None = None
    event: SentryEvent | None = None
    action: str = Field(min_length=1, max_length=100)
    resource: str = Field(min_length=1, max_length=100)
    actor: SentryActor | None = None
    context: dict[str, Any] | None = None
    data: SentryData | None = None
