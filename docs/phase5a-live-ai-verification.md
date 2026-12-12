# Phase 5A — Real Live AI Investigation Verification

**Repository:** `/workspaces/OpsPilot`
**Branch:** `phase/5a-live-ai-proof`
**Starting commit:** `dafe998d6863e90733a0017d0f346cd50d599114`
**Date:** 2026-12-12
**Status (original live execution):** **PASSED** — a genuine external LLM
investigation ran end-to-end, retrieved tenant-scoped evidence, validated
citations, paused for human review, resumed from the real checkpoint, and left
the incident unresolved. Both the approval and rejection paths were exercised
live.
**Status (independent review):** live provider calls were not repeated. Retained
persisted database evidence corroborated the final workflow states, but token
and latency measurements could not be independently recovered from artifacts.
See §11.

> The scenario is a controlled synthetic demonstration inspired by DataAgent-X.
> It is not a claim that this exact outage occurred in production. No real
> customer data, production logs, credentials or secrets were used.

---

## 1. Starting state

| Item | Value |
| --- | --- |
| Branch | `phase/5a-live-ai-proof` |
| Starting commit | `dafe998` |
| Working tree at start | clean |
| Disk before work | 2.8 GB available of 32 GB |
| Python venv | `.venv` (1.6 GB) |
| AI dependencies | `langgraph`, `openai`, `chromadb`, `sentence-transformers`, `onnxruntime`, `pytest` present |
| Embedding model | `sentence-transformers/all-MiniLM-L6-v2`, cached locally (88 MB) |
| Provider key | `GEMINI_API_KEY` present (value never printed) |
| Production isolation gate | closed (`PRODUCTION_ISOLATION_GATE.enabled == False`) |

## 2. Architecture inspected

`backend/app/ai/`, `llm/`, `embeddings/`, `vectorstore/`, `retrieval/`, `rag/`,
`agent/` (graph, nodes, planner, checkpointer, tenant graph), `orchestration/`,
`incidents/`, `auth/`, `api/routes/`, `evaluation/`, tenant provisioning
(`scripts/provision_tenant.py`, `backend/app/storage/migrations.py`), tenant
retrieval settings, and the existing live/local opt-in tests
(`tests/test_live_llm_smoke.py`,
`tests/test_agent_real_retrieval_integration.py`). Also read `README.md`,
`docs/ai-runtime.md`, `docs/investigation-orchestration.md` and
`docs/agent-evaluation.md`.

## 3. Existing components reused

No second agent, RAG pipeline or vector store was built. The live harness uses:

- `LLMConfig.from_env()` → `create_llm_provider()` → `GeminiProvider`
  (native `generateContent`, JSON schema, local Pydantic validation).
- `load_embedding_model()` with the pinned MiniLM revision.
- `ChromaVectorStore` (persistent, temporary directory).
- `index_knowledge_base()` (tenant-scoped ingestion + embedding + upsert).
- `SemanticSearchEngine`, `BM25SearchEngine`, `HybridSearchEngine` (RRF,
  `k=60`).
- `RAGService` + `CitationValidator`.
- The existing LangGraph graph (`validate_request` → … → `human_review` →
  `finalize`) and `InvestigationOrchestrationService` approval/resume logic.
- `TenantRegistry`, `TenantRetrievalSettingsService`, `TenantGraphManager` and
  the per-tenant SQLite checkpointer.

## 4. Security and isolation-gate analysis

`PRODUCTION_ISOLATION_GATE` is a hard security boundary and was **not** disabled,
changed or bypassed. Its exact conditions are:

1. global gate enabled;
2. tenant present in the trusted registry;
3. tenant active;
4. tenant has at least one verified tenant-owned indexed record;
5. tenant retrieval setting enabled.

The closed gate makes `evaluate_tenant_readiness` return
`tenant_retrieval_not_ready` before any corpus read. The repository already
provides the supported test-only seam `synthetic_corpus_gate()`, documented as
valid only for temporary synthetic corpora. The live harness uses that seam for
its isolated temporary corpus while still supplying the real `TenantRegistry`,
the real retrieval-settings service and a tenant-owned index. Every retrieval
call therefore still passes the mandatory `TenantContext`, tenant readiness,
active-tenant and metadata-ownership checks. Production defaults are unchanged
and a regression test asserts the production gate remains closed.

## 5. Tenant provisioning method

The harness uses the repository's supported operator mechanism
(`scripts/provision_tenant.py`) against a temporary migrated database:

