#!/usr/bin/env python
"""Phase 6 — isolated live-demo backend launcher (opt-in, real providers).

This module is the supported local launch path for the Phase 6 full-stack
live demo. It assembles the *existing* OpsPilot runtime pieces (the same
components the Phase 5A harness used) and injects them into the real
FastAPI application via ``create_app(ai_runtime=...)``:

* real Gemini provider selected by ``LLMConfig.from_env()`` (no mock, no
  fallback provider; the model must be set explicitly, e.g.
  ``gemini-3.1-flash-lite``);
* the pinned sentence-transformers embedding model from the local cache
  (``local_files_only=True`` — nothing is downloaded);
* a temporary ChromaDB collection under the demo workspace;
* real BM25 + RRF hybrid retrieval over the Phase 5A synthetic knowledge
  base (``data/phase5a_live/knowledge_base``), tenant-stamped at index time;
* the existing LangGraph workflow, orchestration service, application
  database and per-tenant SQLite checkpoint persistence;
* loopback-only development authentication for one synthetic tenant.

Isolation-gate honesty: the production ``PRODUCTION_ISOLATION_GATE`` is a
closed constant and is *not* modified here. As documented for Phase 5A,
temporary synthetic corpora use the repository's existing test-only seam
``synthetic_corpus_gate()``. Every retrieval call still passes the real
tenant registry, retrieval-settings service, active-tenant check and
metadata-ownership checks. This proves the retrieval stack and workflow
over an isolated temporary corpus; it does not prove production retrieval
is enabled.

Workspace (all artifacts, created under ``OPSPILOT_PHASE6_WORKSPACE``,
default ``/tmp/opspilot-phase6-live``):

| Resource | Location |
| --- | --- |
| Application SQLite | ``<workspace>/phase6_app.sqlite`` |
| Tenant checkpoints | ``<workspace>/`` (per-tenant files) |
| ChromaDB | ``<workspace>/chroma/`` (collection ``phase6_live_embeddings``) |

Run::

    export OPSPILOT_LLM_PROVIDER=gemini
    export OPSPILOT_LLM_MODEL=gemini-3.1-flash-lite
    export OPSPILOT_LLM_TIMEOUT=60
    export OPSPILOT_LLM_MAX_OUTPUT_TOKENS=1800
    export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
    # GEMINI_API_KEY must already be present; never pass it on the CLI.
    .venv/bin/python -m uvicorn scripts.phase6_live_demo_backend:app \
        --host 127.0.0.1 --port 8010

Real provider calls are counted transparently (no retries, no fabricated
output) and appended to ``<workspace>/provider-calls.json``.
"""

