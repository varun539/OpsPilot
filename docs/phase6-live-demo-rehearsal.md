# Phase 6 — Full-Stack Live AI Demo Rehearsal

**Repository:** `/workspaces/OpsPilot`
**Branch:** `phase/6-live-demo` (created locally from
`origin/phase/5a-live-ai-proof` at `1ff89d3`; not committed or pushed — see §12)
**Date:** 2026-12-12
**Status:** **PASSED** — a genuine investigation ran end-to-end through the
actual dashboard: incident created in the UI, real Gemini planner and report
calls, real tenant-scoped hybrid retrieval over a temporary ChromaDB
collection, real diagnostic tools, citation validation, persisted execution
timeline rendered in the browser, UI approval, checkpoint-based resume to
completion, incident left unresolved (`investigating`, `resolved_at=null`).

> The scenario is a controlled synthetic demonstration inspired by
> DataAgent-X. It is not a claim that this exact outage occurred in
> production. No real customer data, production logs, credentials or secrets
> were used. Only synthetic Phase 5A data was submitted to the provider.

---

## 1. Git and environment safety

| Item | Value / action |
| --- | --- |
| Base | `origin/phase/5a-live-ai-proof` @ `1ff89d323ab58623283f84c11265a238d253540f` |
| New branch | `phase/6-live-demo` (local only; **not pushed**, changes uncommitted for review — §12) |
| Previous branch | untouched |
| `stash@{0}` | preserved (`On phase26-tenant-database: WIP ...`) |
| Worktrees | preserved (3) |
| `opspilot-codespace-backup.bundle` | preserved untracked (78 MB); never added to Git, never deleted |
| Disk | 2.9 GB free before work (2.6 GB in the brief; measured 2.9 GB). No dependencies reinstalled; existing `.venv`, `frontend/node_modules` and cached MiniLM weights reused; no Docker rebuild; no model download |
| Push / merge / deploy | none |

## 2. How the isolated live environment is launched (supported path)

`scripts/phase6_live_demo_backend.py` (new) assembles the existing runtime
pieces — the same components the Phase 5A harness used — and injects them
into the real FastAPI app with `create_app(ai_runtime=...)`. No mock
provider, no fake retrieval, no second agent/RAG pipeline.

| Resource | Location |
| --- | --- |
| Application SQLite | `/tmp/opspilot-phase6-live/phase6_app.sqlite` (initialized + migrated + tenant provisioned) |
| Checkpoint DB | `/tmp/opspilot-phase6-live/checkpoints.sqlite` (per-tenant checkpoint files under the same root) |
| ChromaDB | `/tmp/opspilot-phase6-live/chroma/`, collection `phase6_live_embeddings` |
| Synthetic tenant | `phase6-demo-tenant` (provisioned active via `scripts/provision_tenant.py`; retrieval enabled via `TenantRetrievalSettingsService`) |
| Auth | loopback-only development auth (`127.0.0.1`, `OPSPILOT_AUTH_MODE=development`, dev tenant `phase6-demo-tenant`); production auth defaults untouched |
| Embedding model | `sentence-transformers/all-MiniLM-L6-v2` rev `1110a243…`, CPU, `local_files_only=True` from the existing cache |
| Provider | Gemini (below) |

**Isolation-gate limitation (honest):** the production
`PRODUCTION_ISOLATION_GATE` is a closed constant and was **not** modified or
bypassed. `assemble_ai_runtime()` (the `OPSPILOT_AI_MODE=live` HTTP path)
wires that closed gate, so tenant retrieval through that path refuses corpus
reads by design. For this isolated temporary synthetic corpus the launcher
uses the repository's documented test-only seam `synthetic_corpus_gate()`
(exactly as Phase 5A did). Every retrieval call still passes the real
`TenantRegistry`, retrieval-settings service, active-tenant check and
metadata-ownership checks, and records are tenant-stamped at index time.
This proves the full stack over an isolated corpus; it does **not** prove
production retrieval is enabled. Production defaults are unchanged.

