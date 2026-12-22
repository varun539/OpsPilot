# ADR-001: Free-Tier Deployment and Storage Architecture

**Status:** Proposed — not implemented, deployed, or production-ready.

**Date:** 2026-12-22

**Deciders:** OpsPilot maintainers

**Supersedes:** None

**Related work:** Phase 10A read-only audit of SQLite/Chroma migration to Neon/pgvector; current deployment, authentication, AI, checkpoint, and Sentry code reviewed in this session.

## 1. Context and constraints

### 1.1 Current architecture

OpsPilot is a FastAPI/Next.js incident and investigation platform. The backend runs a single Uvicorn worker because application state and LangGraph checkpoints currently use local SQLite files and local ChromaDB. The repository does not contain an application PostgreSQL driver, pgvector adapter, Auth0 integration, Cloudflare Workers AI adapter, or Sentry queue integration.

- The production Compose stack runs Caddy, Keycloak, PostgreSQL for Keycloak, and one backend container on a single OCI Always Free ARM64 host. It uses named volumes for the application database, checkpoints, Chroma, model cache, and backups. `compose.production.yaml:15-17, 85-173, 247-313`.
- The backend image builds a Python 3.14 environment that includes PyTorch, sentence-transformers, and ChromaDB for the live AI runtime and indexing. It runs `uvicorn ... --workers 1`. `backend/Dockerfile:11-87`.
- The application database is SQLite at `OPSPILOT_APP_DB`, with the default `/var/lib/opspilot/app/opspilot_app.sqlite` in Compose. `compose.production.yaml:258-275`.
- Checkpoints default to `OPSPILOT_CHECKPOINT_DB` or `data/opspilot_checkpoints.sqlite`. Production Compose maps that path to a checkpoint volume. `compose.production.yaml:258-275`, `backend/app/agent/checkpointer.py:19-47`.
- The orchestration service derives a per-tenant checkpoint root from the parent of the resolved checkpoint path and uses `TenantCheckpointerManager`/`TenantGraphManager` to create one hashed SQLite file per tenant under that root. `backend/app/orchestration/service.py:218-257`, `backend/app/agent/tenant_checkpoints.py:47-111`.
- The `TenantCheckpointerManager` module docstring says it is not wired into production graph execution, but the orchestration service does use it. That docstring is stale. `backend/app/agent/tenant_checkpoints.py:1-9`.
- The shared legacy checkpoint database remains available for compatibility. The per-tenant root is the parent of `OPSPILOT_CHECKPOINT_DB`; Compose does not set `OPSPILOT_CHECKPOINT_DIR`, so the root is `/var/lib/opspilot/checkpoints`. `backend/app/orchestration/service.py:66-68, 218-257`.
- The migration framework is at `MIGRATION_VERSION = 3`, with v1 `tenant_ownership_v1`, v2 `tenant_retrieval_settings_v2`, and v3 `sentry_webhook_receipts_v3`. Migrations are explicit/operator-run and are not automatically executed by `ApplicationDatabase.initialize()`. v1 creates `tenants`, adds `tenant_id` to the tenant-scoped incident tables, adds indexes/triggers, and backfills legacy rows only when `OPSPILOT_LEGACY_TENANT_ID` is set. An empty database receives no default tenant. `backend/app/storage/migrations.py:1469-1621, 1859-1921`; `backend/app/storage/migration_constants.py`.
- v1 backfill fails when the database has rows and no valid legacy tenant ID. It creates backups, validates tenant consistency and integrity, and preserves canonical conflict messages `conflict: primary key already exists` and `conflict: unique value already exists`. The trigger SQL must not be changed.
- The application schema includes `incidents`, `tickets`, `investigations`, `evidence`, `approvals`, `resolutions`, `incident_events`, and `investigation_execution_events`, plus `tenants`, `tenant_retrieval_settings`, and `sentry_webhook_receipts` after migration. `investigations` has a nullable `thread_id`; `investigation_execution_events` has `tenant_id` and a foreign key to `tenants`. `backend/app/incidents/database.py:10-140`.
- Chroma uses collection `opspilot_embeddings`, cosine distance, a persistent client under `OPSPILOT_CHROMA_DIR` or a repository-local `chroma/` directory, and pinned embeddings from `sentence-transformers/all-MiniLM-L6-v2` at revision `1110a243fdf4706b3f48f1d95db1a4f5529b4d41` (384 dimensions, CPU-only, L2-normalized, max sequence length 240). `backend/app/vectorstore/chroma_store.py:123-216`, `backend/app/embeddings/model.py`.
- Chunk identifiers are deterministic and tenant-namespaced: `<tenant_id>#<local_id>`, with `#` as the separator. Tenant ownership is written only by the trusted writer; document frontmatter and extra metadata cannot set `tenant_id`. `backend/app/tenant_namespace.py:32-45, 100-159`.
- Chroma metadata includes tenant and namespaced token/parent/doc IDs, source IDs, parent index, title/category/component/severity/source type/path, tokenizer name/revision, token count/max tokens/overlap, source character ranges, applicability, tags, related documents, last-updated time, and serialized extra metadata. `backend/app/vectorstore/chroma_store.py:123-216`.
- The indexing script documents 8 knowledge-base documents and 203 token chunks. Actual production Chroma counts and contents were not inspected. `scripts/persist_embeddings.py`.
- Retrieval uses semantic search, BM25, top-k 20, RRF with k=60, and a final window limited to 2 chunks per document. BM25 is an in-memory index rebuilt from the current chunk set. `backend/app/retrieval/semantic_search.py`, `hybrid_search.py`, `bm25_search.py`.
- The AI mode is `disabled` by default; `live` assembles the configured LLM provider, local embedding model, Chroma, hybrid retrieval, and RAG service. A live runtime that cannot be assembled fails startup rather than silently producing deterministic reports. There is no third fallback mode. `backend/app/ai/config.py:3-69`.
- The LLM configuration supports Gemini by default and Groq/OpenRouter with configured base URLs; the paid OpenAI provider is retained for compatibility/tests but is not selectable in production. `backend/app/llm/config.py:19-25, 96-104`.
- Authentication is provider-agnostic JWT validation with configurable issuer, audience, JWKS URL, algorithms, roles claim (default `roles`), and tenant claim (default `tenant_id`). Production requires HTTPS JWKS outside loopback, rejects `OPSPILOT_DEV_AUTH_ENABLED`, and has no default tenant. The tenant registry is the authoritative read-only lifecycle source; only `ACTIVE_TENANT_STATUS = "active"` permits access. Development auth requires loopback and is disabled by default. `backend/app/auth/config.py:37-82, 111-150`.
- The Compose production identity tier is Keycloak 26.8.2 backed by PostgreSQL, not Auth0. The backend loads only `.env.production`; Keycloak/PostgreSQL credentials are isolated in `deploy/.env.keycloak`. `compose.production.yaml:85-173, 253-257`.
- Sentry is a direct backend webhook. The receiver enforces a body-size limit, verifies HMAC-SHA256 over the exact raw bytes, validates the timestamp, resource/action, installation, and tenant from trusted server configuration, and persists durable receipts. It creates an incident in a logical step with the receipt and does not run LLM/graph work during webhook delivery. The full payload is not stored; only sanitized metadata and a bounded exception summary are recorded. No Cloudflare Queue path exists. `backend/app/integrations/sentry/service.py:140-247, 331-415`.
- The current Render configuration deploys only `opspilot-showcase-api`, a standalone synthetic read-only demo API. It is not the real backend. `render.yaml:1-10`.
- Backup is a Docker-volume pipeline with SQLite online backups, Chroma copies, optional Keycloak `pg_dump`, encryption, remote upload, verification, and restore rehearsal. A clean-host restore has not been demonstrated. Docker-volume backup does not directly apply to managed Postgres. `docs/backup-operations.md`.
- The local audit filesystem contains `data/opspilot_app.sqlite` at 143,360 bytes and `data/opspilot_checkpoints.sqlite` plus hashed checkpoint files at 0 bytes; `data/checkpoints` exists. These are not proof of production content or counts.

