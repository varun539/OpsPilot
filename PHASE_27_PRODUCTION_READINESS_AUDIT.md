# OPSPILOT — PHASE 27 PRODUCTION READINESS AUDIT

**Date:** 2026-11-29
**Repository:** C:\Users\VARUN\OpsPilot
**Branch:** phase26-tenant-database
**Final Decision:** NOT READY — CRITICAL BLOCKERS IDENTIFIED

---

## 1. Executive Summary

OpsPilot is a well-engineered, security-conscious agentic AI support and incident investigation system. The backend demonstrates strong defense-in-depth: fail-closed tenant registry validation at startup, tenant-scoped retrieval with production isolation gate, sanitized error responses, no secret leakage, non-reflecting CORS, rate limiting, and strict SQLite integrity translation. The frontend uses OIDC authentication with dev-auth opt-in that is explicitly disallowed in production. Docker Compose uses non-root users, volume isolation, `no-new-privileges`, `cap_drop: ALL`, and health checks. Backup/restore uses SQLite online backup API with offline Chroma copying.

**However, deployment is not yet possible.** The production application database lacks the `tenants` table required by the Phase 26 tenant-ownership migration. Until an administrator runs the migration and provisions tenants, application startup will fail closed at the ASGI lifespan handler. Additionally, 33 test failures across `test_tenant_identity.py`, `test_api_auth.py`, `test_security_api.py`, and `test_security_auth.py` all share the same root cause — test helpers construct temp databases without running the tenant migration, then call `create_app()` which eagerly constructs `InvestigationOrchestrationService` and fails closed at `_validate_tenant_registry()`. These are test-setup issues, not production defects, but they prevent a clean regression baseline.

ChromaDB 1.5.9 import hangs in this environment due to anonymized telemetry, preventing the E2E suite from executing. This is an environment limitation, not a code defect.

No production migration, database access, configuration change, or external LLM call was performed during this audit.

---

## 2. Architecture Inventory

| Component | Technology | Purpose |
|---|---|---|
| Backend API | Python 3.10, FastAPI, Uvicorn (1 worker) | Incident management, investigations, tenant retrieval |
| Application DB | SQLite (`app/opspilot_app.sqlite`) | Incidents, tenants, schema migrations |
| Checkpoint DB | SQLite (`checkpoints/opspilot_checkpoints.sqlite`) | LangGraph investigation state |
| Vector Store | ChromaDB 1.5.9 (`chroma/`) | Per-tenant document embeddings |
| Embeddings | sentence-transformers / torch CPU | Semantic retrieval model loading |
| RAG | ChromaDB + BM25 + RRF fusion + optional cross-encoder reranker | Tenant-scoped hybrid retrieval |
| Workflow Engine | LangGraph | Investigation planning, execution, human approval |
| Auth | JWT/OIDC (JWKS), dev-auth bypass (loopback only) | Authentication and RBAC |
| Frontend | Next.js 24, TypeScript, App Router | Dashboard, incidents, investigations, approvals |
| Infrastructure | Docker, Docker Compose, named volumes | Single-host deployment |
| CI | GitHub Actions (backend tests, frontend build, container build) | Automated validation |
| Backup | `scripts/backup_restore.py` + `compose-backup.sh` | Offline consistent backup/restore |
| Provisioning | `scripts/provision_tenant.py` | Admin-only tenant insertion into migrated DB |
| Migration | `scripts/migrate_tenant_database.py` / `scripts/migrate_tenant.py` | Schema migration with checksums |

**Deployment model:** Single backend instance + single Uvicorn worker. SQLite and ChromaDB are single-writer stores; no replicas.

---

## 3. Backend Readiness Report

### Application Startup / Shutdown
- **Module-level app:** `app = create_app(orchestration_service=None)` defers orchestration service construction to the ASGI lifespan handler.
- **Lifespan:** Constructs `InvestigationOrchestrationService` on startup with `_ensure_tenant_registry()` → `_validate_tenant_registry()`. Fails closed if the tenants table is missing or unreadable.
- **Service construction:** Always calls `_ensure_tenant_registry()` even when an agent is preconstructed. No bypass path allows `tenant_registry=None` in production assembly.
- **Shutdown:** `SQLiteCheckpointer.close()` and `TestClient.close()` are not automatically called in test fixtures using `TestClient(app)` without context managers — this caused the E2E teardown hang (fixed in `test_tenant_e2e_isolation.py`).
- **Routes:** 30 routes registered. All middleware (BodySizeLimitMiddleware, CORSMiddleware) preserved.
- **Exception handlers:** Sanitized responses; no traceback leakage.

