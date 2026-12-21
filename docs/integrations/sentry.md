# OpsPilot Sentry Integration

## Overview

The Sentry integration ingests Sentry webhook deliveries as OpsPilot incidents.
It is a pilot integration: a single, explicitly configured Sentry installation
is mapped to a single OpsPilot tenant, with the tenant mapping resolved
exclusively from trusted server-side configuration.

No LLM, graph, or agent execution happens during webhook delivery. Incident
creation is the only side effect. Optional Sentry API enrichment runs later,
only when an operator starts an investigation, using a server-side read-only
API token.

## Integration modes

Two integration modes are supported:

* **`public`** (default): a publicly installed Sentry app. Requires an
  explicitly configured installation UUID (`OPSPILOT_SENTRY_INSTALLATION_ID`),
  which is validated against `installation.uuid` in every webhook payload.
* **`internal`**: an internal Sentry integration automatically installed on its
  organization. Internal integrations do not receive installation/uninstallation
  lifecycle webhooks and an externally retrievable installation UUID may not
  exist. An installation UUID is optional; when explicitly configured it is
  validated against the payload, otherwise the HMAC-verified payload is
  authenticated purely by the configured webhook secret and the fixed tenant
  mapping.

Set `OPSPILOT_SENTRY_INTEGRATION_MODE` to `"public"` or `"internal"` (default
`"public"`). The Sentry App UUID (`OPSPILOT_SENTRY_APP_UUID`) is distinct from
the installation UUID and is never conflated with it.

## Endpoint

`POST /api/v1/integrations/sentry/webhook`

The route is registered under the `/integrations/sentry` router prefix, mounted
beneath `/api/v1` in `backend/app/api/router.py`.

Sentry cannot present an OpsPilot OIDC bearer token, so the endpoint
authenticates deliveries with Sentry's official webhook signature
(HMAC-SHA256 over the raw request body) instead. No bearer token is required.

## Configuration

All configuration is backend-only, resolved from environment variables. None of
these are `NEXT_PUBLIC_*`, and none are ever printed or echoed in error
messages or object representations.

| Variable | Purpose | Required |
| --- | --- | --- |
| `OPSPILOT_SENTRY_WEBHOOK_SECRET` | HMAC-SHA256 secret for signature verification | yes |
| `OPSPILOT_SENTRY_INSTALLATION_ID` | Trusted Sentry installation UUID | yes in `public` mode; optional in `internal` mode |
| `OPSPILOT_SENTRY_TENANT_ID` | OpsPilot tenant owned by this installation | yes |
| `OPSPILOT_SENTRY_INTEGRATION_MODE` | `public` or `internal` | no (default: `public`) |
| `OPSPILOT_SENTRY_APP_UUID` | Sentry App UUID (identification only) | no |
| `OPSPILOT_SENTRY_API_TOKEN` | Server-side Sentry API token for enrichment | no |
| `OPSPILOT_SENTRY_ORGANIZATION_SLUG` | Sentry organization slug for enrichment | no |
| `OPSPILOT_SENTRY_ALLOWED_RESOURCES` | Comma-separated allowed webhook resources | no (default: `issue,event_alert`) |
| `OPSPILOT_SENTRY_ALLOWED_ACTIONS` | Comma-separated allowed webhook actions | no (default: created, regression, resolved, ignored, unignored, deleted, bookmarked, unbookmarked, merged, unmerged, triggered) |
| `OPSPILOT_SENTRY_API_BASE` | Sentry API base URL | no (default: `https://sentry.io/api/0/`) |
| `OPSPILOT_SENTRY_MAX_REQUEST_BYTES` | Maximum webhook request body size | no (default: 262144 / 256 KiB) |
| `OPSPILOT_SENTRY_TIMESTAMP_TOLERANCE_SECONDS` | Staleness tolerance for `Sentry-Hook-Timestamp` | no (default: 300) |

