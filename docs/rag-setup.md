# RAG Setup

OpsPilot's RAG pipeline combines hybrid retrieval with one explicitly selected
zero-cost LLM provider (Gemini, Groq or OpenRouter).

## Architecture

```text
Incident question
  -> HybridSearchEngine
  -> ContextBuilder
  -> create_llm_provider()
  -> InvestigationReport
  -> CitationValidator
  -> RAGResponse
```

## Installation

```bash
python -m pip install -r requirements.txt
```

The OpenAI SDK is pinned to `openai==3.51.0` for the Groq/OpenRouter
Chat Completions adapters and the retained OpenAI test adapter.

## Tenant-owned knowledge indexing (Phase 26.4 Stage 2)

Indexing is an operator-only, tenant-owned write. Every newly persisted record
carries a trusted `tenant_id` and tenant-namespaced identifiers. Retrieval is
still **intentionally disabled** in production: the Stage 1 isolation gate
remains closed until the later retrieval-isolation stages are complete.

### Prerequisites

1. Apply the tenant-ownership database migration (Phase 26.2). Indexing never
   runs a migration automatically.
2. Provision the tenant explicitly with `scripts/provision_tenant.py`. Indexing
   never creates a tenant and rejects one that is not in the registry.

The indexing preflight is read-only. It verifies the exact migration version and
checksum, the tenant-schema objects, and the tenant's presence in `tenants`
before any vector is written.

### Operator procedure

```bash
# 1. Provision once (operator-only; explicit database path).
python scripts/provision_tenant.py --db-path /data/opspilot_app.sqlite \
    --tenant-id acme

# 2. Index the knowledge base for that tenant.
python -m backend.app.indexing \
    --db-path /data/opspilot_app.sqlite \
    --tenant-id acme

# Optional: validate chunking without writing.
python -m backend.app.indexing \
    --db-path /data/opspilot_app.sqlite \
    --tenant-id acme --dry-run
```

`--db-path` and `--tenant-id` are both **required**. There is no default
database path and no default tenant. The equivalent full persistence script has
the same contract:

```bash
python scripts/persist_embeddings.py \
    --db-path /data/opspilot_app.sqlite \
    --tenant-id acme
```

### Trusted ownership and namespacing

- The tenant passed on the command line is the **only** source of ownership. It
  is never read from document frontmatter, extra metadata, file paths, source
  names, document IDs, stored Chroma records or request filters.
- `DocumentMetadata` rejects a frontmatter `tenant_id`, and both chunk models
  reject a reserved `tenant_id` in `extra_metadata`. Extra metadata is stored as
  one opaque JSON string and is never flattened into authorization-relevant
  Chroma metadata.
- Every record contains top-level `tenant_id`, plus `source_doc_id`,
  `source_parent_chunk_id` and `source_token_chunk_id` for citation traceability.
- Internal IDs use the canonical namespace `<tenant_id>#<local_id>`, for example
  `acme#KB-001::chunk::0000::tok::0000`. `#` is invalid in tenant, document and
  chunk identifiers, so parsing is unambiguous and a legacy ID such as
  `KB-001::chunk::0000` is never mistaken for a namespaced one.
- `doc_id` and `parent_chunk_id` metadata are namespaced too, so retrieval
  grouping and diversity logic cannot merge the same `KB-001` from two tenants.
  The original identifiers remain available in the `source_*` fields.
- Re-indexing the same tenant is deterministic and idempotent: the same source
  document produces the same namespaced IDs and is upserted in place. An ID that
  already belongs to another tenant is rejected rather than overwritten.
- `ChromaVectorStore.upsert(...)` requires a keyword-only `tenant_id`; there is
  no unscoped production write API. The same policy is enforced by the indexer,
  the operator CLI, the persistence script and the evaluation fixture.

### Synthetic and evaluation indexing

Evaluation does not use a production tenant and never opens production data.
The offline retrieval fixture and the temporary `local` evaluation collection
record the explicit evaluation owner (`EVALUATION_TENANT`, default
`evaluation`, overridable with `OPSPILOT_EVALUATION_TENANT_ID`) and use the
existing `synthetic_corpus_gate()` only for their throwaway corpus. Synthetic
mode is not a fallback for production indexing and cannot read tenantless
production records.