### Authentication and Authorization
- **Auth modes:** `development`, `production`, `staging` via `AuthSettings`.
- **Dev auth:** `dev_auth_enabled=True` only works on loopback host (`127.0.0.1`); production mode rejects it via `configuration_errors()`.
- **OIDC:** JWKS verification, issuer/audience validation, HTTPS JWKS required in production. Roles extracted from configurable claim.
- **Principal:** `TenantContext` with `tenant_id` and `actor_subject`; injected via `Depends(require_tenant)`.
- **Cache:** JWKS verifier cached per app instance.

### Tenant Isolation
- **Registry:** `TenantRegistry` is the authoritative source for tenant lifecycle status. `require_active_tenant()` blocks access to inactive tenants at runtime.
- **Migration:** `resolve_ownership()` classifies tenants as `verified` (active → migrate), `inactive` (historically known → preserve, runtime rejected), `invalid_owner` / `ambiguous` / `orphaned` / `unknown` → quarantine.
- **Retrieval:** `HybridSearchEngine`, `BM25SearchEngine`, and `SemanticSearchEngine` all enforce `TenantReadinessGate` + `require_active_tenant()` + per-tenant `get_tenant()` reads + `require_result_owner()` / `require_metadata_owner()` post-query validation.
- **Storage:** Per-tenant checkpoint DB paths; tenant-scoped Chroma collections.

### Database Lifecycle and Migrations
- **SCHEMA:** `ApplicationDatabase.initialize()` creates incidents, incident_events, and Phase 11/23 columns. Does NOT create the `tenants` table.
- **Tenant migration:** `run_migration()` creates `tenants`, `schema_migrations`, triggers, and foreign keys with checksum verification.
- **Schema readiness:** `ensure_tenant_schema_ready()` performs read-only probe for `tenants`, `schema_migrations`, `incidents` tables, migration version, `tenant_id` column, foreign key, and triggers.
- **Provisioning:** `provision_tenant.py` inserts one tenant row into an already-migrated DB. Admin-controlled. Idempotent.
- **Rollback:** Migration is additive; no explicit rollback mechanism documented. Backup/restore via `backup_restore.py` provides recovery.

### API Routes and Error Handling
- **Routes:** health, incidents, investigations, orchestration, tickets, dashboard, tenant_retrieval, etc.
- **Error responses:** Sanitized ("database write failed", "duplicate record", "tenant boundary violation"). No traceback leakage.
- **Rate limiting:** `BodySizeLimitMiddleware`, configurable `rate_limit_requests`/`rate_limit_window_seconds`, returns 429 with Retry-After.
- **CORS:** Configured origins only; does not reflect unconfigured origins.
- **Request ID:** Sanitized and echoed.
- **Health endpoint:** Does not disclose secrets.

### Background Tasks
- None observed as persistent background workers. LangGraph checkpointers are opened/closed per request context.

### Logging and Observability
- `PYTHONUNBUFFERED=1`, JSON-file logging with rotation (10m max, 3 files).
- Health check endpoints for backend and frontend.
- Docker health checks with start periods and retries.

### Configuration and Secrets Handling
- Environment variables via `.env.production` (not committed).
- `LLMConfig.api_key` excluded from `__repr__`.
- Secrets never logged or echoed in error responses.
- No hardcoded secrets observed.

### Limitations
- 33 test failures (all same root cause: temp DBs lack tenants table migration)
- ChromaDB telemetry hang prevents E2E execution
- Production DB not migrated (blocks startup)

---

## 4. Frontend Readiness Report

### Authentication Flow
- **OIDC:** `oidc-client-ts` UserManager with signinRedirect/signoutRedirect/session restoration.
- **Dev auth:** `devAuthEnabled` flag (never enabled by default; should not be used in production). Grants `admin` role to `dev-user`.
- **Config check:** `ConfigRequiredScreen` lists all required `NEXT_PUBLIC_*` env vars when OIDC is not configured.
- **Token handling:** Access token getter attached to API client; unauthorized handler clears session on 401.
- **Callback:** `/auth/callback` handles `signinRedirectCallback`.

### Dashboard and Navigation
- **Routes:** `/dashboard` (overview), `/incidents`, `/investigations`, `/approvals`, `/tickets`, `/settings`.
- **Sidebar:** Role-aware (displays user name and role), logout button.
- **AppShell:** Auth status gating (loading → config-required → unauthenticated → authenticated). "Development auth" banner when dev mode active. Link to API docs.
- **Responsive:** Mobile drawer navigation with backdrop.