1. `ApplicationDatabase(path).initialize()`
2. `run_migration(path)` (v2 tenant schema)
3. `provision_tenant(path, "phase5a-demo-tenant", status="active")`
4. `TenantRetrievalSettingsService.update_settings(..., retrieval_enabled=True)`

No fake tenant claim is inserted into production authentication, and no
production database is touched.

## 6. Temporary database and Chroma configuration

All artifacts are created under a private temporary root (kept only with
`--keep` for inspection):

| Resource | Location |
| --- | --- |
| Application SQLite | `<root>/phase5a_app.sqlite` |
| Tenant checkpoints | `<root>/<tenant-hash>.sqlite` |
| ChromaDB | `<root>/chroma/` |
| Collection | `phase5a_live_embeddings` (384-dim, cosine) |
| Provider | configured `gemini` / `gemini-3.1-flash-lite` |
| Timeout / output bound | 60 s / 1800 tokens (clamped by `LLMConfig`) |

## 7. Synthetic incident and knowledge base

**Incident:** DataAgent-X API — intermittent HTTP 503 caused by database
connection-pool exhaustion. The scenario (`data/phase5a_live/incident.json`)
contains synthetic application logs with `sqlalchemy.exc.TimeoutError:
QueuePool limit of size 5 overflow 0 reached`, a deliberate mismatch between the
effective pool configuration (`pool_size=5`, `max_overflow=0`,
`pool_timeout=2s`, `pool_recycle=-1`, `pool_pre_ping=false`) and the runbook
minimums, a database error, and correlated events.

**Knowledge base** (`data/phase5a_live/knowledge_base/`, 4 documents):

- `KB-101` connection-pool exhaustion runbook;
- `KB-102` FastAPI intermittent 503 troubleshooting;
- `KB-103` SQLAlchemy/PostgreSQL pool sizing and configuration guidance;
- `KB-104` synthetic historical peak-traffic 503 incident.

The documents support the diagnosis without stating the final answer as a
preselected conclusion.

## 8. Genuine defects discovered and fixed

### 8.1 `HybridSearchEngine` ignored its injected engines' store

`HybridSearchEngine(semantic_engine=..., bm25_engine=...)` never set `store`, so
its `TenantReadinessGate` saw `store=None`, counted zero tenant records and
returned `[]` for every tenant — even with an open gate. This affected the
**production runtime assembly**, which constructs the hybrid engine exactly that
way. Fix: derive `self.store` from the injected semantic or BM25 engine before
building the readiness gate. Regression test added in
`tests/test_retrieval_tenant_contract.py`.

### 8.2 Live model put prose in a citation field

The first live run generated a semantically correct report but placed a prose
sentence in `supporting_evidence`. The real `CitationValidator` correctly
rejected it as an unknown chunk ID (`citation_validation_failed`). The schema
allows `EvidenceReference | str`, and a bare string is treated as a chunk ID, so
the prompt needed an explicit citation contract. Fix: the RAG system prompt now
requires every citation field to contain an exact chunk ID and forbids prose.
Validation was **not** weakened. After the fix the live report cited only
retrieved chunks and passed.

### 8.3 Pre-existing opt-in local-retrieval test had drifted

`tests/test_agent_real_retrieval_integration.py` failed because it predated the
tenant contract: it used the closed production gate for a temporary corpus, read
state from the shared unused saver instead of the per-tenant graph, omitted the
mandatory `tenant=` argument, and compared bare document IDs against
tenant-namespaced IDs. `tests/conftest.py` also re-ran the migration on an
already-migrated populated database after a simulated restart. All were fixed;
the test now passes with real local embeddings.

## 9. Files changed

| File | Reason |
| --- | --- |
| `backend/app/retrieval/hybrid_search.py` | Derive the store from injected engines so tenant readiness counts real records. |
| `backend/app/rag/prompts.py` | Require exact chunk IDs in citation fields; forbid prose. |
| `tests/conftest.py` | Make tenant-DB provisioning idempotent across simulated restarts. |
| `tests/test_agent_real_retrieval_integration.py` | Repair drift to the tenant contract and per-tenant graph. |
| `tests/test_retrieval_tenant_contract.py` | Regression test for the hybrid store defect. |
| `scripts/phase5a_live_verification.py` | New opt-in live end-to-end harness. |
| `tests/test_phase5a_live_harness.py` | Offline tests for the harness and fixtures. |
| `data/phase5a_live/incident.json` | Synthetic DataAgent-X incident. |
| `data/phase5a_live/knowledge_base/*.md` | Synthetic supporting knowledge base. |
| `docs/phase5a-live-ai-verification.md` | This report. |