### 1.2 Provider limits to validate before implementation

The following values were fetched or identified from provider documentation. They are planning inputs, not a guarantee; quotas and terms must be re-checked at implementation time.

| Service | Free-tier planning value | Consequence for OpsPilot |
|---|---|---|
| Vercel Hobby | Non-commercial use restriction; verify current limits | If OpsPilot is commercial, Vercel Hobby may not be permitted without a paid/commercial plan or another platform. |
| Render Free web service | 512 MB memory, 0.1 CPU, spin-down after inactivity, ephemeral disk, no persistent disk | Single lightweight backend only; no local ML stack; no persistent SQLite/Chroma; cold starts; long requests must fit request limits. |
| Neon Free | 100 projects, 10 branches, 100 CU-hours/project, 1 GB Postgres storage/project, 20 GB account total, 5 GB egress/project, 5-minute autosuspend, 6-hour history, 1 manual snapshot | Managed Postgres and pgvector are feasible for small data; backups need external copies; no PITR beyond 6 hours; storage/egress/CU monitoring required. |
| Cloudflare Workers Free | 100,000 requests/day, 10 ms CPU, 128 MB memory, 50 subrequests, 64 MiB worker | Sentry Worker and metadata handling must be small; large payloads need a different path; Worker CPU/time limits apply. |
| Cloudflare Queues Free | 10,000 queues, 128 KB messages, 100 retries, 15-minute consumer, non-configurable 24-hour retention on Free | Sentry payloads near or above 128 KB cannot be queued directly; serialization/base64 overhead counts; retries and retention are bounded. |
| Cloudflare Workers AI Free | 10,000 neurons/day, 3,000 embeddings requests/min, 300 text-generation requests/min unless paid | Daily inference/embedding budget is the main capacity limit; quota exhaustion must fail closed and be monitored; no silent fallback. |
| Auth0 Free | Roughly 25,000 MAUs, 5 organizations, 1 custom domain requiring card verification, no role management on Free, 1-day logs, no SLA | Tenant/org count, role provisioning, audit retention, and uptime guarantees are constrained; custom domain conflicts with the no-credit-card goal unless a default domain is acceptable. |