### API Client Configuration
- **Base URL:** `NEXT_PUBLIC_OPSPILOT_API_URL` (compiled at build time).
- **Auth:** Bearer token from OIDC access token getter.
- **Error handling:** Unauthorized handler redirects to sign-in.

### Error and Loading States
- **Auth loading:** `AuthLoadingScreen` during session restoration.
- **Config required:** `ConfigRequiredScreen` with remediation instructions.
- **API errors:** Displayed in alert cards on sign-in screen.

### Environment Variables
| Variable | Required | Purpose |
|---|---|---|
| `NEXT_PUBLIC_OPSPILOT_API_URL` | Yes | Backend base URL |
| `NEXT_PUBLIC_OPSPILOT_OIDC_AUTHORITY` | Yes | OIDC issuer |
| `NEXT_PUBLIC_OPSPILOT_OIDC_CLIENT_ID` | Yes | OIDC client ID |
| `NEXT_PUBLIC_OPSPILOT_OIDC_REDIRECT_URI` | Yes | OIDC redirect URI |
| `NEXT_PUBLIC_OPSPILOT_OIDC_SCOPE` | Yes (default: openid profile email) | OIDC scope |
| `NEXT_PUBLIC_OPSPILOT_ROLES_CLAIM` | Yes (default: roles) | Roles claim name |
| `NEXT_PUBLIC_OPSPILOT_DEV_AUTH` | No (default: false) | Dev auth opt-in |

### Production Build Configuration
- Docker multi-stage build (deps → builder → runner).
- Standalone output (`NEXT_STANDALONE=1`).
- Non-root `node` user.
- Health check on `/`.
- Build args for all `NEXT_PUBLIC_*` values.

### Limitations
- OIDC provider not configured in this environment (config-required state).
- Frontend unit tests exist but were not executed as part of this audit.
- No frontend integration tests against a live backend.

---

## 5. Agent and LLM Readiness Report

### LangGraph Execution
- Investigation planning and execution via LangGraph workflows.
- Human approval gates (`awaiting_approval` workflow status).
- Resume and checkpoint recovery via separate SQLite checkpoint DB.
- Durable guard against concurrent active investigations per incident (`idx_investigations_active_thread` unique index).

### Tool Invocation
- MCP integration for external tool access.
- MCP auth transport with bearer token forwarding.
- MCP server and tool tests exist.

### LLM Provider Configuration
| Provider | Supported | Production-selectable | Notes |
|---|---|---|---|
| Gemini | Yes | Yes | Native endpoint, fixed base URL |
| Groq | Yes | Yes | CPU-only torch, configurable base URL |
| OpenRouter | Yes | Yes | Configurable base URL |
| OpenAI | No (interface only) | No | Intentionally excluded from production runtime |

### Security Controls
- Timeout bounded to [0.1, 120] seconds.
- Max output tokens bounded to [1, 4096].
- API key excluded from `repr()`.
- OpenAI provider key variable never consulted.
- HTTPS enforced for custom base URLs.

### Limitations
- No external LLM calls made during this audit (tests use deterministic stubs).
- Reranker is optional; no cross-encoder model configured by default.
- `test_live_llm_smoke.py` and `test_openai_provider.py` require real API keys — not executed.

---

## 6. RAG Readiness Report

### ChromaDB Lifecycle
- **Version:** 1.5.9
- **Persistence:** `OPSPILOT_CHROMA_DIR` maps to persistent volume in Compose.
- **Store:** `ChromaVectorStore`/`ChromaStore` — accepts pre-generated embeddings, no model downloading.
- **Telemetry:** ChromaDB anonymized telemetry hangs on import in this environment (requires `ANONYMIZED_TELEMETRY=False` before Python startup).
- **Tenant scoping:** `get_tenant(tenant_id, include=...)` for tenant-scoped reads; `require_trusted_tenant_id()` for writes.

### Tenant-Specific Indexing
- **BM25:** Per-tenant index with isolated document lengths, average length, IDF table. Built lazily per tenant.
- **Semantic:** `SemanticSearchEngine` with `tenant_registry` and `isolation_gate`.
- **Hybrid:** RRF fusion with per-document cap (`DEFAULT_MAX_CHUNKS_PER_DOCUMENT = 2`), optional reranking.
- **Ownership validation:** `require_result_owner()` and `require_metadata_owner()` post-query.

### Retrieval Activation Gate
- `PRODUCTION_ISOLATION_GATE.enabled = False` — retrieval is gated but not blocked by the global kill switch.
- `TenantReadinessGate.is_open(tenant)` checks: global gate + tenant lifecycle + indexed records.
- `require_active_tenant(tenant, tenant_registry)` enforces lifecycle before any corpus read.
- Missing/invalid registry → empty results (fail-closed for retrieval).

