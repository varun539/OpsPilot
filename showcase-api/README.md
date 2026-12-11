# OpsPilot Showcase API

A lightweight, standalone, **read-only** FastAPI service that serves the
fictional demonstration data used by the OpsPilot public showcase
(Phase 1: `frontend/src/app/showcase/page.tsx`).

Every record returned by this API is **synthetic**. Incidents
(`INC-DEMO-1042`–`INC-DEMO-1049`), investigations (`INV-DEMO-2101`–`2104`),
approvals and support tickets (`SUP-DEMO-501`–`505`) are invented examples
mirroring the Phase 1 frontend fixtures — no real customer data, production
records, secrets or credentials are involved, and nothing here touches the
real OpsPilot backend, its databases, authentication system, AI runtime or
ChromaDB.

## Relationship to the Phase 1 frontend

Phase 1 renders these fixtures statically in the browser. This Phase 2 API
exposes the _same_ records (see `fixtures/showcase.json`, which mirrors
`frontend/src/lib/showcase/data.ts`) over HTTP so a future phase can wire the
showcase page to a live backend. The frontend is **not** connected to this
API yet, and this service is not deployed by this change.

## Endpoints

All endpoints are `GET`-only. Unsupported methods (POST/PUT/PATCH/DELETE)
receive HTTP 405. Unknown record IDs receive HTTP 404.

| Method | Endpoint | Purpose |
|---|---|---|
| GET | `/health` | Health check (`status`, `environment`, `synthetic`, `warning`) |
| GET | `/api/showcase/dashboard` | KPI statistics and breakdowns derived from the fixtures |
| GET | `/api/showcase/incidents` | Incident list (8 fictional incidents) |
| GET | `/api/showcase/incidents/{incident_id}` | Incident detail by internal ID (`showcase-inc-001`) or number (`INC-DEMO-1042`) |
| GET | `/api/showcase/investigations` | Investigation list with findings, evidence and recommendations (4) |
| GET | `/api/showcase/investigations/{investigation_id}` | Investigation detail by internal ID or number (`INV-DEMO-2101`) |
| GET | `/api/showcase/approvals` | Example approvals with rationale (3) |
| GET | `/api/showcase/tickets` | Example support tickets (5) |
| GET | `/api/showcase/architecture` | Static description of the real OpsPilot architecture |

### Sample dashboard response

```json
{
  "total_incidents": 8,
  "open_incidents": 2,
  "investigating_incidents": 2,
  "awaiting_approval_incidents": 1,
  "resolved_incidents": 2,
  "total_tickets": 5,
  "open_tickets": 3,
  "total_investigations": 4,
  "pending_approvals": 2,
  "completed_investigations": 1,
  "failed_investigations": 0,
  "incidents_by_severity": [
    { "name": "medium", "count": 3 },
    { "name": "high", "count": 2 },
    { "name": "low", "count": 2 },
    { "name": "critical", "count": 1 }
  ],
  "incidents_by_status": [
    { "name": "investigating", "count": 2 },
    { "name": "open", "count": 2 },
    { "name": "resolved", "count": 2 },
    { "name": "awaiting_approval", "count": 1 },
    { "name": "closed", "count": 1 }
  ],
  "investigations_by_workflow_status": [
    { "name": "running", "count": 2 },
    { "name": "awaiting_approval", "count": 1 },
    { "name": "completed", "count": 1 }
  ]
}
```

KPI rules match the existing product: open tickets count `open`,
`in_progress` and `blocked` tickets; completed/failed investigations count
workflow statuses `completed` and `failed`/`resume_failed`.

## Local run

```bash
cd showcase-api
pip install -r requirements-dev.txt
SHOWCASE_ALLOWED_ORIGINS=http://localhost:3000 uvicorn app:app --reload --port 8001
pytest -q
```

The server then listens on `http://127.0.0.1:8001` (for example,
`curl http://127.0.0.1:8001/api/showcase/dashboard`).

## CORS configuration

Browser access is controlled exclusively by the `SHOWCASE_ALLOWED_ORIGINS`
environment variable: a comma-separated list of **exact** origins, for
example the deployed Netlify showcase origin:

```text
SHOWCASE_ALLOWED_ORIGINS=https://your-showcase-site.netlify.app
```

Rules:

- No wildcard (`*`) origins are honoured — a wildcard value is ignored.
- No origin is allowed implicitly; unset means no cross-origin browser reads.
- Credentials are never enabled (`allow_credentials=False` semantics).
- Only `GET` (and CORS preflight) is permitted.

CORS is a browser access policy, not authentication or authorization. Every
response from this API is synthetic and safe for public disclosure.

## Render deployment settings (later phase — not configured here)

- **Root directory:** `showcase-api`
- **Build command:** `pip install -r requirements.txt`
- **Start command:** `uvicorn app:app --host 0.0.0.0 --port $PORT`
- **Environment variable:** `SHOWCASE_ALLOWED_ORIGINS` set to the exact
  Netlify showcase origin.

Free-tier limitations: Render free web services spin down when idle (cold
starts), have limited memory/CPU, and use ephemeral filesystems. This service
needs no writable persistence — all data is read from the bundled
`fixtures/showcase.json` at startup — so restarts are harmless.

## Security boundary

- Strictly read-only: no POST/PUT/PATCH/DELETE routes exist (405s), no
  admin routes, no authentication, no database or external API calls.
- API documentation routes (`/docs`, `/redoc`, `/openapi.json`) are disabled.
- This is a public demonstration API. Do not mistake it for a secure,
  multi-tenant production API, and never put real data behind it.
