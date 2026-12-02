# OpsPilot MCP Integration

## What MCP is and how OpsPilot uses it

The Model Context Protocol (MCP) lets an external AI client discover and invoke
OpsPilot tools over a standard protocol. OpsPilot exposes a controlled subset of
its capabilities through a standalone MCP server.

The MCP layer is an adapter only. It delegates to the existing diagnostic tools
and Phase 8 incident-management service. It does not duplicate their logic.

## MCP server architecture

Package: `backend/app/mcp_server/`

- `server.py`: builds the `MCPServer`, selects the transport, wires SDK auth,
  and runs the server.
- `tools.py`: registers MCP tools, validates inputs, and enforces per-tool
  authorization.
- `dependencies.py`: constructs application dependencies without import-time
  side effects.
- `auth.py`: adapts the canonical OpsPilot `JWTVerifier` to the MCP SDK
  `TokenVerifier` interface and resolves request-local identity from the SDK
  auth context.
- `config.py`: transport and bind configuration with fail-closed validation.
- `exceptions.py`: client-safe MCP error types.

The MCP server is separate from the FastAPI application. It is not started by
FastAPI.

## Python SDK dependency and transport

- Package: `mcp`
- Version pinned in `requirements.txt`: `mcp==2.3.0`
- Transports supported: `stdio` (default) and `streamable-http`
- StreamableHTTP is stateful only (`stateless_http=False`). Stateless HTTP is
  not used for tenant-owned operations because tenant identity is bound to the
  authenticated session.

## Transport selection and configuration

Transport is selected by `OPSPILOT_MCP_TRANSPORT`:

- `stdio` (default): local subprocess transport. No HTTP endpoint is exposed.
- `streamable-http`: authenticated StreamableHTTP endpoint served by uvicorn.

StreamableHTTP configuration:

| Variable | Purpose | Default |
| --- | --- | --- |
| `OPSPILOT_MCP_TRANSPORT` | `stdio` or `streamable-http` | `stdio` |
| `OPSPILOT_MCP_HOST` | Bind host | `127.0.0.1` |
| `OPSPILOT_MCP_PORT` | Bind port | `8000` |
| `OPSPILOT_MCP_PATH` | MCP endpoint path | `/mcp` |
| `OPSPILOT_MCP_RESOURCE_SERVER_URL` | Canonical MCP resource server URL used for auth metadata | required for StreamableHTTP |
| `OPSPILOT_MCP_ALLOWED_HOSTS` | Comma-separated allowed Host values for DNS rebinding protection | derived from host/port |
| `OPSPILOT_MCP_ALLOWED_ORIGINS` | Comma-separated allowed Origin values | derived from host/port |
| `OPSPILOT_MCP_JSON_RESPONSE` | `true` for JSON responses instead of SSE streams | `false` |

The server fails closed before binding when StreamableHTTP configuration is
invalid or incomplete. In particular:

- Production auth settings must be present (`OPSPILOT_AUTH_ISSUER`,
  `OPSPILOT_AUTH_AUDIENCE`, `OPSPILOT_AUTH_JWKS_URL`, etc., as required by the
  existing auth configuration).
- `OPSPILOT_MCP_RESOURCE_SERVER_URL` is required.
- A non-loopback public URL must use `https`.
- Wildcard binds are rejected.
- Non-loopback binds are restricted to private interfaces; they are not a
  complete production deployment boundary.

`OPSPILOT_MCP_TENANT_ID` is not supported. Tenant identity is never taken from
environment variables or tool arguments.

## Authentication and tenant identity

StreamableHTTP uses the MCP SDK authentication middleware with OpsPilot's
`JWTTokenVerifierAdapter`. The adapter delegates JWT verification to the
existing canonical `JWTVerifier`; it does not implement a second JWT validation
path.

For authenticated requests:

- The bearer token is verified by the existing `JWTVerifier`.
- The validated principal is carried in SDK auth context for the current
  request/invocation.
- Tenant identity is derived from the validated principal through the canonical
  tenant-context logic.
- No tenant identity is stored on `MCPDependencies`, `IncidentService`, or in a
  process-global variable.
- Tool handlers read identity from SDK-supported request context on every
  invocation.

The SDK session principal includes tenant identity, so sessions owned by one
tenant credential cannot be reused by another tenant credential. A mismatched
credential reusing another session receives an HTTP 404 "Session not found"
response.

## Tool authorization matrix