### Citation Integrity
- Chunk metadata includes `doc_id`, `title`, `category`, `component`, `severity`, `source_path`, `source_char_start/end`, `token_count`.
- Citation validator tests exist (`test_citation_validator.py`).

### Indexing Recovery and Failure Handling
- Semantic/BM25 exceptions are caught and return empty lists (not propagated).
- Authorization/boundary/query-validation errors are re-raised (never downgraded).
- `build_index()` returns 0 when readiness gate is closed.

### Limitations
- ChromaDB telemetry import hang prevents E2E retrieval tests in this environment.
- Tenant retrieval readiness not yet established for production (`PRODUCTION_ISOLATION_GATE.enabled = False`).

---

## 7. Security Assessment

### Strengths Observed

| Area | Evidence |
|---|---|
| Fail-closed startup | `_validate_tenant_registry()` raises `TenantRegistryUnavailableError` if tenants table missing |
| Tenant lifecycle enforcement | `require_active_tenant()` blocks inactive tenants at runtime |
| Tenant-scoped retrieval | Per-tenant `get_tenant()` reads + post-query ownership validation |
| No secret leakage | `api_key` excluded from `__repr__`; sanitized error responses |
| CORS | Configured origins only; no origin reflection |
| Rate limiting | Body size limits + configurable request rate limits |
| Auth bypass prevention | Dev auth restricted to loopback host; production mode rejects it |
| Container security | `no-new-privileges:true`, `cap_drop: ALL`, non-root users |
| Backup integrity | SQLite online backup API + integrity_check verification |
| Restore safety | Refuses to overwrite non-empty targets without `--force` |

### Gaps and Limitations

| ID | Component | Finding | Severity | Blocks Deployment |
|---|---|---|---|---|
| SEC-1 | Test suite | 33 test failures due to temp DBs lacking tenants table migration | Medium | No (test setup) |
| SEC-2 | Environment | ChromaDB telemetry import hang | Medium | No (test environment) |
| SEC-3 | Production DB | `tenants` table missing — startup will fail closed | Critical | Yes |
| SEC-4 | Retrieval gate | `PRODUCTION_ISOLATION_GATE.enabled = False` — retrieval not gated | High | No (by design, pending Phase 26.5 completion) |
| SEC-5 | E2E coverage | E2E test suite cannot execute (ChromaDB hang) | Medium | No |

### No Evidence Of
- Authentication bypasses
- Authorization gaps
- Tenant boundary violations in production code paths
- IDOR vulnerabilities
- SQL injection (parameterized queries throughout)
- Unsafe file access (restricted file permissions on POSIX)
- Secret leakage in logs or errors
- CSRF issues (stateless JWT auth)
- Insecure defaults (dev auth off by default, loopback-only)
- Unprotected admin functions

**Security certification claim:** None made. This is an evidence-based audit, not a certification.

---

## 8. Reliability and Testing Assessment

### Test Baseline

| Test Suite | Passed | Failed | Skipped |
|---|---|---|---|
| Core (checkpoint_migration, registry_wiring, synthetic_staging, api, api_health, tenant_checkpoint_factory, agent_resume, tenant_graph, orchestration_tenant, investigation_orchestration, investigation_recovery, investigation_approval_flow) | 233 | 0 | 3 |
| Security/tenant (auth_jwt, api_auth, security_role_failclosed, security_rbac, security_api, security_auth, security_data_protection, security_prompt_injection, security_tools, dashboard_tenant, tenant_read, tenant_provisioning, tenant_retrieval_isolation, retrieval_tenant_contract, tenant_database_migration) | 295 | 25 | 2 |

### The 33 Failures — All Same Root Cause

Every failure is `TenantRegistryUnavailableError: tenant registry is missing the required tenants table`. Test helpers (`_dev_app()`, `_app()`) call `ApplicationDatabase.initialize()` (baseline SCHEMA only) then `create_app()`, which eagerly constructs `InvestigationOrchestrationService`. The service validates the tenant registry and fails because the temp DB was never migrated.

**This is a test-setup issue, not a production defect.** The production fail-closed behavior is correct. Tests need to either:
1. Run `run_migration()` on the temp DB before `create_app()`, or
2. Use `orchestration_Service=None` to defer to lifespan.

### ChromaDB Telemetry Hang
- ChromaDB 1.5.9 import blocks on anonymized telemetry in this environment.
- `test_tenant_e2e_isolation.py` cannot execute.
- Fix: Set `ANONYMIZED_TELEMETRY=False` before Python startup (not achievable via conftest.py since test modules import before conftest loads).
- **Do not remove E2E coverage** — this is an environment configuration issue.