No frontend, deployment, production database or security default was changed.

## 10. Exact live verification command

```bash
export OPSPILOT_LLM_PROVIDER=gemini
export OPSPILOT_LLM_MODEL=gemini-3.1-flash-lite   # a free-tier model for the account
export OPSPILOT_LLM_TIMEOUT=60
export OPSPILOT_LLM_MAX_OUTPUT_TOKENS=1800
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
# GEMINI_API_KEY must already be present in the environment; never pass it on the CLI.

.venv/bin/python scripts/phase5a_live_verification.py --workspace /tmp/phase5a-live-<run-id> --keep
.venv/bin/python scripts/phase5a_live_verification.py --decision rejected --workspace /tmp/phase5a-live-reject-<run-id> --keep
```

Without `--workspace` the harness creates a temporary root with the
`opspilot-phase5a-` prefix and removes it unless `--keep` is passed. The retained
workspaces referenced in this report were created with explicit
`--workspace /tmp/phase5a-live-*` paths.

`--check` validates fixtures and configuration without any provider call and is
what the offline test suite uses.

## 11. Test results and independent review

### A. Original live execution (reported by the implementing run)

- 8 actual Gemini generation calls across 4 executions (2 per execution:
  planner + report).
- Approved and rejected investigation paths reportedly passed, including real
  tenant-scoped retrieval, planner use, RAG report generation, citation
  validation, and human-review interrupt/resume.
- Persisted database evidence supports the final workflow states described in
  §16 and §17.
- The token and latency values in §13, §14 and §18 are measurements from that
  run's console output.

### B. Independent review (read-only)

- Live provider calls were **not repeated**.
- Persisted SQLite evidence in the retained `/tmp/phase5a-live-*` workspaces
  corroborated the approval, rejection, completed investigation/workflow and
  unresolved-incident states.
- Token and latency measurements were **not persisted** by the harness and were
  **not independently recoverable** from the retained artifacts. They remain
  original console observations, not independently verified figures.

### C. Test results

| Check | Result |
| --- | --- |
| Full ordinary backend suite (independent review, provider keys unset, offline flags) | **1,964 passed, 50 skipped, 4 failed** in 166.61 s |
| Failures | 4, all caused by unavailable Hugging Face model weights/cache: `arm64_image_test.py::test_embedding_inference`, `arm64_image_test.py::test_chroma_persistence`, `test_embeddings.py::test_real_model_smoke`, `test_semantic_search.py::test_real_model_search` |
| `tests/test_phase5a_live_harness.py` | **8 passed** |
| `ruff check .` | All checks passed |
| `pip check` | No broken requirements |
| Original targeted suite (implementing run) | 216 passed as reported; not re-run as an exact set in the independent review |
| `tests/test_agent_real_retrieval_integration.py` (`OPSPILOT_LOCAL_EMBEDDING_TESTS=1`) | 4 passed as reported by the original run; **not independently reproduced** in the review environment |

The four failures occurred during Hugging Face model resolution, before reaching
any changed application code; the local cache contained metadata without usable
weights. **The full suite did not pass in the review environment.** The eight
harness tests are offline, and the ordinary suite made no live LLM calls; the
opt-in live tests remained skipped behind their environment guards.

## 12. Real local embedding and Chroma results (original run)

Measured during the original run; not re-measured in the independent review.

- 4 documents → 13 parent chunks → 13 token chunks → 13 Chroma vectors.
- BM25 tenant index size: 13.
- Tenant readiness: `status=active, active=True, record_count=13, ready=True,
  reason=None`.
- Hybrid retrieval returned 5 chunks in 50.7 ms (warm model).
- Every returned record carried the `phase5a-demo-tenant` ownership metadata.

| Rank | Document | Semantic rank | BM25 rank | BM25 score | RRF score |
| --- | --- | --- | --- | --- | --- |
| 1 | KB-102 | 1 | 2 | 8.0902 | 0.032522 |
| 2 | KB-104 | 2 | 1 | 16.7249 | 0.032522 |
| 3 | KB-102 | 3 | 4 | 6.7239 | 0.031498 |
| 4 | KB-104 | 5 | 5 | 6.7163 | 0.030769 |
| 5 | KB-103 | 4 | 7 | 4.5889 | 0.030550 |

## 13. Real LLM planner outcome