### 1.3 Problem

OpsPilot needs a low-cost, maintainable deployment with durable application state, durable LangGraph checkpoints, tenant-scoped retrieval, managed identity, hosted inference/embeddings, and durable Sentry ingestion. The current architecture is strong on tenant-scoped writes and ownership checks but relies on local SQLite/Chroma state and a single OCI host. Moving to free managed services introduces state, quota, cold-start, backup, identity, and cross-service consistency risks.

The ADR must document proposed decisions and migration safety without claiming that the resulting architecture is production-ready or deployed.

## 2. Decision

### 2.1 Summary

1. **Frontend:** host the existing Next.js frontend on Vercel, with a custom domain and TLS, subject to Vercel's commercial-use policy. Keep the API contract and authentication flow compatible with the backend.
2. **Backend:** run the FastAPI API on a single Render Free web service, single worker, with no persistent local disk. Use Neon PostgreSQL for application data, vectors, and checkpoints. Use Workers AI for LLM/embedding inference. Use Auth0 for OIDC. Use a Cloudflare Worker/Queues path for Sentry while keeping the backend as verifier of record.
3. **Application database:** migrate the current SQLite schema to PostgreSQL with explicit versioned migrations, preserving IDs, foreign keys, uniqueness, tenant ownership, and canonical conflict behavior. Do not reuse SQLite `PRAGMA`/trigger code unchanged.
4. **Checkpoints:** use the official `langgraph-checkpoint-postgres` package with a shared Postgres checkpoint store, tenant-derived thread IDs, and enforced ownership. Migrate both the shared legacy checkpoint database and every per-tenant SQLite checkpoint file. Quarantine ambiguous/orphaned/invalid-owner threads rather than guessing ownership.
5. **Vectors:** export Chroma metadata and vectors into pgvector. If the embedding model, revision, and dimension are unchanged, insert the existing vectors; otherwise re-embed all chunks. Preserve deterministic IDs and tenant namespacing, retain BM25/RRF behavior initially, and verify retrieval parity.
6. **Identity:** replace Keycloak with Auth0 OIDC in production while retaining the backend's generic JWT verifier. Map Auth0 claims to the existing roles/tenant claims and keep the `tenants` table authoritative. Do not use development auth or a default tenant in production. Plan identity/user migration explicitly; do not silently migrate password hashes without verification.
7. **AI:** add a Workers AI adapter behind the existing LLM and embedding interfaces. Use Workers AI for both text generation and embeddings in the target design. Remove local PyTorch/Chroma from the request-path production image; run re-indexing in a separate offline job/image. Keep fail-closed behavior and no silent provider fallback.
8. **Sentry:** route Sentry webhooks through a Cloudflare Worker and Queues, with R2 or a direct path for oversized payloads, and keep backend HMAC verification over exact raw bytes. The backend remains the verifier of record and the idempotency authority. Use an internal authentication mechanism between the queue consumer and the backend.

These decisions are proposed. Implementation, security review, migration rehearsal, testing, and cutover approval are still required.

### 2.2 Detailed decisions

#### 2.2.1 Frontend

- Keep the existing Next.js frontend and API contract. Host on Vercel with the production domain, HTTPS, and environment-specific configuration. Use preview deployments for validation, but do not expose production data from previews.
- Verify Vercel Hobby's commercial-use restriction and current limits before selecting it. If commercial use is required and Hobby is not permitted, use a commercial plan or a different free-compatible platform; record the decision and cost constraint.
- Configure allowed origins, callback/logout URLs, and token validation for the chosen identity provider. Do not enable development authentication in production.
- Frontend authentication changes are part of the Auth0 migration, not part of the storage migration. User/tenant mapping and session behavior must be tested end to end.

#### 2.2.2 Backend and runtime

- Run the FastAPI application as a single Render Free web service with a single Uvicorn worker. Do not add replicas or background workers in the pilot; local SQLite/Chroma state cannot be replicated.
- Use a production image without the local PyTorch/sentence-transformers/Chroma stack if Workers AI handles embeddings and inference. Keep a separate indexing/re-indexing image or job for offline embedding work. The current `backend/Dockerfile` includes the ML stack and is therefore not yet compliant with this target.
- Store all persistent state in Neon. Do not rely on Render ephemeral disk. Configure health checks, graceful shutdown, request timeouts, and connection limits appropriate to a single free instance.
- Keep investigations synchronous for the pilot if they fit request/time limits. Measure p95 latency, memory, and provider time. If investigations exceed Render Free or client limits, add an explicit asynchronous job/queue design rather than silently holding a worker or returning an indeterminate result.
- Use Neon's pooled connection string for the application. If using PgBouncer transaction mode, account for prepared statements: either disable client-side prepared statements or use a session-mode pooler for paths that require them. Set conservative `max_connections`, pool sizes, and timeouts.
- Use TLS for all database and provider connections. Manage secrets in the platform secret store or environment files with restricted access. Rotate database, webhook, queue, and identity credentials according to the runbook.