In `public` mode the integration is enabled only when
`OPSPILOT_SENTRY_WEBHOOK_SECRET`, `OPSPILOT_SENTRY_INSTALLATION_ID`, and
`OPSPILOT_SENTRY_TENANT_ID` are all set. In `internal` mode the installation ID
is optional, so the integration is enabled when the webhook secret and tenant
ID are set. When not configured, the webhook returns `503`.

## Request authentication

The receiver verifies the following before touching the payload:

1. **Body ceiling**: requests larger than `OPSPILOT_SENTRY_MAX_REQUEST_BYTES`
   are rejected with `413` before any signature or parsing work.
2. **HMAC-SHA256 signature**: the `Sentry-Hook-Signature: sha256=<hex>` header
   is verified over the exact raw request body using
   `hmac.compare_digest` (constant-time). Missing or invalid signatures return
   `401`.
3. **Installation**: the `installation.uuid` field in the payload is compared
   against `OPSPILOT_SENTRY_INSTALLATION_ID`. Mismatched or missing
   installations return `403`. In `internal` mode without a configured
   installation ID this check is skipped. `Sentry-Hook-Installation` is not a
   documented webhook header and is not used.
4. **Resource**: the resource is taken from the `Sentry-Hook-Resource` HTTP
   header and must be in `OPSPILOT_SENTRY_ALLOWED_RESOURCES`. The `resource`
   field is optional in the JSON body and, when present, never overrides the
   header. A missing or unsupported resource returns `400`.

An optional `Sentry-Hook-Timestamp` header is checked for staleness against
`OPSPILOT_SENTRY_TIMESTAMP_TOLERANCE_SECONDS`; stale deliveries return `400`.

## Request identification

Sentry officially sends `Request-ID`. The receiver extracts the request ID from
`Request-ID`, with `X-Request-ID` as a backward-compatible fallback. The value
is sanitized before being reflected and is used for durable deduplication.

## Payload validation

The body is parsed as JSON and validated against Pydantic models
(`backend/app/integrations/sentry/schemas.py`). The top-level envelope uses
`extra="forbid"`, so unknown top-level keys are rejected. Nested Sentry event
and data models use `extra="ignore"`, so valid Sentry fields that OpsPilot does
not consume do not cause rejection, while every field OpsPilot consumes stays
typed and validated.

Per the official Sentry Issue Alert contract, `data.triggered_rule` is a string
(the rule name). OpsPilot also accepts the previous object form
(`{id, name}`) for backward compatibility. `data.issue_alert` is an object that
may carry `id`, `name`, `title`, and `settings`.

`resource` is optional in the body because Sentry delivers it authoritatively
through the `Sentry-Hook-Resource` header. `installation` is required.

Malformed or non-object payloads return `422`. Validation failures are logged
by location and error type only; secrets, signatures, and the full payload are
never logged.

## Resource and action gating

The resource from the `Sentry-Hook-Resource` header must be in
`OPSPILOT_SENTRY_ALLOWED_RESOURCES` and `payload.action` must be in
`OPSPILOT_SENTRY_ALLOWED_ACTIONS`. Violations return `400` with reason
`unsupported resource` or `unsupported action`. For `resource=event_alert`,
only `action=triggered` is accepted.

## Tenant resolution

Tenant ownership is resolved from `OPSPILOT_SENTRY_TENANT_ID` only. Nothing in
the request body or headers selects a tenant. The tenant must be provisioned in
the `tenants` table (via the migration framework); an unprovisioned tenant
returns `403` with reason `tenant not provisioned`.

## Durable, idempotent ingestion

Each delivery is deduplicated twice, each persisted in its own SQLite
transaction (single-worker SQLite serializes writers):

1. By `Request-ID` (or `X-Request-ID` fallback, or a sanitized request id
   derived from the header).
2. By the external identity `(installation_id, issue_id, event_id)`.

A repeated delivery returns `202` with `"deduplicated": true` and references
the original incident. A first delivery creates the incident and returns
`202` with `"deduplicated": false`. The receipt status is `incident_created`.

## Incident creation

No LLM or LangGraph call is made during webhook delivery. Investigation starts
only when an operator begins one.

The incident is created tenant-owned with:

| Incident field | Source |
| --- | --- |
| `title` | `data.event.message` \| `data.event.title` \| `issue.title` \| `group.title` \| `event.message` \| safe default |
| `description` | `data.event.message` \| `issue.title` \| `event.message` |
| `severity` | Sentry level → severity map (unknown → `medium`) |
| `source` | `"sentry"` |
| `service_name` | `data.event.culprit` \| `issue.culprit` \| `group.culprit` |
| `environment` | `data.event.environment` \| `issue` has no environment \| `event.environment` |
| `priority` | `"medium"` |
| `status` | `"open"` |

Issue-alert deliveries (`resource=event_alert`, `action=triggered`) read the
event from `data.event` (`issue_id`, `event_id`, `message`, `level`,
`title`, `culprit`, `issue_url`, `web_url`, …). Standard issue deliveries
(`resource=issue`) read from the documented `data.issue` shape (`id`, `title`,
`culprit`, `level`) plus `data.project`, falling back to legacy top-level
`group`/`event`/`project` fields.

Sentry level → OpsPilot severity:

| Sentry level | OpsPilot severity |
| --- | --- |
| `fatal` | `critical` |
| `error` | `high` |
| `warning` | `medium` |
| `info` | `low` |
| `debug` | `info` |
| unknown | `medium` |

## Evidence and sanitization

The full webhook payload is never stored. Sanitized Sentry references are
persisted as incident event metadata under the type `sentry_ingested`, plus a
durable `sentry_webhook_receipts` row (migration v3). Stored metadata keys
include `sentry_issue_id`, `sentry_event_id`, `sentry_action`, `sentry_resource`,
`sentry_project_slug`, `sentry_project_name`, `sentry_environment`,
`sentry_level`, `sentry_culprit`, `sentry_request_id`, and `sentry_issue_url`.
Exception summaries are bounded and sanitized before storage. The Client
Secret, API token, and complete webhook body are never logged.

## Optional Sentry API enrichment

Enrichment is a separate, read-only step that runs only when
`InvestigationOrchestrationService.start_investigation` is invoked for an
incident whose `source == "sentry"`. It is gated on
`self.sentry_enrichment is not None`, which is built from
`OPSPILOT_SENTRY_API_TOKEN` and `OPSPILOT_SENTRY_ORGANIZATION_SLUG` in
`backend/app/main.py`.

`SentryApiClient.get_event(issue_id, event_id)` calls
`https://sentry.io/api/0/organizations/{org}/issues/{issue_id}/events/{event_id}/`
with a server-side Bearer token. Outbound requests are origin-restricted to the
configured Sentry host; nothing from a webhook payload is ever fetched.
Responses are size-bounded and sanitized before being stored as evidence of
type `sentry`.

Enrichment is best-effort: network, parse, or HTTP failures are swallowed and
the investigation continues with the evidence already present. The limitation
is recorded as an incident event.

## Database migration

Migration v3 adds the additive `sentry_webhook_receipts` table
(`MIGRATION_VERSION = 3`). No existing customer record is modified or touched.
See `backend/app/storage/migrations.py` and
`backend/app/storage/migration_constants.py`.

## Security notes

- The webhook secret and API token are never included in error messages or
  object representations (`__repr__` masks them).
- The signature is verified over the exact raw body before parsing.
- Constant-time comparison (`hmac.compare_digest`) is used for signature
  checks.
- The tenant mapping is server-side only; `tenant_id` from a request body is
  never trusted.
- Enrichment contacts only the configured Sentry origin and uses a
  server-side token never returned to the frontend.
- No message broker is introduced; SQLite single-worker/single-writer and
  tenant isolation are preserved.

## Limitations

- One Sentry installation and one tenant are supported in the pilot.
- No auto-investigate or auto-resolve: an operator must start an investigation
  (which still requires human approval before any remediation action).
- No LLM or graph execution during webhook delivery.
- Enrichment is best-effort and may be unavailable if the Sentry API token or
  organization slug is not configured.
- The receiver binds to a single Sentry installation and tenant; multi-org
  Sentry installations require one OpsPilot integration per installation.