### Legacy records

Records written before Stage 2 have no tenant ownership metadata and are left
**untouched**. They are not assigned a tenant, rewritten, treated as public or
deleted. Tenant-scoped retrieval cannot serve them; they remain unowned and
unavailable until a later quarantine/reindex stage. Do not rebuild the
production index as part of this stage.

### Legacy ChromaDB quarantine tooling (Phase 26.4 Stage 4B)

A dedicated script provides safe, reversible quarantine operations for legacy
tenantless records in the `opspilot_embeddings` collection.

#### Purpose

The quarantine tooling exists to:
- Inventory legacy records without modifying them
- Create an exact, verifiable copy in a separate quarantine collection
- Enable verified, auditable removal of source records only after verification
- Support rollback from quarantine to source if needed
- Generate machine-readable audit manifests for compliance

#### Why legacy records cannot be assigned tenant ownership automatically

- The 203 legacy token chunks (from 8 source documents) have **no `tenant_id` metadata** and **no namespaced IDs**
- Their IDs follow the legacy format: `KB-XXX::chunk::NNNN::tok::MMMM`
- No trustworthy ownership mapping exists—source filenames, paths, content, category, synthetic provenance, or metadata cannot establish ownership
- Automatic assignment would violate the principle that tenant identity comes **only** from the authenticated context, never from data
- The quarantine preserves every document while ensuring no tenant receives knowledge that doesn't belong to it

#### Why quarantine is not a searchable knowledge source

The quarantine collection (`opspilot_embeddings_quarantine`) is for **administrative audit and recovery only**. It is:
- Excluded from normal ChromaDB tenant retrieval
- Excluded from BM25 index builds
- Excluded from RAG context assembly
- Not exposed through MCP `search_knowledge_base`
- Not available through normal tenant APIs
- Never assigned to a tenant automatically

Tenant retrieval settings remain disabled throughout migration preparation. The global production retrieval kill switch (`PRODUCTION_ISOLATION_GATE`) remains disabled.

#### Dry-run inventory (default, read-only)

```bash
python scripts/quarantine_legacy.py \
    --chroma-path ./chroma \
    --source-collection opspilot_embeddings \
    --quarantine-collection opspilot_embeddings_quarantine
```

Output includes:
- Total record count
- Legacy vs. namespaced ID breakdown
- Presence/absence of `tenant_id` metadata
- Embedding availability and dimensions
- Duplicate or conflicting IDs
- Record-level integrity hashes (SHA-256 of ID, document, metadata, embedding)
- Eligibility assessment for quarantine

Add `--output-json` for machine-readable output. Dry-run is the default and requires no confirmation flag.

#### Quarantine copy (explicit execution)

```bash
python scripts/quarantine_legacy.py \
    --chroma-path ./chroma \
    --source-collection opspilot_embeddings \
    --quarantine-collection opspilot_embeddings_quarantine \
    --execute
```

Requirements:
- Preserves original IDs, documents, metadata, and embeddings exactly
- Uses bounded batches (default 100)
- Verifies each batch after writing
- Verifies final record count, ID hashes, document hashes, metadata hashes, embedding hashes
- Preserves existing quarantine records
- Never silently overwrites conflicting quarantine records
- Repeated execution is idempotent if target content matches exactly
- Partial failure leaves all original source records intact

If the installed ChromaDB API cannot safely preserve an aspect of the source records, the operation stops and reports the limitation instead of silently approximating the copy.

#### Verified source removal (separate, explicit operation)

Source deletion is **not** coupled to quarantine execution. It requires:

```bash
python scripts/quarantine_legacy.py \
    --chroma-path ./chroma \
    --source-collection opspilot_embeddings \
    --quarantine-collection opspilot_embeddings_quarantine \
    --purge-source \
    --confirm-source-delete "PURGE VERIFIED LEGACY RECORDS"
```