### Startup commands (no secrets)

```bash
# from /workspaces/OpsPilot — GEMINI_API_KEY must already be in the env; never on the CLI
export OPSPILOT_LLM_PROVIDER=gemini
export OPSPILOT_LLM_MODEL=gemini-3.1-flash-lite   # free-tier model used in Phase 5A
export OPSPILOT_LLM_TIMEOUT=60
export OPSPILOT_LLM_MAX_OUTPUT_TOKENS=1800
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
export OPSPILOT_PHASE6_WORKSPACE=/tmp/opspilot-phase6-live

.venv/bin/python -m uvicorn scripts.phase6_live_demo_backend:app \
    --host 127.0.0.1 --port 8010 &

cd frontend
NEXT_PUBLIC_OPSPILOT_API_URL=http://127.0.0.1:8010 \
NEXT_PUBLIC_OPSPILOT_DEV_AUTH=true npm run dev -- --port 3000 &
```

Pre-flight (no provider call): `scripts/phase5a_live_verification.py --check`
returned `provider=gemini`, `model=gemini-3.1-flash-lite`, 4 KB documents.
`GET /health/ai` on the demo backend reported `mode=live, ready=true,
provider_configured=true, knowledge_chunks=13` with all checks true.

### Shutdown and cleanup commands (exact)

```bash
pkill -f phase6_live_demo_backend   # stop demo backend (port 8010)
pkill -f "next dev"                 # stop demo frontend (port 3000)
rm -rf /tmp/opspilot-phase6-live    # temp DBs, Chroma, screenshots staging, logs
git checkout -- frontend/next-env.d.ts   # revert dev-server type-path churn
```

Verified during this rehearsal: both servers stopped (ports 3000/8010 free)
and `frontend/next-env.d.ts` churn reverted. The temporary workspace itself
is removed with the command above after review of the numbers in §5–§8
(screenshots already copied to `docs/phase6-screenshots/`).

## 3. Demo incident

**DataAgent-X API — intermittent HTTP 503 caused by database
connection-pool exhaustion** (Phase 5A synthetic scenario,
`data/phase5a_live/incident.json` + 4-document knowledge base KB-101…KB-104).

Created through the real UI as incident `INC-C554A2FF`
(service `dataagent-x-api`, environment `production`, description from the
scenario). The investigation was started through the real
"Start AI Investigation" dialog with the scenario question, logs, database
error, HTTP status 503, configuration, configuration rules and events filled
into the dialog's technical-evidence fields.
Investigation `INV-38068F07` (`bc3d583d-5783-4679-9b3d-131c94cae7d5`).

## 4. Screens / routes used

| Step | Route | Action |
| --- | --- | --- |
| Create incident | `/incidents` → dialog | "New incident", title/description/service/environment, "Create incident" |
| Incident detail | `/incidents/{id}` | `INC-C554A2FF`, OPEN badge |
| Start investigation | `/incidents/{id}` → dialog | "Start AI Investigation" → question + technical evidence → "Start investigation" |
| Investigation report | `/investigations/{id}` | paused `awaiting approval`, Executive summary visible |
| Execution timeline | `/investigations/{id}` → tab | tab badge `Execution timeline (18)`; full stage list rendered (screenshot 03) |
| Approval | `/approvals` → review dialog | "Review decision" → reason → "Confirm approval" → "Decision submitted" |
| Completion | `/investigations/{id}` (reloaded) | workflow `completed`, timeline shows resume events |

Screenshots (no secrets visible; dev-auth badge only):
`docs/phase6-screenshots/01-incident-detail.png`,
`02-investigation-awaiting-approval.png`,
`03-execution-timeline-completed.png`,
`04-approval-submitted.png`.

## 5. Actual provider calls and token usage (Phase 5B.1 fix A)