#### 2.2.3 Application database, vectors, and checkpoints

Use one Neon database for the pilot, with separate schemas or table namespaces for application data, vectors, and checkpoints if the chosen packages support schema selection. If `langgraph-checkpoint-postgres` does not support a desired schema, use dedicated databases or explicit table prefixes; record the choice before migration.

**Application schema**

- Port the current application tables and constraints to PostgreSQL. Preserve IDs, foreign keys, uniqueness, check constraints, tenant ownership, and the canonical conflict messages. Do not reuse SQLite-specific `PRAGMA`, trigger, or behavior code unchanged.
- Keep `tenants` as the authoritative tenant registry. Tenant-scoped tables must have `tenant_id` and a foreign key to `tenants` where the current schema requires it. Do not invent a default tenant.
- Migrate legacy rows only with an explicit tenant mapping. Rows without a tenant are quarantined or blocked from migration until an operator assigns a tenant; they must not be silently assigned to a legacy/default tenant.
- Add PostgreSQL migrations after the current version. Use explicit, idempotent, backup-capable migration steps. Validate row counts, checksums, foreign keys, indexes, constraints, and tenant consistency after load.
- The migration role owns schema changes; the application role gets only the DML/privileges it needs. Use least-privilege roles, no superuser for the application, and separate roles for migration/backup if practical.
- For vectors, use pgvector with `vector(384)` for the current model. Store the model ID, revision, dimension, normalization, and model version alongside vectors so mixed-model data is detectable. Use cosine distance and an HNSW index with `vector_cosine_ops` after load; verify ANN versus exact results for representative queries. The current 203-chunk corpus is small, but the schema must support growth.
- Preserve all Chroma metadata. Normalize scalar/filter fields into columns where useful, and use `jsonb` for extra/nested metadata. Keep tenant-scoped IDs deterministic: `<tenant_id>#<local_id>` or an equivalent composite key that cannot be confused across tenants. Reject double-prefixing and cross-tenant ID reuse.
- Rebuild the BM25 index from the authoritative chunk/vector table at startup or in a controlled indexing step. Preserve top-k 20, RRF k=60, and the 2-chunks-per-document window initially. If the in-memory index becomes too large, use a persistent BM25 implementation or PostgreSQL full-text search with parity tests.
- If the embedding model changes, re-embed every chunk and rebuild the vector table/index. Do not mix vector dimensions or models in one indexed column without a separate versioned table. Update all model metadata and retrieval configuration together.

**Checkpoints**

- Use `langgraph-checkpoint-postgres` with the official checkpoint/writes schema. The shared store is intentional for the pilot: one database/schema, tenant-derived thread IDs, and application-level ownership enforcement.
- Make thread IDs tenant-derived and unambiguous, for example a tenant-prefixed namespace. The application should generate or normalize thread IDs for new investigations and reject ambiguous/foreign thread IDs. Every create, read, write, resume, and approval-resume path must resolve ownership through the tenant-scoped `investigations.thread_id` and the authenticated tenant context before touching checkpoints.
- The standard LangGraph checkpoint tables do not inherently carry a `tenant_id` column. Tenant isolation therefore depends on the thread-ID namespace plus the ownership resolver and repository checks. Do not rely on the thread ID alone as authorization. Add defense-in-depth controls such as row-level security only if the package/schema supports it safely; otherwise document the trusted-backend boundary and the application checks.
- Keep the backend as the only writer/checkpoint consumer in the pilot. Do not expose checkpoint tables directly to clients.
- During migration, preserve checkpoint blobs, writes, parent chains, namespaces, IDs, and serialization. Map legacy thread IDs to the new tenant-derived namespace with an explicit mapping table or deterministic transformation. Verify that every migrated thread can be resumed and that parent links resolve within the same thread.
- Quarantine threads with ambiguous ownership, orphaned ownership, invalid owner, or unrecognized schema. Do not guess a tenant. Keep quarantined data in a preserved, access-controlled location until an operator resolves it.

**Backup and recovery**

- Use managed snapshots plus an external logical backup (`pg_dump`/restore) for application, vector, and checkpoint data. Encrypt backups, store them in a separate account/location, and define retention and deletion.
- Neon Free's 1 manual snapshot and 6-hour history are not a complete backup strategy. Schedule external backups with an independent runner. Render Free has no persistent disk and may not provide a suitable cron/job; verify free-tier scheduler availability or use an external scheduled runner such as a public GitHub Actions workflow. Do not assume a paid Render cron is available.
- Rehearse restore on a clean host/database. Measure RPO/RTO and document the procedures for app data, checkpoints, vectors, identity data, and Sentry receipts. A backup that has not been restored is not verified.
- Keep the pre-cutover deployment and data available through the rollback window. Do not decommission the old host or volumes until the new system has passed cutover checks and the rollback window has closed.

