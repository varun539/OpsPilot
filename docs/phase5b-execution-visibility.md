# Phase 5B — Investigation Execution Visibility

**Branch:** `phase/5a-live-ai-proof`  
**Starting commit:** `7025e4f5601c850e3a6ac0dc8c95fa5e96b18f63`  
**Date:** 2026-12-12  
**Status:** Implemented, independently reviewed, remediated in Phase 5B.1 and locally verified. Nothing was committed, pushed, merged or deployed.

## 1. Existing architecture inspected

Backend:

- `backend/app/agent/` — LangGraph state, nodes, planner, tenant graph manager and checkpointing.
- `backend/app/orchestration/service.py` — start, interrupt, approval, resume and application persistence.
- `backend/app/incidents/` — SQLite schema, repository, service, tenant ownership and incident audit events.
- `backend/app/retrieval/`, `backend/app/rag/`, `backend/app/llm/` — real retrieval, report generation and provider results.
- `backend/app/api/routes/investigations.py` — tenant-scoped read endpoints.
- `backend/app/storage/migrations.py` — v1/v2 tenant migration and schema verification.

Frontend:

- Investigation detail route, report/evidence components, API client and generated OpenAPI types.
- Existing loading, empty and error states, design system and approval controls.
- Existing Playwright full-stack harness with deterministic providers.

The existing investigation row persisted status, report, thread ID, workflow status, planner status, evidence and approvals. The graph state also held real stage outputs that were not durable after the process ended. `incident_events` is an incident-level business lifecycle audit; it is not an execution-stage ledger. A dedicated append-only table was therefore added rather than overloading it.

## 2. Event persistence design

New table: `investigation_execution_events`.

| Column | Meaning |
| --- | --- |
| `id` | Unique event ID |
| `investigation_id` | Parent investigation |
| `incident_id` | Parent incident, checked against the investigation |
| `tenant_id` | Verified tenant owner |
| `sequence` | Monotonic per investigation, allocated inside a write transaction |
| `event_type` | Finite stage event name |
| `stage` | Lifecycle stage identifier |
| `status` | `completed`, `running`, `awaiting_approval`, `failed`, `skipped` or `resuming` |
| `occurred_at` | UTC timestamp recorded by the backend |
| `duration_ms` | Only when actually measured |
| `summary` | Short factual stage summary |
| `metadata` | Bounded, redacted structured facts |
| `evidence_ids` | Related chunk identifiers where useful |
| `dedupe_key` | Optional idempotency key, unique per investigation |

Additive creation uses `CREATE TABLE IF NOT EXISTS` in `ApplicationDatabase.initialize()`, which runs before tenant-scoped service use. It does not alter or rebuild existing tables. The versioned tenant migration checksum was intentionally not changed. Existing investigation, evidence, approval and audit rows are untouched.

Duplicate observations use a `dedupe_key`. The repository returns the existing event instead of appending a second success record. Graph-stage dedupe keys are scoped to a stable execution-attempt identifier, persisted as `investigations.execution_attempt_id`:

- the start invocation gets a new attempt id;
- the first authorized approval resume reuses the start attempt, so replaying the human-review interruption is still idempotent;
- a genuine retry after `resume_failed` gets a new attempt id, so a failed stage and its successful retry remain two factual observations;
- the human-review interruption itself uses a global dedupe key because it is one logical review for the investigation, not a per-attempt stage observation.

The repository also enforces a finite event-type vocabulary. The application database and LangGraph checkpoint database remain separate. There is no cross-database transaction and none is claimed.

## 3. Backend instrumentation

A per-invocation `event_recorder` travels through `InvestigationContext`; it is never stored in checkpointed graph state and cannot cross tenants or concurrent runs.

Graph nodes persist:

- request validation and available input categories;
- actual incident classification;
- actual tenant-scoped retrieval count, document/chunk IDs, titles, ranks and scores, plus retrieval duration (no source filesystem path);
- the structured model planner result: selected tools, tool count, planner-used/fallback state, provider/model/usage when returned, rationale and missing information;
- one event per diagnostic tool with actual execution status, `result_status`, finding count and measured duration; `completed` means the tool ran, not that a diagnosis was positive;
- correlation completion, skip or failure;
- RAG generation status, provider/model, usage, citation count/validity and measured duration;
- report schema and citation validation result.

Orchestration persists:

- investigation received;
- human-review interruption from the graph;
- a separate approval-pending event after the approval row exists, carrying the actual approval ID;
- authorized approval/rejection decision, approver and reason;
- checkpoint resume start, success or failure;
- final workflow completion or failure.

Tool results, reports, evidence and approval records continue to come from their existing persisted tables. Events reference those facts rather than duplicating full payloads.

## 4. API

`GET /api/v1/investigations/{investigation_id}/timeline?limit=500`

- Requires the existing authenticated viewer dependency.
- Resolves the tenant from the verified request context only.
- Checks that the investigation, incident and events share one tenant.
- Returns strictly typed `InvestigationExecutionEvent` objects ordered by sequence.
- Limit is bounded to 1–1000; no checkpoint or cross-tenant data is exposed.
- Unknown and foreign IDs both return the existing not-found response.
- OpenAPI types were regenerated with `npm run api:types`; generated types were not hand-edited.

## 5. Frontend

The existing investigation detail page now has an **Execution timeline** tab alongside Report and Evidence.

Components:

- `frontend/src/components/investigations/execution-timeline.tsx`
- Updated detail page: `frontend/src/app/(dashboard)/investigations/[investigationId]/page.tsx`
- API client: `getInvestigationTimeline()` in `frontend/src/lib/api/investigations.ts`