| Tool | Transport/auth | Required role | Tenant scope | Notes |
| --- | --- | --- | --- | --- |
| `analyze_logs` | StreamableHTTP: authenticated; STDIO: local | viewer on StreamableHTTP | No tenant-owned data | Operates only on supplied input |
| `analyze_stack_trace` | StreamableHTTP: authenticated; STDIO: local | viewer on StreamableHTTP | No tenant-owned data | Operates only on supplied input |
| `classify_http_error` | StreamableHTTP: authenticated; STDIO: local | viewer on StreamableHTTP | No tenant-owned data | Operates only on supplied input |
| `validate_configuration` | StreamableHTTP: authenticated; STDIO: local | viewer on StreamableHTTP | No tenant-owned data | Operates only on supplied input |
| `diagnose_database_error` | StreamableHTTP: authenticated; STDIO: local | viewer on StreamableHTTP | No tenant-owned data | Operates only on supplied input |
| `correlate_incidents` | StreamableHTTP: authenticated; STDIO: local | viewer on StreamableHTTP | No tenant-owned data | Operates only on supplied input |
| `search_knowledge_base` | Authenticated only | viewer | Requires tenant context; retrieval unavailable | Fail-closed until Phase 26.4 tenant-scoped retrieval is implemented |
| `get_incident` | Authenticated tenant context required | viewer | Tenant-scoped | Missing/cross-tenant records are indistinguishable |
| `list_incidents` | Authenticated tenant context required | viewer | Tenant-scoped | Only same-tenant records returned |
| `get_incident_history` | Authenticated tenant context required | viewer | Tenant-scoped | Missing/cross-tenant records are indistinguishable |
| `get_ticket` | Authenticated tenant context required | viewer | Tenant-scoped | Missing/cross-tenant records are indistinguishable |
| `list_incident_tickets` | Authenticated tenant context required | viewer | Tenant-scoped | Incident scope is tenant-validated |
| `get_investigation` | Authenticated tenant context required | viewer | Tenant-scoped | Missing/cross-tenant records are indistinguishable |
| `list_incident_investigations` | Authenticated tenant context required | viewer | Tenant-scoped | Incident scope is tenant-validated |
| `list_investigation_evidence` | Authenticated tenant context required | viewer | Tenant-scoped | Investigation scope is tenant-validated |
| `create_incident` | Authenticated tenant context required | operator | Tenant-scoped | Writes only within resolved tenant |
| `create_ticket` | Authenticated tenant context required | operator | Tenant-scoped | Incident must belong to resolved tenant |

## STDIO behavior

STDIO remains available for local development and diagnostics. It keeps startup
compatibility, but tenant-owned tools fail closed because there is no verified
tenant identity. Diagnostics that operate only on caller-supplied data remain
available over STDIO.

## Knowledge base search

`search_knowledge_base` is intentionally fail-closed in Stage 5. It requires an
authenticated viewer with tenant context on remote transport, but it does not
query the shared ChromaDB/BM25 retrieval path until Phase 26.4 provides
tenant-scoped retrieval.

## Error handling and logging

MCP tool failures return fixed, client-safe categories such as authentication
required, insufficient permissions, tenant context required, record not found,
invalid input, knowledge base search unavailable, or request could not be
completed. Tool errors do not include tokens, Authorization headers, raw SQL,
tracebacks, internal paths, or other tenants' record identifiers.

Application logs must not contain bearer tokens or Authorization header values.

## How the server is launched

From the project root, using the project's Python environment:

STDIO:

```bash
python -m backend.app.mcp_server
```

StreamableHTTP (example local configuration):

```bash
OPSPILOT_MCP_TRANSPORT=streamable-http \
OPSPILOT_MCP_HOST=127.0.0.1 \
OPSPILOT_MCP_PORT=8000 \
OPSPILOT_MCP_PATH=/mcp \
OPSPILOT_MCP_RESOURCE_SERVER_URL=http://127.0.0.1:8000/mcp \
OPSPILOT_AUTH_MODE=production \
OPSPILOT_AUTH_ISSUER=https://issuer.example.com/ \
OPSPILOT_AUTH_AUDIENCE=opspilot-api \
OPSPILOT_AUTH_JWKS_URL=https://issuer.example.com/.well-known/jwks.json \
python -m backend.app.mcp_server
```

## Client connection notes

STDIO clients can launch the server as a subprocess:

```json
{
  "mcpServers": {
    "opspilot": {
      "command": "python",
      "args": ["-m", "backend.app.mcp_server"],
      "cwd": "/path/to/OpsPilot"
    }
  }
}
```

StreamableHTTP clients connect to the configured `/mcp` endpoint and must send
a valid bearer token. The token's verified tenant claim determines the tenant
scope; clients cannot select a tenant by passing `tenant_id`.

## Local testing instructions

```bash
python -m pytest tests/test_mcp_server.py tests/test_mcp_tools.py tests/test_mcp_integration.py -q
python -m pytest tests/test_mcp_auth_transport.py -q
```

## Limitations / not full production readiness

Stage 5 adds authenticated StreamableHTTP transport and tenant-scoped MCP tool
enforcement, but it is not full production readiness:

- No tenant-scoped ChromaDB/BM25 retrieval yet; `search_knowledge_base` is
  fail-closed.
- No LangGraph checkpoint partitioning work in this stage.
- No tenant provisioning CLI, frontend, deployment automation, or PostgreSQL.
- SQLite remains the application storage backend.
- Non-loopback binds require careful deployment controls; bind checks are
  safety rails, not a complete network security model.
- TLS termination/proxy configuration is deployment-specific and must preserve
  the configured MCP resource/server URL semantics.