The planner call was used (not the deterministic fallback), `planner_status=used`.
For the approved run it selected `log_analyzer`, `http_error_classifier`,
`config_validator`, `database_diagnostics` and `incident_correlator`.

| Run | Planner latency | Prompt / completion / total tokens |
| --- | --- | --- |
| Approved | 5609.5 ms | 1373 / 398 / 1771 |
| Rejected | 3649.6 ms | 1371 / 356 / 1727 |

## 14. Real RAG generation outcome

Both successful live runs produced `generation_status=success` from
`gemini-3.1-flash-lite`, with a summary, one root-cause hypothesis and two
human-review-required recommended actions.

| Run | Report latency | Prompt / completion / total tokens |
| --- | --- | --- |
| Approved | 6367.6 ms | 2874 / 875 / 3749 |
| Rejected | 4875.1 ms | 2874 / 875 / 3749 |

## 15. Citation validation result

`citation_valid=true`, `validation_errors=[]`. The approved report cited
`KB-104` and `KB-103` chunk IDs that were actually returned by retrieval; the
supporting-evidence list referenced `KB-102`, `KB-104` and `KB-103` chunks, all
retrieved. The earlier pre-fix live run was correctly rejected with
`Unknown citation chunk ID: Diagnostic findings confirm …`, demonstrating that
invented citations do not pass.

## 16. Human approval and workflow resume result

Approved path:

- start → `workflow_status=awaiting_approval`, `approval_status=pending`,
  `report_valid=true`;
- report, evidence and pending approval persisted; thread ID persisted;
- approval → `workflow_status=completed`, `approval_status=approved`;
- final graph state `execution_status=completed` via the tenant checkpoint;
- approval stored exactly once; knowledge-base evidence not duplicated
  (5 unique sources, 11 evidence items total).

Rejected path (separate live run):

- start → `awaiting_approval`, report valid;
- rejection → approval stored once as `rejected`;
- graph final state `execution_status=rejected`; investigation finalised;
- incident remained `investigating`.

## 17. Incident resolution invariant

After both resumes, the incident remained `status=investigating` with
`resolved_at=null`. Approval/rejection never auto-resolves an incident. The
`investigation_completed` event does not imply incident resolution.

## 18. Provider request count, token usage and latency (original run)

These figures come from the original run's console output and were not
independently recoverable from retained artifacts.

- 8 real generation calls across 4 live executions (2 per execution: planner +
  report).
- 1 additional external metadata call to list available models; no generation.
- Final approved run: 5520 total tokens; final rejected run: 5476 total tokens.
- Observed per-call latency: 3.6–6.4 s.
- No automatic retries, provider switching or paid fallback occurred.

## 19. Remaining limitations

- The scenario, logs, configuration and knowledge base are synthetic and
  deliberately small (4 documents, 13 chunks).
- The harness uses the repository's test-only `synthetic_corpus_gate()` over an
  isolated temporary corpus because the production gate is intentionally closed.
  It does not prove production retrieval is enabled; it proves the retrieval
  stack, tenant ownership checks and graph work when a tenant is legitimately
  ready.
- The live run used `gemini-3.1-flash-lite`; free-tier quotas, latency and model
  availability can change.
- One earlier live execution failed citation validation because of model prose
  in a citation field. That is reported honestly; the prompt was corrected and
  the validator was not weakened.
- Kept artifact workspaces under `/tmp/phase5a-live-*` are small (~1.9 MB each)
  and can be deleted. They contain the persisted evidence used by the review,
  not the original console metrics.
- The independent review did not repeat live provider calls, so the original
  token, latency and call-count figures remain unverified console observations.
- The implementation was committed locally on `phase/5a-live-ai-proof`; it was
  not pushed, merged or deployed.

## 20. Definition of done

| Requirement | Result |
| --- | --- |
| Real external LLM inference | ✅ Gemini `gemini-3.1-flash-lite` |
| Genuine planner response used | ✅ `planner_used=true` |
| Real tenant-scoped retrieval | ✅ 5 chunks, tenant-owned |
| Real diagnostic tool execution | ✅ 5 tools |
| Real RAG report generation | ✅ `generation_status=success` |
| Real citation validation | ✅ `citation_valid=true`, invented citation rejected earlier |
| Actual human-review interruption | ✅ `awaiting_approval` |
| Approval and checkpoint-based resume | ✅ completed; rejection also resumed |
| Correct persistence | ✅ report, evidence, approval, thread, events |
| No automatic incident resolution | ✅ incident `investigating`, `resolved_at=null` |
