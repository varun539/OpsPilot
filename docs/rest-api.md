# OpsPilot REST API

## Architecture

Phase 10 exposes OpsPilot capabilities through a versioned REST API under
`/api/v1`. Route handlers delegate to the existing `IncidentService`; no
second business-logic layer is introduced. The REST API and the standalone MCP
server remain independent.

Application structure:

- `backend/app/main.py`: `create_app()` factory and application lifespan
- `backend/app/api/router.py`: root and versioned routers
- `backend/app/api/routes/`: health, incidents, tickets, investigations, tenant retrieval settings
- `backend/app/api/dependencies.py`: service and principal dependencies
- `backend/app/api/exceptions.py`: consistent error handling
- `backend/app/auth/`: JWT verification, principal model, RBAC

## Running the API

From the project root:

```bash
.venv/bin/uvicorn backend.app.main:app --host 127.0.0.1 --port 8000
```

Health check:

```bash
curl http://127.0.0.1:8000/health
```

OpenAPI documentation:

- `http://127.0.0.1:8000/docs`
- `http://127.0.0.1:8000/openapi.json`

## Request and response examples

Create an incident:

```bash
curl -X POST http://127.0.0.1:8000/api/v1/incidents \
  -H 'Authorization: Bearer <token>' \
  -H 'Content-Type: application/json' \
  -d '{"title":"Database latency","severity":"high"}'
```

Error response:

```json
{
  "error": {
    "code": "not_found",
    "message": "record not found",
    "request_id": "..."
  }
}
```

## Endpoints

All `/api/v1` endpoints require authentication.

Incidents:

- `POST /api/v1/incidents`
- `GET /api/v1/incidents`
- `GET /api/v1/incidents/{incident_id}`
- `PATCH /api/v1/incidents/{incident_id}`
- `GET /api/v1/incidents/{incident_id}/history`
- `GET /api/v1/incidents/{incident_id}/tickets`
- `POST /api/v1/incidents/{incident_id}/tickets`
- `GET /api/v1/incidents/{incident_id}/investigations`
- `GET /api/v1/incidents/{incident_id}/approvals`
- `GET /api/v1/incidents/{incident_id}/resolutions`

Tickets:

- `GET /api/v1/tickets/{ticket_id}`
- `PATCH /api/v1/tickets/{ticket_id}`
- `POST /api/v1/tickets/{ticket_id}/close`

Investigations:

- `GET /api/v1/investigations/{investigation_id}`
- `GET /api/v1/investigations/{investigation_id}/evidence`

Tenant Retrieval Settings:

- `GET /api/v1/tenant/retrieval-settings`
- `PATCH /api/v1/tenant/retrieval-settings`

## Authentication

Authentication is provider-neutral JWT bearer-token validation using a trusted
JWKS endpoint. No passwords are stored.

Environment variables:

- `OPSPILOT_AUTH_MODE`: `production` (default) or `development`
- `OPSPILOT_AUTH_ISSUER`
- `OPSPILOT_AUTH_AUDIENCE`
- `OPSPILOT_AUTH_JWKS_URL`
- `OPSPILOT_AUTH_ROLES_CLAIM` (default `roles`)
- `OPSPILOT_AUTH_ALGORITHMS` (optional comma-separated allowlist)
- `OPSPILOT_HOST` (default `127.0.0.1`)
- `OPSPILOT_DEV_AUTH_ENABLED` (default `false`)
- `OPSPILOT_CORS_ORIGINS` (comma-separated origins; default none)

Production mode fails closed when issuer, audience, or JWKS URL is missing.

JWT validation checks signature, issuer, audience, expiration, not-before,
subject, algorithm allowlist, and trusted JWKS key ID.

## Generic OIDC provider example

1. Register OpsPilot as an application in your identity provider.
2. Configure a confidential or public client as appropriate for your frontend.
3. Set the issuer URL, audience, and JWKS URL in OpsPilot environment variables.
4. Issue access tokens containing the configured roles claim.
5. Call the API with `Authorization: Bearer <access_token>`.

Example:

```bash
export OPSPILOT_AUTH_MODE=production
export OPSPILOT_AUTH_ISSUER=https://issuer.example/
export OPSPILOT_AUTH_AUDIENCE=opspilot-api
export OPSPILOT_AUTH_JWKS_URL=https://issuer.example/.well-known/jwks.json
export OPSPILOT_AUTH_ROLES_CLAIM=roles
```

## Roles

Roles: `viewer`, `operator`, `admin`. Role checks are hierarchical.

- Viewer: read operations
- Operator: viewer plus create/update/close operations
- Admin: operator plus administrative operations

A valid JWT without a recognized role receives `viewer`. That default is
applied exactly once, during token verification, and is the only place a role
is ever established implicitly. The shared authorization check fails closed: a
principal with no established role, or with only unrecognized roles, satisfies
no requirement. Unrecognized nested role-claim shapes contribute no roles at
all.