### 2.2.4 Auth0 OIDC

- Replace Keycloak with Auth0 for production authentication while keeping the backend's generic JWT verifier. The backend must validate signature via JWKS over HTTPS, issuer, audience, algorithm allowlist, expiration/not-before, and the configured roles/tenant claims. It must then check the `tenants` registry and active status.
- Decide whether Auth0 Organizations or a namespaced custom claim maps to `tenant_id`. If Organizations is used, map the organization ID to the tenant ID and enforce the mapping in the tenant registry. If a custom claim is used, use a namespaced claim path and reject missing/ambiguous values. Do not accept a tenant from the request body or unverified token claims.
- Roles should be provisioned through the application/database or a controlled claim mapping, because Auth0 Free does not provide role management. Do not depend on Auth0 role management for authorization in the pilot.
- Auth0 Free constraints matter: roughly 25,000 MAUs, 5 organizations, 1 custom domain requiring card verification, no role management, 1-day logs, and no SLA. If tenant count exceeds 5 organizations, Auth0 Free is insufficient for an organization-per-tenant model. If a custom domain is required, credit-card verification conflicts with the no-credit-card goal; a default Auth0 domain may be acceptable if policy and DNS/cert requirements allow. Re-check current terms.
- Identity migration is a separate workstream: migrate or recreate users, map users to tenants/roles, preserve audit history where possible, and plan password resets if password-hash migration is unsupported or unverified. Do not silently migrate credentials without a tested import/verification path. Communicate user impacts and support steps.
- Frontend changes must include the Auth0 SDK/flow, PKCE, redirect/callback/logout URLs, allowed origins, token storage/refresh strategy, logout/revocation behavior, and error states. Test login, token refresh, logout, expired tokens, wrong audience/issuer, revoked users, and tenant mismatch.
- Keep development authentication disabled and loopback-only. Production startup must fail closed when issuer/audience/JWKS/tenant claim configuration is missing or invalid. Never introduce a default tenant or a bypass for convenience.

### 2.2.5 Workers AI

- Add a Workers AI adapter behind the existing LLM provider and embedding interfaces. The target uses Workers AI for text generation and embeddings, with pinned model IDs, dimensions, and revisions. Do not couple retrieval or application logic directly to a provider SDK.
- Candidate embedding model: `@cf/baai/bge-small-en-v1.5` at 384 dimensions, but verify exact availability, runtime behavior, normalization, and quota semantics. The current local model is `sentence-transformers/all-MiniLM-L6-v2` at 384 dimensions; if the Workers AI model differs, re-embed all chunks and rebuild indexes.
- Use Workers AI for inference in the target design. If the daily neuron/embedding/text-generation budget is insufficient for expected investigations, the pilot must reduce scope/model/usage or move to a paid tier. Do not silently fall back to a different provider or degrade to deterministic reports. The current `OPSPILOT_AI_MODE` has no third fallback; preserve fail-closed behavior.
- Remove the local ML stack from the request-path production image. Run re-indexing and embedding backfills in a separate offline job/image with appropriate memory/CPU and provider quotas. The current backend image includes PyTorch/Chroma and is not yet compliant.
- Workers AI calls introduce network latency and a new data-flow boundary. Document data handling, retention, subprocessors, and any residency/terms constraints. Ensure prompts/contexts are tenant-scoped and never cross tenants. Monitor quota consumption, error rates, latency, and failure behavior; alert before exhaustion where possible.
- Estimate daily usage from a pilot: requests per investigation, chunks per retrieval/reindex, tokens per generation, and embeddings per index operation. The 10,000-neurons/day limit is the primary capacity risk; 3,000 embeddings/min and 300 text-generation/min are burst limits. Actual neuron costs depend on model/input/output and must be measured.

### 2.2.6 Sentry ingestion through Cloudflare