Real provider: **Gemini `gemini-3.1-flash-lite`**. Real request count: **2**
(one planner call `InvestigationPlan`, one report call
`InvestigationReport`; counted by a transparent wrapper in the launcher —
no retries, no extra calls made for metrics). Gemini returned usage on both
calls; values below are the observed provider returns, also persisted into
timeline event metadata and shown in the frontend metrics panel
(screenshot 03: `METERED CALLS 2`, `CALL USAGE 1698 planner / 3704 report`).

| Call | Latency | prompt_tokens | completion_tokens | total_tokens |
| --- | --- | --- | --- | --- |
| Planner | 2491 ms | 1389 | 309 | 1698 |
| RAG report | 3526 ms | 2852 | 852 | 3704 |
| **Total** | | **4241** | **1161** | **5402** |

Path verified: Gemini response → provider result → planner/report usage
metadata → execution-event sanitizer (only
`prompt_tokens`/`completion_tokens`/`total_tokens` kept as numbers; the
nested `raw` provider counts were redacted to `"<redacted>"` in the
persisted timeline event — confirmed in the API payload) → database →
`GET /api/v1/investigations/{id}/timeline` → frontend metrics panel.
No token counts were fabricated; had the provider returned none, the panel
would have shown "Not returned".

## 6. Retrieval, diagnostics, report, citations (Phase 5B.1 fix D)

**Indexing:** 4 documents → 13 token chunks in the temporary collection
(tenant-stamped `phase6-demo-tenant`); BM25 index built per tenant.

**Hybrid retrieval (BM25 + RRF, k=60):** 5 chunks, 50 ms, all tenant-owned.

| Final rank | Document | Semantic | BM25 | RRF |
| --- | --- | --- | --- | --- |
| 1 | KB-102 chunk 0000 | 1 | 2 | 0.032522 |
| 2 | KB-104 chunk 0000 | 2 | 1 | 0.032522 |
| 3 | KB-102 chunk 0001 | 3 | 4 | 0.031498 |
| 4 | KB-104 chunk 0001 | 5 | 5 | 0.030769 |
| 5 | KB-103 chunk 0001 | 4 | 7 | 0.030550 |

**Planner:** model-generated (`planner_used=true`, `fallback_used=false`),
selected `log_analyzer`, `http_error_classifier`, `config_validator`,
`database_diagnostics` (2491 ms). No `incident_correlator` selection this
run; correlation still ran and persisted evidence.

**Diagnostics (actual executions):**

| Tool | Status | Result | Findings |
| --- | --- | --- | --- |
| log_analyzer | completed (6 ms) | issues_found | 5 |
| http_error_classifier | completed (0 ms) | classified | 1 |
| config_validator | completed (0 ms) | invalid | 5 |
| database_diagnostics | completed (0 ms) | issues_found | 2 |

**Report:** `generation_status=success`, provider `gemini`, model
`gemini-3.1-flash-lite`; 1 root-cause hypothesis, 2 recommended actions.
Conclusion: undersized connection pool (size 5, overflow 0, 2 s timeout)
exhausted under peak traffic → acquisition timeouts → HTTP 503.

**Citation validation:** `citation_valid=true`, `validation_errors=[]`,
`report_valid=true` (timeline events 11–12). The UI separates
**Supporting citations (3)** — the validated chunk IDs used by the report —
from **Sources and provenance (5)** — all retrieved chunks with titles and
paths. Both sections rendered from persisted data (screenshot 03).

## 7. Timeline, retries, best-effort (Phase 5B.1 fixes B and C)

Persisted timeline: **18 events** (14 at the approval pause, +4 after
approval), sequence-ordered, rendered in the Execution timeline tab from
`GET /api/v1/investigations/{id}/timeline`:

`investigation_received → request_validation → incident_classified →
knowledge_retrieved → investigation_planned → diagnostic_tool ×4 →
evidence_correlated → report_generated → report_validated →
human_review_requested → approval_pending → approval_decision →
workflow_resumed (resuming) → workflow_resumed (completed) →
workflow_finished (completed)`.