Before deleting anything:
1. Verifies quarantine collection exists
2. Verifies every source record has an exact matching quarantine record
3. Recalculates all hashes
4. Confirms counts and IDs match
5. Aborts on any mismatch
6. Records an audit report
7. Only then performs the requested deletion

If deletion partially fails, the exact remaining IDs and recovery procedure are reported.

#### Audit manifest

Every operation produces a machine-readable audit manifest containing:
- Operation ID (UUID)
- Source and quarantine collection names
- ChromaDB version
- Timestamp (UTC ISO 8601)
- Original and verified record counts
- Record IDs and integrity hashes
- Verification results
- Operator identity (from `OPSPILOT_OPERATOR_ID` env var or system user)
- Rollback procedure information

Save with `--audit-output audit.json`.

#### Recovery procedure

To restore original legacy records from a verified quarantine copy:

```bash
python scripts/quarantine_legacy.py \
    --chroma-path ./chroma \
    --source-collection opspilot_embeddings \
    --quarantine-collection opspilot_embeddings_quarantine \
    --rollback
```

This copies all records from quarantine back to the source collection, preserving IDs, documents, metadata, and embeddings exactly. A collection rename is **not** used as an atomic-switch assumption.

#### Security restrictions
 
- Quarantine collection is never included in tenant retrieval, BM25, RAG, or MCP
- Tenant retrieval settings remain disabled (`retrieval_enabled = False` default)
- Global production gate remains disabled (`PRODUCTION_ISOLATION_GATE.enabled = False`)
- No automatic tenant assignment to quarantine records
- Original records remain untouched until an authorized later operation
 
#### Verification
 
```bash
python scripts/quarantine_legacy.py \
    --chroma-path ./chroma \
    --quarantine-collection opspilot_embeddings_quarantine \
    --verify-security
```
 
Confirms the quarantine collection is properly isolated from all retrieval paths.
 
### Manifest-driven legacy knowledge reindexing (Phase 26.4 Stage 4D)
 
After the ownership manifest is prepared and approved, the reindex script processes only explicitly approved documents for specific provisioned tenants. It reuses the existing tenant-aware indexing pipeline and canonical namespaced IDs (`<tenant_id>#<local_id>`).
 
#### Principles
 
- The ownership manifest is the sole authority for tenant assignment
- No document ownership is ever inferred from content, paths, or metadata
- Dry-run is the default; `--execute` is required for any writes
- Only explicitly approved documents are indexed
- Each tenant receives its own namespaced records
- Production retrieval remains disabled throughout
- Legacy records and quarantine remain untouched
 
#### Dry-run planning (default, read-only)
 
```bash
python scripts/reindex_legacy_knowledge.py \
    --manifest data/manifests/legacy_ownership.json \
    --knowledge-base data/knowledge_base \
    --db-path data/app.sqlite \
    --chroma-path ./chroma
```
 
Output includes:
- Operation ID and timestamp
- Manifest summary (total, approved tenant-specific, approved explicitly-shared, unassigned, pending, invalid)
- Active target tenants
- Planned assignments (document -> tenant mapping)
- Expected document/chunk counts
- Existing conflicts check
- Execution eligibility with reasons
 
Add `--output-json` for machine-readable output. Dry-run is the default and requires no confirmation flag.
 
#### Controlled execution (explicit writes)
 
```bash
python scripts/reindex_legacy_knowledge.py \
    --manifest data/manifests/legacy_ownership.json \
    --knowledge-base data/knowledge_base \
    --db-path data/app.sqlite \
    --chroma-path ./chroma \
    --execute
```
 
Requirements:
- Manifest must pass validation (all hashes match, tenants active, no duplicates)
- Database must have correct migration checksums applied
- Target tenants must be provisioned and active
- Production isolation gate must be disabled
- Tenant retrieval settings must be disabled
- No existing conflicting namespaced IDs in ChromaDB
- Uses bounded batches, verifies each assignment after indexing
- Repeated execution is idempotent (upserts same namespaced IDs)
- Partial failure leaves successfully indexed assignments intact, reports failures accurately
 