- Use a Cloudflare Worker as the Sentry webhook endpoint and Cloudflare Queues for asynchronous ingestion. The Worker receives the raw request, preserves the exact body and required headers, and forwards them to the queue or another durable path. It must not parse/re-serialize JSON before signature verification, because that would change the bytes.
- Enforce a conservative body-size gate at the Worker. Queues Free messages are limited to 128 KB, and serialization/base64 overhead counts. If a payload fits only with a small margin, treat it as oversized. For oversized payloads, use R2/object storage for the raw body and enqueue a small reference, or use a direct Worker-to-backend path with the same durability/idempotency guarantees. Verify R2 Free quotas and lifecycle rules if used.
- The queue consumer must authenticate to the backend with a separate internal token/signed request. The Sentry HMAC proves the webhook origin; it does not prove that the queue caller is trusted. Do not rely on network position alone.
- The backend remains verifier of record: re-verify the Sentry signature over the exact raw bytes, validate the timestamp/resource/action/installation, resolve the tenant from trusted server configuration, and perform the same validation as the direct path. A Worker-only verification is not sufficient.
- Use at-least-once semantics. The backend deduplicates by `Request-ID` and by external installation/issue/event identity. Persist receipts in the same logical transaction as incident creation where possible. Handle duplicates after a successful response lost in transit and after queue retries. Return 202/200 appropriately and keep retries bounded.
- Do not run LLM/graph work during ingestion. The queue consumer should only enqueue/accept and create the tenant-owned incident/receipt. Optional Sentry enrichment remains a separate read-only step when an investigation starts.
- Do not store the full Sentry payload indefinitely. Store only sanitized metadata and a bounded exception summary, as the current receiver does. If R2 is used for oversized raw bodies, encrypt, restrict access, and apply a short lifecycle/TTL rule. Monitor queue depth, retries, failures, age, and the 24-hour Free retention limit.
- Cloudflare Free limits: Workers 100,000 requests/day, 10 ms CPU, 128 MB memory, 50 subrequests; Queues 10,000 queues, 128 KB messages, 100 retries, 15-minute consumer, 24-hour retention on Free. The Worker's CPU limit applies to Worker code, not necessarily AI inference, but large parsing/forwarding paths must still fit. Keep the ingestion path small and measure it.

### 2.2.7 Checkpoint isolation decision

Use a shared Postgres checkpoint store with tenant-derived thread IDs and enforced ownership for the pilot. This avoids creating a database/schema per tenant, which would multiply Neon project/branch/storage/operational overhead and complicate backups.

Rejected for the pilot:

- Database-per-tenant or schema-per-tenant as the primary isolation model: better physical isolation, but higher operational and cost complexity, and not necessary for a single trusted backend with tenant-scoped application tables.
- Relying only on the thread ID or only on application queries: insufficient; use both a namespace and an ownership lookup, and treat uncertainty as failure.
- Direct client access to checkpoint tables: rejected; only the backend should access them.

If the threat model later includes a compromised backend or untrusted direct database access, revisit database/schema-per-tenant, row-level security, and separate credentials. Document that the ADR's trust boundary is the trusted backend process.

## 3. Migration sequence and cutover

The pilot should use a short maintenance window and stop writers. Dual-write/zero-downtime migration is deferred unless the measured downtime or consistency requirements demand it. Any dual-write design must preserve ordering, idempotency, and rollback.

| Phase | Actions | Exit criteria / rollback |
|---|---|---|
| 0. Freeze and inventory | Stop writes; snapshot app SQLite, shared checkpoints, every per-tenant checkpoint file, Chroma, and any relevant identity/data exports. Record schema versions, row counts, hashes, tenant map, thread ownership, vector model/dimension, and Chroma metadata. Identify legacy rows without tenants and ambiguous/orphan threads. | Complete inventory and verified backups. Rollback: restore snapshots and stop migration. |
| 1. Provision target | Create Neon project/database/roles, enable pgvector, create schemas/tables/migrations, configure TLS/pooler/secrets, and run migrations on an empty target. | Target schema validates; app can start in test mode against target. Rollback: drop/disable target; old system remains. |
| 2. Migrate application data | Export/transform/load app tables; preserve IDs/FKs/uniques/constraints/tenant ownership; validate counts/checksums and canonical errors; run application tests against PostgreSQL in staging. | Row/checksum/FK/tenant validation passes; no unmapped legacy rows; rollback: restore pre-cutover snapshot or keep old system. |
| 3. Migrate checkpoints | Migrate shared SQLite checkpoints and every per-tenant SQLite file to `langgraph-checkpoint-postgres`; map thread IDs; preserve blobs/writes/parents/namespaces; quarantine ambiguous/orphan/invalid-owner/unrecognized-schema threads; update application wiring. | Sample and full resume/verification pass; hashes/parents/IDs preserved; quarantined threads listed; rollback: keep old checkpoint files/read-only and switch back. |
| 4. Migrate vectors | Export Chroma; create pgvector table; insert existing vectors if model/revision/dimension match, otherwise re-embed; preserve metadata/IDs; build HNSW index; rebuild BM25; run retrieval parity and sample investigations. | Counts/dimensions/normalization/model metadata match; top-k/order/score tolerance passes for fixed corpus; no cross-tenant leakage; rollback: keep Chroma/read-only and switch back. |
| 5. Deploy and cut over | Deploy new backend with Neon/Workers AI/Auth0/Cloudflare Sentry; disable old writes; run smoke tests (login, tenant access, incident create/list, investigation start/resume, retrieval, Sentry webhook, queue duplicate/retry); monitor. | All smoke/parity/security checks pass; dashboards/alerts active; rollback window documented. Rollback: switch DNS/feature flag to old deployment if still available, or restore snapshot and replay/accept downtime. |
| 6. Stabilize and clean up | Monitor quotas, errors, latency, backups, restores, and quota exhaustion for the rollback window. Resolve quarantined items. Document runbooks. Then decommission old host/volumes only after confidence. | Backup/restore and rollback drills complete; old data retained per policy; decommission approved. |

