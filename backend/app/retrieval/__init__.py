"""Semantic, BM25, and hybrid retrieval over the OpsPilot ChromaDB collection.

Retrieval only: no RAG, LLM, or agent orchestration.
"""

from __future__ import annotations

from backend.app.retrieval_scope import (
    PRODUCTION_ISOLATION_GATE,
    RESERVED_SCOPE_FIELDS,
    TENANT_RETRIEVAL_NOT_READY,
    EvidenceTenantError,
    RetrievalIsolationGate,
    RetrievalTenantBoundaryError,
    TenantScopeError,
    require_evidence_owner,
    require_metadata_owner,
    require_result_owner,
    require_tenant_scope,
    synthetic_corpus_gate,
)

from .bm25_search import BM25SearchEngine
from .hybrid_search import HybridSearchEngine, HybridSearchResult
from .models import HybridResult, SearchResult
from .reranker import CrossEncoderReranker
from .semantic_search import (
    ALLOWED_FILTER_FIELDS,
    QueryValidationError,
    SemanticSearchEngine,
    SemanticSearchError,
    build_tenant_where,
    build_where,
    collect_filters,
    metadata_matches,
    search,
    semantic_search,
)

__all__ = [
    "SearchResult",
    "HybridSearchResult",
    "HybridResult",
    "SemanticSearchEngine",
    "BM25SearchEngine",
    "HybridSearchEngine",
    "CrossEncoderReranker",
    "QueryValidationError",
    "SemanticSearchError",
    "ALLOWED_FILTER_FIELDS",
    "collect_filters",
    "build_where",
    "build_tenant_where",
    "metadata_matches",
    "semantic_search",
    "search",
    "TenantScopeError",
    "EvidenceTenantError",
    "RetrievalTenantBoundaryError",
    "RetrievalIsolationGate",
    "PRODUCTION_ISOLATION_GATE",
    "RESERVED_SCOPE_FIELDS",
    "TENANT_RETRIEVAL_NOT_READY",
    "require_tenant_scope",
    "require_evidence_owner",
    "require_metadata_owner",
    "require_result_owner",
    "synthetic_corpus_gate",
]