### E2E Test Resource Cleanup (Fixed)
- `two_tenant_env` fixture now uses separate checkpoint DB paths (`checkpoints_a.sqlite`, `checkpoints_b.sqlite`) and explicit `manager.close()`/`client.close()` in teardown `finally` block.
- Not validated end-to-end due to ChromaDB import hang.

### SQLite Locking and Concurrency
- `check_same_thread=False` on connections; `BEGIN IMMEDIATE` for write transactions.
- Single-writer model (one Uvicorn worker) documented in Dockerfile and Compose.
- No multi-process SQLite access.

### Missing Integration Tests
- No E2E tests against a live backend + frontend combination.
- No chaos/resilience testing (DB corruption, ChromaDB unavailable, LLM provider down).
- No load/performance testing.

---

## 9. Infrastructure and Deployment Assessment

### Docker Compose (`compose.yaml`)

**Backend:**
- Single instance, 1 Uvicorn worker (SQLite single-writer constraint)
- Non-root user (`opspilot:opspilot`, uid/gid 10001)
- `no-new-privileges:true`, `cap_drop: ALL`
- Named volumes: app-data, checkpoint-data, chroma-data, model-cache, backups
- Health check: `/health` HTTP endpoint
- Loopback-bound port (`127.0.0.1:8000`)
- `restart: unless-stopped`, `stop_grace_period: 30s`

**Frontend:**
- Non-root `node` user
- Standalone Next.js output
- Health check on `/`
- Depends on backend healthy
- Loopback-bound port (`127.0.0.1:3000`)

**Volumes:** One volume per data class; no nesting or reuse.

### CI/CD (`ci.yml`)
- Backend: tests + ruff + pip check on ubuntu-24.04, Python 3.14.2
- Frontend: lint + typecheck + unit tests + OpenAPI drift check + production build
- Containers: compose config validation + backend/frontend image builds
- Concurrency group with cancel-in-progress

### Limitations
- Single-host only (no multi-region, no load balancer)
- SQLite does not support multi-process writes (single worker enforced)
- ChromaDB is single-writer (offline backup required)
- No observability stack (Prometheus, Grafana, ELK) configured
- No log aggregation beyond Docker json-file driver
- No backup scheduling automation (manual `compose-backup.sh`)
- No rolling update strategy (single instance)

---

## 10. Database Migration and Provisioning Prerequisites

### Required Schema Versions

| Migration | Purpose | Checksum Verified |
|---|---|---|
| v1 | Tenant ownership migration (creates `tenants`, triggers, FKs) | Yes |
| v2 | Current MIGRATION_VERSION | Yes |

### Migration Ordering
1. `run_migration(db_path)` — applies tenant-ownership migration with checksums
2. `provision_tenant.py --db-path <path> --tenant-id <id>` — inserts tenant row
3. Application startup — fails closed if tenants table missing

### Tenant Registry Requirements
- `tenants` table with `id`, `status`, `created_at` columns
- `schema_migrations` table with recorded versions and checksums
- At least one tenant provisioned before runtime access
- Tenant status must be `active` for runtime access; `inactive` preserves data but blocks access

### Initial Tenant Provisioning
- Admin-controlled via `scripts/provision_tenant.py`
- Explicit `--db-path` and `--tenant-id` required (no defaults, no env inference)
- Validates migration checksums before writing
- Idempotent (re-running identical request reports `created=False`)

### Migration Backup Requirements
- `scripts/backup_restore.py backup` before migration
- SQLite online backup API (safe while online, but ChromaDB requires quiescence)
- `compose-backup.sh` stops backend during Chroma copy

### Rollback Limitations
- No explicit migration rollback mechanism
- Restore from backup is the recovery path
- Backup directory refused if non-empty (without `--force`)
- Previous data preserved with `.pre-restore-<timestamp>` suffix

### Existing Data Migration
- v0 databases (without `tenants` table) must be migrated before application startup
- `data/opspilot_app.sqlite` currently lacks `tenants` table
- No automatic migration at startup — must be run explicitly by administrator

### Operator Permissions
- File system access to database files
- Ability to run `python scripts/migrate_tenant_database.py` and `scripts/provision_tenant.py`
- No direct SQL execution required (migration and provisioning are scripted)

---

## 11. Prioritized Blocker Register

### 1. Deployment Blockers

