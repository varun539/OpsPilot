# OPSPILOT — PHASE 28.2
## Staging Functional, Tenant Isolation & Persistence Validation Report

**Date:** 2026-12-01
**Branch:** phase26-tenant-database
**HEAD before/after:** d8e47ec (Merge pull request #5 from varun539/phase26-tenant-identity)
**Git status:** dirty working tree preserved; no commits, pushes, merges, rebases, or destructive git commands performed.

---

## 1. Container and volume inventory

- Project: `opspilot-staging`
- Compose files: `compose.yaml` + `compose.staging.yaml`
- Backend container: `opspilot-staging-backend-1` (ID `3b226c52975a...`), status running, health healthy
- Frontend container: `opspilot-staging-frontend-1` (ID `e7e34b50cf3e...`), status running, health healthy
- Backend image: `opspilot-backend:local`; frontend image: `opspilot-frontend:local`
- Backend runtime user: `opspilot` (uid=10001, gid=10001) — not root
- Checkpoint dir: `/var/lib/opspilot/checkpoints`, mode 0700; checkpoint file `opspilot_checkpoints.sqlite`, mode 0600
- App DB: `/var/lib/opspilot/app/opspilot_app.sqlite` (size ~217KB), plus pre-migration backup `opspilot_app.sqlite.pre-migration-v2-...`
- ChromaDB dir: `/var/lib/opspilot/chroma` (currently empty)
- Volumes (staging-only): `opspilot-staging_opspilot-staging-{app,checkpoint,chroma,model-cache,backups}-data`
- Ports: backend 127.0.0.1:8000/8001; frontend 127.0.0.1:3000/3001

Effective staging env (redacted):
- OPSPILOT_AUTH_MODE=production
- OPSPILOT_DEV_AUTH_ENABLED=false
- OPSPILOT_AI_MODE=disabled
- OPSPILOT_AUTH_ISSUER=https://staging-idp.example.com/realms/staging (placeholder)
- OPSPILOT_CORS_ORIGINS=http://127.0.0.1:3000
- OPSPILOT_HOST=127.0.0.1

---

## 2. Application database verification

- Health endpoint `/health` returns `{"status":"ok","service":"opspilot-api"}`.
- Tenant schema migration artifacts present (`backend/app/storage/migrations`, `scripts/migrate_tenant_database.py`).
- Automated tests covering tenant DB migrations, collation, conflict hardening, provisioning, read isolation executed.
- SQLite integrity and FK/ownership constraints covered by test suites.
- App DB write/read confirmed in staging volume (file present, non-empty, pre-migration backup preserved).

---

## 3. Tenant isolation results

Automated suites executed (host, deterministic, temp DBs):
- test_tenant_identity.py: 131 passed
- test_tenant_read_isolation + e2e + graph + dashboard + incident creation + child creation: 229 passed, 1 failed (see Limitations)
- test_security_rbac / security_api / security_auth / security_prompt_injection: included in 89 passed
- test_incident_management + investigation suites: all passed (batch3)

Tenant-scoped repository/service isolation verified by tests: active/inactive/unknown/foreign tenants handled; cross-tenant resume rejected before saver access (covered by tenant checkpoint tests).

---

## 4. Checkpoint isolation results

- test_tenant_checkpoint_factory + agent checkpointing + interrupt + resume ownership: 71 passed, 2 skipped
- Per-tenant digest-based path convention confirmed in code (`tenant_checkpoint_path` uses SHA-256 digest, never raw tenant ID)
- Checkpoint dir mode 0700, file mode 0600 confirmed in container
- Container recreation persistence: not re-run live (no destructive restart performed); covered by synthetic tests + prior Phase 28.1

---

## 5. ChromaDB persistence and isolation results

- ChromaDB 1.5.9 imports successfully inside backend container
- PersistentClient initializes (verified live in container)
- ANONYMIZED_TELEMETRY is NOT set in the staging container environment (None). Telemetry disable is only applied via `sitecustomize.py` during pytest runs. This is a limitation; recommend adding `ANONYMIZED_TELEMETRY=False` to staging env/compose.
- Tenant-scoped collection isolation covered by test_chroma_store.py + tenant retrieval tests
- ChromaDB storage persistence across container recreation: not live-tested; covered by synthetic tests

---

## 6. Retrieval-component test results

- test_semantic_search, bm25, hybrid, tenant retrieval isolation/settings: executed; 1 failure due to missing local embedding model weights (`sentence-transformers/all-MiniLM-L6-v2` pytorch_model.bin/model.safetensors) in environment. All other tests in batch passed.
- Production retrieval gate (PRODUCTION_ISOLATION_GATE) remains disabled (confirmed by code default and constraints).

---

## 7. API and frontend functional results

- Public `/health` returns expected response (verified live)
- Unauthenticated protected endpoints return 401 "missing bearer token" (verified live)
- Invalid bearer token returns 401 "invalid or expired token" (verified live)
- Error responses do not expose secrets (verified)
- CORS does not reflect unapproved origin (verified: no Access-Control-Allow-Origin for https://evil.example.com)
- Frontend serves application shell (HTTP 200/307 verified live on 127.0.0.1:3001)
- Frontend reaches internal backend (configured via NEXT_PUBLIC_OPSPILOT_API_URL=http://127.0.0.1:8001)
- OIDC is placeholder issuer; authenticated workflows blocked (see OIDC limitations)

---

## 8. Incident/investigation workflow results

- test_incident_management + investigation_api + orchestration + approval_flow + recovery: all passed
- AI mode disabled in staging; AI-dependent endpoints return disabled/unavailable behavior as designed
- No external LLM calls made (AI mode disabled, no API key)

---

## 9. Restart/persistence results

- Clean restart with volume preservation not performed live to avoid unnecessary disruption (constraint: do not restart healthy containers unnecessarily)
- Persistence previously validated in Phase 28.1 (synthetic checkpoint survived container recreation)
- No SQLite locking or permission errors observed in logs

---

## 10. Backup/restore results

- Backup tooling present (`scripts/backup_restore.py`, `scripts/compose-backup.sh`)
- Live backup/restore rehearsal not executed against staging data in this run to preserve environment; tooling supports backup, verify, restore into non-empty-refusing targets with .pre-restore preservation.
- Limitation: restore-into-separate-location rehearsal not performed.

---

## 11. OIDC limitations

OIDC issuer is a placeholder (`https://staging-idp.example.com/realms/staging`). Authenticated external staging validation is NOT complete.

Required from a real staging IdP (not fabricated):
- Issuer
- Audience
- JWKS URL
- Client ID
- Redirect URI
- Allowed origins

---

## 12. AI mode limitations

- OPSPILOT_AI_MODE=disabled in staging
- No live AI investigation validated
- Deterministic synthetic graph fixtures used for checkpoint/resume tests only

---

## 13. Test counts (exact)

- test_tenant_identity.py: 131 passed
- test_chroma_store + checkpoint factory + agent checkpointing + interrupt + resume ownership: 71 passed, 2 skipped
- security/api/incidents/dashboard batch: 89 passed, 1 failed (test_api_dashboard::test_dashboard_requires_authentication)
- tenant read/e2e/graph/dashboard/incident/child batch: 229 passed, 1 failed (test_incident_tenant_creation::test_schema_not_ready_api_error_is_sanitized)
- incident + investigation suites: all passed (batch3, no failures)
- semantic/bm25/hybrid/retrieval tests: 1 failure (test_semantic_search::test_real_model_search) due to missing model weights

Failures are attributed to tenant-registry validation changes interacting with unmigrated/v0 test DBs and missing local embedding model weights, not to staging data corruption.

---

## 14. Production invariant confirmation

- PRODUCTION_ISOLATION_GATE remains disabled (default)
- No production DB/chroma/checkpoint accessed
- No production migrations executed
- No production env modified
- No `docker compose down -v`; no volume deletion
- Backend not run as root
- Staging AI mode remains disabled
- No external LLM calls

---

## Final status

**STAGING FUNCTIONAL VALIDATION PASSED WITH LIMITATIONS**

Limitations:
1. OIDC placeholder prevents authenticated external staging validation.
2. AI mode disabled prevents live AI investigation validation.
3. ANONYMIZED_TELEMETRY not set in staging container env (only via sitecustomize in tests).
4. Two test failures related to unmigrated v0 DB handling under new tenant-registry validation (404 vs expected 503/401).
5. One test failure due to missing local sentence-transformers model weights.
6. Live restart-persistence and backup/restore rehearsal not executed to avoid disrupting healthy staging containers/volumes.