# ruff: noqa: E402

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = Path(__file__).resolve().parent
for entry in (str(REPO_ROOT), str(SCRIPTS_DIR)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from provision_tenant import provision_tenant  # noqa: E402

from backend.app.ai.runtime import AIRuntime  # noqa: E402
from backend.app.auth.config import AuthSettings  # noqa: E402
from backend.app.auth.models import TenantContext  # noqa: E402
from backend.app.embeddings import (  # noqa: E402
    EXPECTED_DIMENSION,
    MODEL_ID,
    MODEL_REVISION,
    load_embedding_model,
)
from backend.app.incidents.database import ApplicationDatabase  # noqa: E402
from backend.app.indexing import index_knowledge_base  # noqa: E402
from backend.app.llm.config import LLMConfig  # noqa: E402
from backend.app.llm.factory import create_llm_provider  # noqa: E402
from backend.app.main import create_app  # noqa: E402
from backend.app.rag import RAGService  # noqa: E402
from backend.app.retrieval import (  # noqa: E402
    BM25SearchEngine,
    HybridSearchEngine,
    SemanticSearchEngine,
)
from backend.app.retrieval_scope import synthetic_corpus_gate  # noqa: E402
from backend.app.storage.migrations import run_migration  # noqa: E402
from backend.app.tenant_registry import TenantRegistry  # noqa: E402
from backend.app.tenant_retrieval_settings import (  # noqa: E402
    TenantRetrievalSettingsService,
)
from backend.app.vectorstore import ChromaVectorStore  # noqa: E402

WORKSPACE = Path(os.getenv("OPSPILOT_PHASE6_WORKSPACE", "/tmp/opspilot-phase6-live"))
TENANT_ID = "phase6-demo-tenant"
OPERATOR_SUBJECT = "phase6-operator"
COLLECTION_NAME = "phase6_live_embeddings"
KNOWLEDGE_BASE = REPO_ROOT / "data" / "phase5a_live" / "knowledge_base"
APP_DB = WORKSPACE / "phase6_app.sqlite"
CHECKPOINT_DB = WORKSPACE / "checkpoints.sqlite"
CHROMA_DIR = WORKSPACE / "chroma"
CALLS_FILE = WORKSPACE / "provider-calls.json"


class CountingProvider:
    """Transparent wrapper recording real call metrics; never retries."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.calls: list[dict[str, Any]] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    @property
    def provider_name(self) -> str:
        return str(getattr(self._inner, "provider_name", type(self._inner).__name__))

    @property
    def model(self) -> str:
        return str(getattr(self._inner, "model", ""))

    def generate_structured(self, **kwargs: Any) -> Any:
        started = time.perf_counter()
        record: dict[str, Any] = {"ok": False, "schema": ""}
        result = None
        try:
            result = self._inner.generate_structured(**kwargs)
            record["ok"] = True
            return result
        finally:
            record["latency_ms"] = round((time.perf_counter() - started) * 1000, 1)
            record["schema"] = getattr(kwargs.get("output_schema"), "__name__", "")
            record["model"] = getattr(result, "model", "") if result is not None else ""
            usage = getattr(result, "usage", None) if result is not None else None
            if usage is not None:
                record["usage"] = {
                    "prompt_tokens": getattr(usage, "prompt_tokens", None),
                    "completion_tokens": getattr(usage, "completion_tokens", None),
                    "total_tokens": getattr(usage, "total_tokens", None),
                }
            else:
                record["usage"] = None
            self.calls.append(record)
            try:
                CALLS_FILE.write_text(json.dumps(self.calls, indent=2), encoding="utf-8")
            except OSError:
                pass


def _build() -> Any:
    WORKSPACE.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

    config = LLMConfig.from_env()
    if not config.model:
        raise RuntimeError("OPSPILOT_LLM_MODEL is required for the live demo")
    if not config.api_key:
        raise RuntimeError(f"{config.api_key_hint} is required for the live demo")

    # Isolated application database + migrated tenant schema + synthetic tenant.
    ApplicationDatabase(APP_DB).initialize()
    run_migration(APP_DB)
    provision_tenant(APP_DB, TENANT_ID, status="active")
    tenant = TenantContext(tenant_id=TENANT_ID, actor_subject=OPERATOR_SUBJECT)
    registry = TenantRegistry(db_path=APP_DB)
    settings = TenantRetrievalSettingsService(db_path=APP_DB)
    settings.update_settings(tenant, True, OPERATOR_SUBJECT, registry=registry)

    # Real embeddings + temporary Chroma collection + tenant-owned index.
    model = load_embedding_model(
        device="cpu",
        local_files_only=True,
        model_id=MODEL_ID,
        revision=MODEL_REVISION,
    )
    store = ChromaVectorStore(
        persist_directory=CHROMA_DIR,
        collection_name=COLLECTION_NAME,
        expected_dimension=EXPECTED_DIMENSION,
    )
    indexed = index_knowledge_base(
        directory=KNOWLEDGE_BASE,
        tenant_id=TENANT_ID,
        store=store,
        model=model,
        local_files_only=True,
    )

    # Test-only seam for the isolated temporary corpus (see module docstring).
    # The production gate constant is untouched and remains closed.
    gate = synthetic_corpus_gate()
    semantic = SemanticSearchEngine(
        store,
        model=model,
        expected_dimension=EXPECTED_DIMENSION,
        local_files_only=True,
        isolation_gate=gate,
        tenant_registry=registry,
        settings_service=settings,
    )
    bm25 = BM25SearchEngine(
        store=store,
        isolation_gate=gate,
        tenant_registry=registry,
        settings_service=settings,
    )
    bm25.build_index(tenant=tenant)
    hybrid = HybridSearchEngine(
        semantic_engine=semantic,
        bm25_engine=bm25,
        isolation_gate=gate,
        tenant_registry=registry,
        settings_service=settings,
    )

    provider = CountingProvider(create_llm_provider(config))
    runtime = AIRuntime(
        mode="live",
        provider=provider,
        embedding_model=model,
        store=store,
        semantic_engine=semantic,
        bm25_engine=bm25,
        retrieval_engine=hybrid,
        rag_service=RAGService(hybrid, provider),
        knowledge_chunks=int(indexed.token_chunks),
        collection_name=COLLECTION_NAME,
        embedding_model_id=MODEL_ID,
        embedding_revision=MODEL_REVISION,
        provider_model=str(getattr(provider, "model", "")),
        provider_name=str(getattr(provider, "provider_name", "")),
        tenant_registry=registry,
        isolation_gate=gate,
    )

    return create_app(
        db_path=str(APP_DB),
        checkpoint_db_path=str(CHECKPOINT_DB),
        auth_settings=AuthSettings(
            host="127.0.0.1",
            auth_mode="development",
            dev_auth_enabled=True,
            dev_tenant_id=TENANT_ID,
            cors_origins=[
                "http://localhost:3000",
                "http://127.0.0.1:3000",
            ],
        ),
        ai_runtime=runtime,
    )


app = _build()