Migration A (application), B (checkpoints), and C (vectors) should be gated separately. A failure in checkpoint or vector migration must not block an application-data restore, but the cutover should not proceed until the affected subsystem is verified or explicitly disabled with a safe degraded mode.

## 4. Security, reliability, and data-loss risks

- **Tenant isolation:** JWT claims are untrusted until signature/issuer/audience/expiry validation; the `tenants` table remains authoritative. Every checkpoint/vector/app access must use the authenticated tenant and an ownership lookup. Thread IDs are not authorization. Test cross-tenant access for incidents, investigations, approvals, evidence, checkpoints, vectors, and Sentry receipts.
- **Identity:** Auth0 Free limits (MAU, organizations, custom domain/card, role management, logs, no SLA) can block login, tenant onboarding, audit, or availability. Default domain may be required; plan user migration/reset and support. Do not enable development auth in production.
- **Sentry/queue:** at-least-once delivery, retries, duplicates, 128 KB message limits, 24-hour retention, and oversized payloads. The backend must re-verify raw-byte HMAC and deduplicate. Queue-to-backend needs internal authentication. Oversized payloads need R2/direct design and lifecycle/security controls.
- **Database:** Neon Free storage/egress/CU limits, autosuspend cold starts, connection pooling/prepared statements, backup limitations, and restore errors. Use least-privilege roles, TLS, parameterized queries, and least data in logs. Do not log secrets, signatures, full Sentry payloads, or sensitive prompt/context data.
- **AI/quota:** Workers AI daily neurons/embeddings/requests can be exhausted. Fail closed, alert, and document degraded behavior. Model changes require re-embedding. Workers AI data handling and provider terms must be reviewed. The free backend's 512 MB/0.1 CPU limits and spin-down behavior require a request-path image without local ML.
- **Availability:** Render Free spin-down/ephemeral disk, Neon autosuscent, Auth0/Workers/Cloudflare free-tier no-SLA, and single-worker limits create outage/cold-start risk. Long investigations may exceed request/job limits. Document degraded modes; do not silently return indeterminate or fabricated results.
- **Data loss:** Free tiers may have limited snapshots/history/retention. External encrypted backups and restore drills are required. Pre-cutover data must remain available through rollback. Quarantined/ambiguous data must not be silently discarded. The old host/volumes must not be decommissioned until rollback confidence is established.
- **Secrets/transport:** database, Auth0, Workers AI, Sentry webhook, queue, and backup secrets must be stored securely and rotated. Use TLS everywhere. Do not commit secrets. Separate environment secrets and least-privilege credentials.

## 5. Test requirements

- **Migration:** dry-run and execute idempotency; schema/version validation; row counts/checksums; FKs/constraints/indexes/triggers where applicable; canonical conflict messages; tenant mapping; legacy no-tenant quarantine; re-run safety; rollback/restore.
- **Checkpoints:** migrate shared and per-tenant SQLite sources; thread-ID mapping; parent/write/blob preservation; hash verification; resume every sample and, where feasible, every non-empty thread; ambiguous/orphan/invalid-owner quarantine; no cross-tenant resume; approval-resume path.
- **Vectors:** Chroma-to-pgvector export/import; model/revision/dimension consistency; normalization; metadata fidelity; deterministic IDs/no double-prefixing; cross-tenant isolation; HNSW versus exact search; BM25 rebuild; top-k/order/score parity; re-embedding on model change.
- **Retrieval:** fixed-corpus parity between Chroma and pgvector; filters/applicability; top-k 20; RRF k=60; 2 chunks/document; empty/unknown tenant; no leakage; latency/memory.
- **Authentication:** Auth0/Keycloak migration login, token validation, refresh/logout, wrong issuer/audience/algorithm, expired/revoked tokens, tenant mismatch, missing tenant claim, dev-auth disabled in production, no default tenant.
- **Sentry:** raw-byte HMAC, timestamp/resource/action/installation validation, body-size limit, duplicate Request-ID, duplicate identity with new Request-ID, queue retry/ack, oversized payload path, internal queue authentication, sanitized logging, no full-payload retention, 24-hour retention behavior.
- **Security:** least-privilege DB roles, TLS, secret handling, CORS/origins, rate/abuse limits, error sanitization, dependency/vulnerability scanning, tenant-boundary tests.
- **Resilience/load:** single-worker memory/CPU, request timeouts, cold start/autosuspend, queue depth/retries, provider quota failure, backup/restore on clean host, rollback drill, and a measured pilot with representative investigation/retrieval/Sentry volumes.

## 6. Acceptance criteria for this ADR and its implementation