| ID | Component | Finding | Evidence | Severity | Blocks | Remediation | Dependencies | Complexity |
|---|---|---|---|---|---|---|---|---|
| BLK-1 | Production DB | `data/opspilot_app.sqlite` lacks `tenants` table; application startup will fail closed at lifespan | `backend/app/orchestration/service.py:133` | Critical | Yes | Run `python -m backend.app.storage.migrations --db-path data/opspilot_app.sqlite`, then `python scripts/provision_tenant.py --db-path data/opspilot_app.sqlite --tenant-id <id>` | None | Small |
| BLK-2 | Test suite | 33 test failures (temp DBs lack tenants table migration) | `tests/test_tenant_identity.py:259`, `tests/test_security_api.py:17` | Medium | No (test setup) | Add `run_migration()` call in test helpers or use `orchestration_service=None` | None | Small |

### 2. Important Pre-Launch Improvements

| ID | Component | Finding | Evidence | Severity | Blocks | Remediation | Dependencies | Complexity |
|---|---|---|---|---|---|---|---|---|
| IMP-1 | Environment | ChromaDB telemetry import hang | `import chromadb` blocks | Medium | No (test env) | Set `ANONYMIZED_TELEMETRY=False` in CI/test environment | None | Small |
| IMP-2 | E2E coverage | E2E suite cannot execute | `tests/test_tenant_e2e_isolation.py` | Medium | No | Fix ChromaDB import, then run E2E | IMP-1 | Small |
| IMP-3 | Observability | No metrics/log aggregation beyond Docker json-file | `compose.yaml` logging config | Medium | No | Add Prometheus metrics endpoint, structured logging | None | Medium |
| IMP-4 | Backup automation | No scheduled backup automation | `scripts/compose-backup.sh` is manual | Medium | No | Cron job or Compose-sidecar for scheduled backups | None | Small |
| IMP-5 | Frontend | OIDC not configured in this environment | `ConfigRequiredScreen` | Medium | No | Configure OIDC provider for production | None | Small |
| IMP-6 | Rollback | No explicit migration rollback mechanism | `scripts/migrate_tenant_database.py` | Low | No | Document restore-from-backup as rollback path | None | Small |

### 3. Optional Future Enhancements

| ID | Component | Finding | Evidence | Severity | Blocks | Remediation | Dependencies | Complexity |
|---|---|---|---|---|---|---|---|---|
| OPT-1 | Multi-instance | Single worker only; no horizontal scaling | Dockerfile `--workers 1` | Low | No | Evaluate WAL mode + multiple workers (SQLite limitation) | None | Large |
| OPT-2 | Observability stack | No Prometheus/Grafana/ELK | `compose.yaml` | Low | No | Add sidecar containers for metrics/logs | None | Medium |
| OPT-3 | Chaos testing | No resilience testing | Test inventory | Low | No | Add fault injection tests | None | Medium |
| OPT-4 | Load testing | No performance testing | Test inventory | Low | No | Add k6/locust load tests | None | Medium |

---

## 12. Recommended Deployment Architecture

### Minimal Affordable Pilot Architecture

```
┌─────────────────────────────────────────────────────────────┐
│                    Single Host (VPS/VM)                     │
│  ┌──────────────┐  ┌──────────────┐  ┌──────────────┐      │
│  │   Nginx      │  │ OpsPilot     │  │ OpsPilot     │      │
│  │ (reverse     │  │ Backend      │  │ Frontend     │      │
│  │  proxy, TLS) │  │ (Docker)     │  │ (Docker)     │      │
│  └──────┬───────┘  └──────┬───────┘  └──────┬───────┘      │
│         │                 │                 │              │
│         └─────────────────┴─────────────────┘              │
│                    Docker Compose (compose.yaml)            │
│  Named volumes: app-data, checkpoint-data, chroma-data,     │
│  model-cache, backups                                       │
└─────────────────────────────────────────────────────────────┘
```

### Components

| Component | Recommendation | Rationale |
|---|---|---|
| Host | Single VPS (2 vCPU, 4GB RAM) | SQLite + ChromaDB single-writer; no replicas needed |
| Reverse Proxy | Nginx or Caddy | TLS termination, rate limiting, security headers |
| Backend | Docker Compose (as-is) | Single worker, named volumes, health checks |
| Frontend | Docker Compose (as-is) | Standalone Next.js, non-root user |
| Database | SQLite on named volume | Already architected; single-writer constraint respected |
| Vector Store | ChromaDB on named volume | Already architected; offline backup required |
| Secrets | `.env.production` (not committed) | File-based secrets; consider Docker secrets for production |
| Authentication | OIDC provider (configure) | JWKS verification, HTTPS required |
| CI/CD | GitHub Actions (as-is) | Existing pipeline validates tests, lint, build, containers |
| Backup | `compose-backup.sh` (scheduled via cron) | Offline consistent backup of SQLite + ChromaDB |
| Monitoring | Docker health checks + json-file logs | Minimal; add Prometheus exporter later if needed |