The tab shows:

- a chronological stage timeline with factual status, timestamp, measured duration, summary and sanitized error code;
- model planner output, selected tools, provider/model and missing information, labelled model-generated or deterministic fallback;
- actual retrieved documents/chunks with positions and ranks;
- diagnostic tools with execution status, actual result status, finding count and matching persisted evidence count;
- the persisted report, generation status, validated supporting citations and separate source/provenance references;
- approval status, approver, decision time, recorded decision and resume result;
- provider/model, metered call count, prompt/completion/total tokens, execution time, retrieval time and report generation time.

Missing metrics render as **Not returned** or **Not measured**. The page does not poll aggressively, does not claim streaming, and does not display invented progress or timestamps. An investigation with no persisted events shows an explicit empty state. A persistent notice states that timeline history is best-effort and may contain gaps because timeline storage is not transactionally atomic with checkpoint storage.

## 6. Security and tenant isolation

- `PRODUCTION_ISOLATION_GATE`, retrieval readiness, authentication, RBAC, approval authorization and request validation were not weakened.
- Every event read and write requires a validated tenant context.
- Event creation verifies the investigation belongs to the tenant and incident before insert.
- Event reads join event → investigation → incident with tenant equality on every join.
- Metadata is bounded (20 items per container, 500 characters per string, 8 KB serialized), control characters are removed, and sensitive keys such as `token`, `access_token`, `refresh_token`, `api_key`, `authorization`, cookies, connection strings, DSNs and prompts are redacted.
- The exact numeric usage fields `prompt_tokens`, `completion_tokens` and `total_tokens` are allowlisted. They survive only when their values are non-negative integers; strings, booleans, floats and negative values are discarded as missing.
- Event persistence failures are best-effort and are logged with only the stable event type and exception class, never exception text, metadata, prompts, credentials or tracebacks.
- Events never persist provider headers, credentials, full system prompts, raw exceptions, connection strings or internal filesystem paths.
- Planner rationale is structured model output, not hidden chain-of-thought.
- Approval remains separate from incident resolution; the incident stays `investigating` with `resolved_at=null`.

## 7. Tests and exact results

Phase 5B full-suite baseline, provider keys unset (reported before the 5B.1 fixes; not rerun as part of this focused remediation):

```text
1978 passed, 50 skipped, 21 warnings in 206.04s
```

Phase 5B.1 focused timeline tests:

```text
tests/test_investigation_timeline.py  18 passed
```

They cover ordered stage persistence, real planner/retrieval metadata, tool events, report/validation events, approval and resume events, rejection without incident resolution, failed retrieval, attempt-scoped dedupe, replay suppression, failed-stage retry visibility, diagnostic retry visibility, retry attempt IDs, usage allowlisting and credential redaction, best-effort failure logging, tenant-scoped API reads including a foreign-tenant 404, event-type validation, additive table compatibility, persistence across a service reopen, and timeline API ordering.

Combined focused backend run (timeline plus orchestration, approval, API and recovery):

```text
tests/test_investigation_timeline.py
tests/test_investigation_orchestration.py
tests/test_investigation_approval_flow.py
tests/test_investigation_api.py
tests/test_investigation_recovery.py
55 passed
```

Frontend:

```text
npm run typecheck   passed
npm run lint        passed
npm run api:check   passed ("Generated API types match the FastAPI OpenAPI schema.")
npm run test        13 files, 55 tests passed
```

The timeline component tests cover real event fixtures, planner/tool/retrieval/report/approval panels, validated supporting citations versus source provenance, diagnostic result status, metrics, best-effort disclosure, failed stages, missing measurements, awaiting approval and the empty state.

Playwright, isolated API port `8010`, deterministic providers (no external AI calls):

```text
e2e/full-investigation-flow.spec.ts   1 passed (Phase 5B.1 rerun)
e2e/investigations.spec.ts            3 passed (Phase 5B baseline)
e2e/restart-recovery.spec.ts          1 passed (Phase 5B baseline)
```

The full-flow browser test verifies the persisted timeline API contains validation, classification, retrieval, planning, diagnostics, report and human-review stages, renders the same data in the browser, then confirms the timeline still shows the completed resume after a full page reload. The unconfigured-frontend project was not run because a pre-existing preview server already occupied port 3001.

## 8. Routes and screens

- `/investigations/{investigationId}` → **Execution timeline** tab.
- `GET /api/v1/investigations/{investigationId}/timeline` → persisted event list.

## 9. Remaining limitations

- Execution is synchronous; the timeline appears after backend persistence and is refreshed on demand. No WebSocket, SSE, Redis or background worker was added.
- Pre-existing investigations have no backfilled events. The UI shows the explicit empty state instead of inventing history.
- Per-stage durations are measured in the graph process. Provider token usage is shown only when the provider actually returns it.
- Application event writes are intentionally best-effort: a timeline persistence failure cannot change investigation behavior. A warning containing only the event type and exception class is emitted, but no durable per-investigation completeness flag is available. Missing events can therefore create gaps, and the UI displays a static best-effort notice rather than claiming every stage was recorded.
- Timeline persistence is not transactionally atomic with the LangGraph checkpoint database.
- The event table uses additive schema initialization rather than a new versioned migration; it is not represented in `schema_migrations`. The investigation `execution_attempt_id` column is likewise added by additive initialization.
- No retention/cleanup policy was added for execution events.
- Provider token usage is shown only when the provider returns it and the values pass non-negative-integer validation.
- The E2E harness needed test-only drift repairs: it now provisions the temporary tenant schema, passes the test tenant to development auth, and accepts the tenant keyword in its fake retrieval engine.