## Local development mode

Development bypass is enabled only when all of the following are true:

- `OPSPILOT_AUTH_MODE=development`
- `OPSPILOT_DEV_AUTH_ENABLED=true`
- API binds to a loopback address

Example:

```bash
OPSPILOT_AUTH_MODE=development \
OPSPILOT_DEV_AUTH_ENABLED=true \
OPSPILOT_HOST=127.0.0.1 \
.venv/bin/uvicorn backend.app.main:app --host 127.0.0.1 --port 8000
```

Development mode cannot be enabled on a public bind address.

## CORS

`OPSPILOT_CORS_ORIGINS` defaults to no cross-origin access. Wildcard origins
are not used with credentialed requests.

## Tenant Retrieval Settings

### GET /api/v1/tenant/retrieval-settings

Returns the authenticated tenant's retrieval configuration and effective
readiness status.

**Authentication:** Required (Bearer token)

**Authorization:** `viewer` role or higher

**Tenant Scope:** Returns only the authenticated tenant's settings. The tenant
ID is derived exclusively from the verified JWT claims; it cannot be supplied
via URL, query string, or request body.

**Response:**

```json
{
  "tenant_id": "tenant-a-01",
  "retrieval_enabled": false,
  "updated_at": "2026-01-15T10:30:00+00:00",
  "updated_by": "system-default",
  "tenant_status": "active",
  "tenant_active": true,
  "has_indexed_knowledge": false,
  "retrieval_ready": false,
  "retrieval_reason": "tenant_retrieval_not_ready",
  "global_kill_switch_open": false
}
```

**Fields:**

- `tenant_id`: The authenticated tenant's identifier
- `retrieval_enabled`: Configured preference (persisted setting). Defaults to `false` if no setting exists.
- `updated_at`: ISO timestamp of last setting change
- `updated_by`: Actor who last changed the setting (`system-default` if never set)
- `tenant_status`: Current lifecycle status from tenant registry (`active`, `suspended`, etc.)
- `tenant_active`: Boolean, true only when status is `active`
- `has_indexed_knowledge`: True if tenant owns at least one indexed record
- `retrieval_ready`: Effective readiness (all conditions met)
- `retrieval_reason`: Reason code if not ready (see below)
- `global_kill_switch_open`: Platform-wide production retrieval gate status

**Readiness Reason Codes:**

- `tenant_retrieval_not_ready` — Global production kill switch is closed
- `tenant_not_provisioned` — Tenant not in registry
- `tenant_inactive` — Tenant status is not `active`
- `tenant_retrieval_disabled` — Tenant's `retrieval_enabled` is `false`
- `tenant_knowledge_empty` — Tenant has no indexed records
- `tenant_registry_unavailable` — Registry database inaccessible

**Key Distinction:** `retrieval_enabled` reflects the *configured preference*.
`retrieval_ready` reflects *effective availability* — it is `true` only when:
1. Global kill switch is open (`global_kill_switch_open: true`)
2. Tenant is provisioned and `active`
3. Tenant has `retrieval_enabled: true`
4. Tenant has at least one indexed record

A tenant may have `retrieval_enabled: true` while `retrieval_ready: false`
because the global kill switch is closed.

### PATCH /api/v1/tenant/retrieval-settings

Updates the authenticated tenant's retrieval enabled setting.

**Authentication:** Required (Bearer token)

**Authorization:** `admin` role required

**Tenant Scope:** Updates only the authenticated tenant's settings. The tenant
ID is derived exclusively from the verified JWT claims; any `tenant_id` in the
request body is rejected (schema forbids extra fields).

**Request Body:**

```json
{
  "retrieval_enabled": true
}
```

**Constraints:**

- Only `retrieval_enabled` (boolean) is accepted
- Unknown fields are rejected (422 validation error)
- Non-boolean values are rejected (422 validation error)
- Missing `retrieval_enabled` is rejected (422 validation error)
- Cannot modify the global production kill switch
- Requires tenant to be provisioned and active

**Response:** Same structure as GET, reflecting the updated setting.

**Example:**

```bash
curl -X PATCH http://127.0.0.1:8000/api/v1/tenant/retrieval-settings \
  -H 'Authorization: Bearer <admin-token>' \
  -H 'Content-Type: application/json' \
  -d '{"retrieval_enabled": true}'
```

## Testing

```bash
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest -q
```

MCP server remains independently runnable:

```bash
python -m backend.app.mcp_server
```

## Security boundaries

- No delete endpoints.
- No arbitrary SQL or filesystem access.
- No approval decision or LangGraph resume endpoints in this phase.
- No stack traces, SQL, or credentials in error responses.
- Application and checkpoint databases remain separate.
- Tenant retrieval settings are scoped to the authenticated tenant; no cross-tenant access.
- Global production retrieval kill switch remains closed by default and cannot be modified by tenant settings.