- **Retry history (B):** no genuine provider/tool retry occurred in this
  run — one attempt ID throughout, no failed stages, both calls succeeded
  first try. No artificial failure/retry events were created. (The
  attempt-scoped dedupe design that keeps genuine retries distinct was
  covered by the existing Phase 5B.1 offline tests, not by fabricating a
  failure live.)
- **Best-effort persistence (C):** no event-persistence failure occurred;
  the sequence has no gaps and the UI shows the static best-effort notice
  ("Timeline history is best-effort… not transactionally atomic with
  checkpoint storage"). This run therefore does not demonstrate a gap —
  it demonstrates the honest disclosure being displayed while history is
  complete. Event writes remain best-effort by design (logged warning with
  event type + exception class only).

## 8. Approval and resume outcome

- Start via UI → `workflow_status=awaiting_approval`, approval `pending`,
  report valid (API + UI badge).
- Approved via the authenticated approvals UI (reason recorded; decided_by
  `dev-user`) → `workflow_status=completed`, `approval_status=approved`,
  same persisted `thread_id` resumed from the per-tenant SQLite checkpoint;
  timeline events 15–18 recorded. UI showed "Decision submitted" and, after
  reload, the completed timeline.
- **Incident remained unresolved:** status `investigating`,
  `resolved_at=null` (API-verified after resume). Approval did not
  auto-resolve, per the existing rule.

## 9. Errors or limitations encountered

1. First driver attempt failed in the browser only: the dialog's
   "Technical evidence" `<details>` section was collapsed, so hidden fields
   were not editable. Fixed by opening the section; no application code
   changed, no provider call was consumed by the failed attempt (failure
   occurred before submit). The already-created incident was reused.
2. Background shells from the first launch attempt died with their parent
   shell; relaunched with the managed background runner. No data loss (temp
   DBs are files).
3. `frontend/next-env.d.ts` was rewritten by the dev server
   (`.next/types` → `.next/dev/types`); reverted with `git checkout`.
4. Production-gate limitation in §2: live HTTP runtime retrieval stays
   closed by design; the demo uses the documented synthetic-corpus seam
   over an isolated temporary corpus. Production retrieval enablement is
   **not** proven.
5. `similarity_score` was `null` on retrieved chunks in the timeline
   metadata (ranks and RRF scores present); reported as recorded.
6. Tokens/latencies are single-run observations on a free-tier model;
   quotas and availability can change. One run only — no repeated calls
   were made to chase metrics.

## 10. Files changed in this phase

| File | Reason |
| --- | --- |
| `scripts/phase6_live_demo_backend.py` | New: isolated live-demo backend launcher (real provider/embeddings/Chroma, temp DBs, synthetic tenant, loopback dev auth, synthetic-gate seam documented) |
| `docs/phase6-live-demo-rehearsal.md` | This report |
| `docs/phase6-screenshots/*.png` | 4 UI screenshots from the real dashboard run (no secrets) |

No application, frontend, schema or security code was changed. No blocker
required a code correction.

## 11. Definition of done

- [x] Actual authenticated dashboard usage (dev-auth loopback session, real UI clicks)
- [x] Actual incident creation through the UI (`INC-C554A2FF`)
- [x] Real external LLM inference (Gemini `gemini-3.1-flash-lite`, 2 calls)
- [x] Real tenant-scoped retrieval (5 chunks, BM25+RRF, ownership-checked)
- [x] Actual diagnostic execution (4 tools with findings)
- [x] Actual RAG report generation (`generation_status=success`)
- [x] Citation validation (`citation_valid=true`, separate UI sections)
- [x] Actual persisted timeline events (18, API + UI rendered)
- [x] Actual approval + checkpoint-based resume (UI approval → `completed`)
- [x] Incident remains unresolved (`investigating`, `resolved_at=null`)
- [x] Real token usage reaches timeline API and frontend panel (4241/1161/5402)

## 12. Git checkpoint policy

Per the brief: changes stay on `phase/6-live-demo`, **not committed and not
pushed** in this phase — stop for review. `git diff --check` clean (see
verification log in the phase report). The untracked backup bundle remains
untracked and untouched.