#### Post-index verification
 
Each assignment is verified for:
- Correct `tenant_id` in metadata
- Proper namespaced IDs (`<tenant_id>#<local_id>`)
- Source IDs preserved (`source_doc_id`, `source_token_chunk_id`)
- Record count matches expected token chunks
- Correct embedding dimension
- Finite embeddings
- No cross-tenant leakage
- No overwrites (duplicate IDs)
 
#### Recovery and idempotency
 
- Re-running with the same manifest and source files is idempotent (upserts)
- Hash revalidation immediately before indexing catches modified source documents
- Conflicting existing IDs are detected before any writes
- Migration report includes per-assignment success/failure details
- Full migration report available with `--output-report report.json`
 
#### Security restrictions
 
- Only explicitly approved manifest entries are processed
- Production isolation gate remains disabled
- Tenant retrieval settings remain disabled
- MCP `search_knowledge_base` remains disabled
- Legacy quarantine records remain untouched
- No tenant receives knowledge not explicitly assigned in the manifest
 
### Retrieval status
 
`PRODUCTION_ISOLATION_GATE` remains `enabled=False`. Newly indexed records are
trustworthy but are not served yet: retrieval, BM25 corpus loading and MCP
`search_knowledge_base` stay fail-closed until the later isolation stages.

## Configuration

Set these server-side environment variables:

```bash
export OPSPILOT_LLM_PROVIDER="gemini"       # gemini | groq | openrouter
export OPSPILOT_LLM_MODEL="gemini-3.5-flash" # free-tier model for your account
export GEMINI_API_KEY="..."
export OPSPILOT_LLM_TIMEOUT="30"
export OPSPILOT_LLM_MAX_OUTPUT_TOKENS="1200"
```

`OPSPILOT_LLM_MODEL` has no default: choose a model your account offers on a
zero-cost quota. For Groq use `GROQ_API_KEY`; for OpenRouter use
`OPENROUTER_API_KEY` and a model ID ending in `:free`. `OPSPILOT_LLM_API_KEY`
is a provider-neutral alternative to the three key variables.
`OPENAI_API_KEY` is ignored and OpenAI is not selectable in the production
factory.

## Running an investigation

```python
from backend.app.llm.config import LLMConfig
from backend.app.llm.factory import create_llm_provider
from backend.app.rag.generator import RAGService
from backend.app.retrieval.hybrid_search import HybridSearchEngine

engine = HybridSearchEngine()
config = LLMConfig.from_env()
provider = create_llm_provider(config)
service = RAGService(retrieval_engine=engine, llm_provider=provider)
response = service.investigate("API returns 500 after deployment")
```

## Report schema

`InvestigationReport` contains:

- `summary`
- `incident_category`
- `affected_components`
- `evidence_status` (`sufficient` or `insufficient`)
- `root_cause_hypotheses`
- `supporting_evidence`
- `recommended_actions`
- `missing_information`
- `limitations`

Evidence strength and risk levels are qualitative labels, not calibrated probabilities.

## Citation validation

Every chunk ID cited by the model is checked against the chunks supplied in the current retrieved context. Unknown or cross-query citations cause validation failure.

## Insufficient evidence

If no evidence is retrieved, OpsPilot returns an insufficient-evidence report without calling the LLM. Retrieved nearest neighbors are not treated as proof that relevant knowledge exists.

## Testing without an API key

All standard tests run offline using fake providers and mocked HTTP/SDK
clients. No live API requests are made during the test suite. A real smoke
test exists only behind `OPSPILOT_LIVE_LLM_TESTS=1` and a configured free-tier
key.

## Security and cost

- API keys are never logged or committed, and `OPENAI_API_KEY` is not read.
- OpenRouter model IDs must end in `:free`; there is no paid fallback.
- Retrieved documents and user input are treated as untrusted data.
- Recommended actions require human review and are not executed automatically.
- Free-tier providers may log or review prompts. Use synthetic incident data
  only; see `docs/ai-runtime.md` for the full data-handling list.