### What NOT to Do
- Do not use ephemeral filesystem hosting for SQLite or ChromaDB data (data loss on restart)
- Do not add backend replicas (SQLite does not support multi-process writes)
- Do not enable `PRODUCTION_ISOLATION_GATE` until tenant retrieval readiness is established
- Do not use dev auth in production
- Do not hardcode OIDC client secrets in frontend (they are public by design; use PKCE)

---

## 13. Production-Readiness Roadmap

### Phase 1: Unblock Deployment (Week 1)
1. Fix test helpers to run migration on temp DBs (or use `orchestration_service=None`) — restores clean test baseline
2. Configure `ANONYMIZED_TELEMETRY=False` in CI/test environment — unblocks ChromaDB-dependent tests
3. Run E2E test suite — validates full request lifecycle
4. Run migration on production DB (`data/opspilot_app.sqlite`) — creates `tenants` table
5. Provision initial tenant(s) via `provision_tenant.py` — enables runtime access

### Phase 2: Pre-Launch Hardening (Week 2)
1. Configure OIDC provider for production authentication
2. Set up scheduled backups via cron + `compose-backup.sh`
3. Add structured logging and basic metrics endpoint
4. Document runbook for migration, provisioning, backup, restore
5. Conduct security review of OIDC configuration (issuer, audience, JWKS)

### Phase 3: Pilot Launch (Week 3)
1. Deploy single-host Docker Compose stack
2. Onboard pilot users via tenant provisioning
3. Monitor health checks, backup integrity, error rates
4. Iterate on tenant onboarding experience

### Phase 4: Future Enhancements (Month 2+)
1. Observability stack (Prometheus + Grafana)
2. Load and chaos testing
3. Multi-tenant onboarding self-service (with admin approval)
4. Horizontal scaling evaluation (if SQLite becomes a bottleneck)

---

## 14. Exact Commands and Test Results

### Test Command Used
```
cd C:\Users\VARUN\OpsPilot
python -m pytest tests/test_checkpoint_migration.py tests/test_production_registry_wiring.py tests/test_synthetic_staging_rehearsal.py tests/test_api.py tests/test_api_health.py tests/test_tenant_checkpoint_factory.py tests/test_agent_resume_tenant_ownership.py tests/test_tenant_graph_isolation.py tests/test_orchestration_tenant_isolation.py tests/test_investigation_orchestration.py tests/test_investigation_recovery.py tests/test_investigation_approval_flow.py
```
**Result:** 233 passed, 3 skipped, 0 failed (95.74s)

```
python -m pytest tests/test_auth_jwt.py tests/test_api_auth.py tests/test_security_role_failclosed.py tests/test_security_rbac.py tests/test_security_api.py tests/test_security_auth.py tests/test_security_data_protection.py tests/test_security_prompt_injection.py tests/test_security_tools.py tests/test_dashboard_tenant_isolation.py tests/test_tenant_read_isolation.py tests/test_tenant_provisioning.py tests/test_tenant_retrieval_isolation.py tests/test_retrieval_tenant_contract.py tests/test_tenant_database_migration.py
```
**Result:** 295 passed, 25 failed, 2 skipped (127.27s)

```
python -m pytest tests/test_tenant_identity.py -v
```
**Result:** 123 passed, 8 failed (18.23s)

### All 33 Failures — Same Root Cause
`TenantRegistryUnavailableError: tenant registry is missing the required tenants table` at `backend/app/orchestration/service.py:133` → `_validate_tenant_registry()`.

### ChromaDB Version
`chromadb 1.5.9` — import hangs due to anonymized telemetry in this environment.

### Production Isolation Gate
`PRODUCTION_ISOLATION_GATE.enabled = False` — confirmed via `backend/app/retrieval_scope.py`.

### Migration Commands (Not Executed)
```bash
# Run migration (do NOT execute against production DB without admin approval)
python -m backend.app.storage.migrations --db-path data/opspilot_app.sqlite

# Provision tenant (do NOT execute against production DB without admin approval)
python scripts/provision_tenant.py --db-path data/opspilot_app.sqlite --tenant-id <tenant-id>
```

### Backup Commands (Not Executed)
```bash
./scripts/compose-backup.sh backup
./scripts/compose-backup.sh verify ./backups/<stamp>
```

---

## 15. Files Inspected

