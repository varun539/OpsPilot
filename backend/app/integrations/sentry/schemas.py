"""Compatibility-friendly Pydantic models for Sentry webhook payloads.

The top-level envelope stays strict (`extra="forbid"`) so a malformed or
adversarial payload is rejected before it is interpreted. Nested Sentry event
and data models use `extra="ignore"` so valid Sentry fields that OpsPilot does
not consume (for example `data.triggered_rule` and `data.issue_alert`) do not
cause rejection, while every field OpsPilot consumes stays typed and validated.

The documented Sentry webhook envelope carries ``action``, ``actor``, ``data``
and ``installation.uuid``. ``resource`` is delivered through the
``Sentry-Hook-Resource`` HTTP header, not the JSON body, so the body field is
optional and never authoritative. ``Sentry-Hook-Installation`` is not a
documented webhook header, so installation identity is resolved from the
payload and compared against trusted server-side configuration.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class SentryInstallation(BaseModel):
    model_config = ConfigDict(extra="ignore")

    uuid: str = Field(min_length=1)


class SentryProject(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str | None = None
    slug: str | None = Field(default=None, max_length=200)
    name: str | None = Field(default=None, max_length=200)
    platform: str | None = Field(default=None, max_length=100)


class SentryGroup(BaseModel):
    """One Sentry issue (group). Present on ordinary issue deliveries."""

    model_config = ConfigDict(extra="ignore")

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

    model_config = ConfigDict(extra="ignore")

    event_id: str | None = Field(default=None, max_length=100)
    message: str | None = Field(default=None, max_length=5000)
    level: str | None = Field(default=None, max_length=50)
    environment: str | None = Field(default=None, max_length=200)
    timestamp: str | None = Field(default=None, max_length=100)
    exception: dict[str, Any] | None = None
    stacktrace: dict[str, Any] | None = None


class SentryDataEvent(BaseModel):
    """The event embedded in ``data.event`` on issue-alert deliveries."""

    model_config = ConfigDict(extra="ignore")

    event_id: str | None = Field(default=None, max_length=100)
    issue_id: str | None = Field(default=None, max_length=100)
    message: str | None = Field(default=None, max_length=5000)
    level: str | None = Field(default=None, max_length=50)
    environment: str | None = Field(default=None, max_length=200)
    title: str | None = Field(default=None, max_length=1000)
    culprit: str | None = Field(default=None, max_length=500)
    web_url: str | None = Field(default=None, max_length=1000)
    issue_url: str | None = Field(default=None, max_length=1000)


class SentryTriggeredRule(BaseModel):
    """The rule that fired an issue alert (carried under ``data``)."""

    model_config = ConfigDict(extra="ignore")

    id: str | None = Field(default=None, max_length=100)
    name: str | None = Field(default=None, max_length=200)


class SentryIssueAlert(BaseModel):
    """The issue alert that fired (carried under ``data``)."""

    model_config = ConfigDict(extra="ignore")

    id: str | None = Field(default=None, max_length=100)
    name: str | None = Field(default=None, max_length=200)
    title: str | None = Field(default=None, max_length=1000)
    settings: dict[str, Any] | None = None


class SentryIssue(BaseModel):
    """The issue embedded in ``data.issue`` on standard issue deliveries."""

    model_config = ConfigDict(extra="ignore")

    id: str | None = Field(default=None, min_length=1)
    title: str | None = Field(default=None, max_length=1000)
    culprit: str | None = Field(default=None, max_length=500)
    level: str | None = Field(default=None, max_length=50)


class SentryData(BaseModel):
    """The ``data`` envelope of a Sentry webhook delivery.

    ``triggered_rule`` follows the official Sentry contract: it is a string
    (the rule name). The previous object form is still accepted for
    backward compatibility with payloads that sent ``{id, name}``.
    """

    model_config = ConfigDict(extra="ignore")

    event: SentryDataEvent | None = None
    triggered_rule: str | SentryTriggeredRule | None = None
    issue_alert: SentryIssueAlert | None = None
    issue: SentryIssue | None = None
    project: SentryProject | None = None


class SentryActor(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str | None = Field(default=None, max_length=100)
    name: str | None = Field(default=None, max_length=200)
    identifier: str | None = Field(default=None, max_length=200)
    type: str | None = Field(default=None, max_length=100)
    ip_address: str | None = Field(default=None, max_length=100)


class SentryWebhookPayload(BaseModel):
    """The validated envelope of a Sentry webhook delivery.

    The top-level envelope forbids unknown keys. ``resource`` is optional in
    the body because Sentry delivers it authoritatively through the
    ``Sentry-Hook-Resource`` HTTP header; a body-supplied resource never
    overrides the header.
    """

    model_config = ConfigDict(extra="forbid")

    installation: SentryInstallation
    project: SentryProject | None = None
    group: SentryGroup | None = None
    event: SentryEvent | None = None
    action: str = Field(min_length=1, max_length=100)
    resource: str | None = Field(default=None, max_length=100)
    actor: SentryActor | None = None
    context: dict[str, Any] | None = None
    data: SentryData | None = None