- The ADR records confirmed repository facts with file/line references and distinguishes them from recommendations and unverified production assumptions.
- The proposed decisions are explicit, reversible where practical, and include alternatives considered.
- Migration A/B/C plans cover source/target, ownership/mapping, idempotency, quarantine, verification, rollback, and data-loss risk.
- Security review covers tenant isolation, JWT/OIDC, Sentry raw-byte verification, queue internal authentication, database roles, secrets, TLS, logging, and backup encryption.
- Test requirements include migration, checkpoint resume, vector/retrieval parity, auth, Sentry/queue, security, restore/rollback, and representative load/quota tests.
- Free-tier quota/memory risks are documented with measured or estimated usage, guardrails, fail-closed behavior, and a plan if limits are exceeded.
- Cutover requires verified backups, clean migration dry-run, successful parity/resume tests, successful auth/Sentry end-to-end tests, a tested rollback path, monitoring/runbooks, and explicit approval.
- The ADR must not state that the architecture is production-ready, deployed, or approved unless that status is separately verified and recorded.

## 7. Open questions

1. Is OpsPilot commercial use? If so, is Vercel Hobby permitted, or is a paid/commercial plan or different platform required?
2. What is the expected tenant count and MAU? Does Auth0 Free's 5-organization limit fit, or is an organization-per-tenant model infeasible?
3. Should Auth0 use Organizations or a namespaced custom claim for `tenant_id`? What exact claim paths and role mappings are required?
4. Can Auth0 password hashes be imported/verified safely, or is a user reset/communication plan required?
5. Is a custom Auth0 domain required? If yes, credit-card verification conflicts with the no-credit-card goal; is the default domain acceptable?
6. Which Workers AI models and dimensions should be used, and what are the measured neuron/request costs per investigation and re-index? Does the 10,000-neurons/day budget fit the pilot?
7. Does `langgraph-checkpoint-postgres` support the desired schema/isolation model, and can thread IDs be tenant-prefixed without incompatible legacy IDs? What mapping/verification is required?
8. Is shared checkpoint storage plus application-level ownership sufficient for the threat model, or is database/schema-per-tenant or RLS required later?
9. What are the actual Sentry payload sizes and attachment behavior? Is 128 KB plus serialization overhead enough, or is R2/direct routing required?
10. What free-tier backup scheduler is available, and what RPO/RTO can be met? Is an external GitHub Actions or other runner acceptable?
11. Can synchronous investigations meet Render Free/client time limits, or is an asynchronous job/queue required?
12. What are the current production row counts, Chroma counts, checkpoint thread counts, vector dimensions, and provider quotas? The local audit files are not production proof.
13. What are the current Vercel, Render, Neon, Cloudflare, and Auth0 terms/quotas, and do they allow the intended commercial/non-commercial use?
14. What is the approved downtime window and rollback window, and who can approve cutover/decommission?

## 8. Consequences

**Positive:** managed durable state removes local SQLite/Chroma single-host dependencies; Neon/pgvector centralizes data and enables SQL/tenant constraints; official LangGraph Postgres support simplifies checkpoint durability; Workers AI removes the local ML memory/CPU constraint from the request path; Auth0 provides a managed OIDC identity; Cloudflare Queues provides durable ingestion buffering and retry.

**Negative/risks:** free-tier quotas and no-SLA/limited backup history create availability and data-loss risk; cross-service consistency and queue idempotency add complexity; Auth0/Workers AI/Cloudflare terms and limits need verification; Auth0 user/role migration and Workers AI quota modeling are unresolved; the current backend image, Compose/Keycloak setup, Render showcase-only configuration, and direct Sentry path are not yet aligned; implementation requires code/build/config changes and a cutover plan.

**Operational:** the pilot remains a single-worker, single-region deployment with cold starts and limited scaling. The old OCI Compose deployment and data should remain available as a rollback reference until the rollback window closes. No commit, push, deployment, database change, or package installation is implied by this ADR.

## 9. References

- `backend/app/storage/migrations.py`, `backend/app/storage/migration_constants.py`
- `backend/app/incidents/database.py`, `backend/app/incidents/persistence.py`, `backend/app/incidents/service.py`
- `backend/app/agent/checkpointer.py`, `backend/app/agent/tenant_checkpoints.py`, `backend/app/agent/tenant_graph.py`, `backend/app/agent/thread_ownership.py`
- `backend/app/orchestration/service.py`
- `scripts/checkpoint_migration.py`
- `backend/app/vectorstore/chroma_store.py`, `backend/app/embeddings/model.py`, `backend/app/tenant_namespace.py`
- `backend/app/retrieval/semantic_search.py`, `hybrid_search.py`, `bm25_search.py`
- `backend/app/ai/config.py`, `runtime.py`, `backend/app/llm/config.py`
- `backend/app/auth/config.py`, `jwt.py`, `models.py`, `backend/app/tenant_registry.py`
- `backend/app/integrations/sentry/service.py`, `client.py`, `config.py`
- `compose.production.yaml`, `backend/Dockerfile`, `render.yaml`, `showcase-api/README.md`
- `docs/backup-operations.md`, `docs/tenant-database-migration.md`, `docs/checkpoint-isolation.md`
- `tests/test_checkpoint_migration.py`, `tests/test_tenant_checkpoint_factory.py`, `tests/test_tenant_database_migration.py`