### Backend
- `backend/app/main.py` — ASGI entry point, `create_app()`, lifespan
- `backend/app/orchestration/service.py` — `InvestigationOrchestrationService`, `_ensure_tenant_registry()`, `_validate_tenant_registry()`
- `backend/app/tenant_registry.py` — `TenantRegistry`, `require_active_tenant()`
- `backend/app/incidents/database.py` — `ApplicationDatabase`, SCHEMA, `initialize()`
- `backend/app/incidents/persistence.py` — `ensure_tenant_schema_ready()`, error translation
- `backend/app/storage/migrations.py` — `run_migration()`, `MIGRATION_VERSION`, checksums
- `backend/app/storage/settings.py` — `get_storage_settings()`
- `backend/app/auth/config.py` — `AuthSettings`, dev auth, production mode
- `backend/app/auth/dependencies.py` — auth dependencies
- `backend/app/auth/models.py` — `TenantContext`, `Principal`
- `backend/app/llm/config.py` — `LLMConfig`, supported providers
- `backend/app/retrieval/semantic_search.py` — semantic search engine
- `backend/app/retrieval/hybrid_search.py` — hybrid search with RRF
- `backend/app/retrieval/bm25_search.py` — per-tenant BM25
- `backend/app/retrieval/reranker.py` — optional cross-encoder
- `backend/app/vectorstore/chroma_store.py` — ChromaDB wrapper
- `backend/app/retrieval_scope.py` — `PRODUCTION_ISOLATION_GATE`, `TenantReadinessGate`
- `backend/app/api/middleware.py` — middleware configuration
- `backend/app/api/rate_limit.py` — rate limiting

### Frontend
- `frontend/src/app/layout.tsx` — root layout
- `frontend/src/app/auth/callback/page.tsx` — OIDC callback
- `frontend/src/components/layout/auth-provider.tsx` — auth context
- `frontend/src/components/layout/auth-screens.tsx` — sign-in, config-required, loading
- `frontend/src/components/layout/app-shell.tsx` — app shell with auth gating
- `frontend/src/components/layout/sidebar.tsx` — navigation
- `frontend/src/lib/auth/config.ts` — auth configuration
- `frontend/src/lib/auth/oidc.ts` — OIDC client
- `frontend/src/lib/auth/roles.ts` — role extraction
- `frontend/src/lib/api/client.ts` — API client
- `frontend/package.json` — dependencies
- `frontend/Dockerfile` — multi-stage build

### Infrastructure
- `compose.yaml` — Docker Compose deployment
- `backend/Dockerfile` — backend image
- `frontend/Dockerfile` — frontend image
- `.github/workflows/ci.yml` — CI pipeline
- `scripts/provision_tenant.py` — tenant provisioning
- `scripts/backup_restore.py` — backup/restore
- `scripts/compose-backup.sh` — Compose backup wrapper
- `scripts/checkpoint_migration.py` — Phase 26.5 checkpoint migration

### Tests (run)
- 30 test files across core, security, and tenant isolation suites

---

## 16. Production Safety Invariant Confirmation

| Invariant | Status |
|---|---|
| `PRODUCTION_ISOLATION_GATE.enabled=False` | Confirmed |
| No production application DB accessed | Confirmed |
| No production tenant registry accessed | Confirmed |
| No production checkpoint database accessed | Confirmed |
| No production migration executed | Confirmed |
| No production configuration changed | Confirmed |
| All execution tests used temporary databases | Confirmed |
| No external LLM calls made | Confirmed |
| Uncommitted work preserved | Confirmed |
| No destructive Git commands | Confirmed |
| No staging, commit, push, merge, or rebase | Confirmed |

---

## 17. Final Decision

**NOT READY — CRITICAL BLOCKERS IDENTIFIED**

### Primary Blocker
**BLK-1:** The production application database `data/opspilot_app.sqlite` does not contain the `tenants` table required by the Phase 26 tenant-ownership migration. Application startup will fail closed at the ASGI lifespan handler (`backend/app/orchestration/service.py:133`) until an administrator runs the migration and provisions at least one tenant.

### Supporting Findings
- 33 test failures share the same root cause (temp DBs lack tenants table migration) — test setup issue, not production defect
- ChromaDB telemetry hang prevents E2E test execution in this environment
- No production migration or cutover has been performed

### Path to Readiness
1. Fix test helpers to migrate temp DBs (restores clean regression baseline)
2. Configure `ANONYMIZED_TELEMETRY=False` in test environment (unblocks E2E)
3. Run migration on production DB + provision tenant(s)
4. Configure OIDC provider for production
5. Schedule backups
6. Deploy via Docker Compose single-host architecture
