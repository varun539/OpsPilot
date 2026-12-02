"""BM25 keyword retrieval over the persisted OpsPilot ChromaDB collection.

This module builds a small in-memory lexical index from the chunks stored in
ChromaDB. It performs no embedding generation and downloads no model weights.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from backend.app.auth.models import TenantContext
from backend.app.retrieval_scope import (
    PRODUCTION_ISOLATION_GATE,
    RetrievalIsolationGate,
    require_metadata_owner,
    require_tenant_scope,
)
from backend.app.tenant_registry import TenantReadinessGate, TenantRegistry, require_active_tenant
from backend.app.vectorstore import ChromaVectorStore

from .models import SearchResult
from .semantic_search import collect_filters, metadata_matches

# A conservative tokenizer: keep alphanumerics and underscores together so
# identifiers such as ``connection_pool``, ``asyncpg`` and ``JWT`` survive.
# Hyphenated/dotted technical identifiers are split on the separator but the
# individual parts are retained, which is a reasonable BM25 compromise.
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")


def tokenize(text: Any) -> list[str]:
    if text is None:
        return []
    return [t.lower() for t in _TOKEN_RE.findall(str(text))]


DEFAULT_K1 = 1.5
DEFAULT_B = 0.75


class BM25SearchError(RuntimeError):
    """Raised when BM25 retrieval cannot be performed."""


@dataclass
class _TenantIndex:
    """BM25 statistics computed from exactly one tenant's corpus."""

    tenant_id: str
    ids: list[str] = field(default_factory=list)
    documents: list[str] = field(default_factory=list)
    metadatas: list[dict[str, Any]] = field(default_factory=list)
    tokens: list[list[str]] = field(default_factory=list)
    doc_lengths: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype=np.float64))
    avgdl: float = 1.0
    idf: dict[str, float] = field(default_factory=dict)

    @property
    def size(self) -> int:
        return len(self.ids)


class BM25SearchEngine:
    """In-memory BM25 index with strictly tenant-local statistics.

    One shared engine may serve many tenants, but every tenant gets its own
    corpus, document lengths, average length and IDF table. A document from
    another organization therefore cannot influence this tenant's ranking, and
    the lexical index is never built from an unfiltered global ``get``.
    """

    def __init__(
        self,
        store: Any = None,
        vector_store: Any = None,
        chroma_store: Any = None,
        chroma: Any = None,
        persist_directory: Any = None,
        collection_name: str | None = None,
        k1: float = DEFAULT_K1,
        b: float = DEFAULT_B,
        isolation_gate: RetrievalIsolationGate | None = None,
        tenant_registry: TenantRegistry | None = None,
        settings_service: Any = None,
        **kwargs: Any,
    ) -> None:
        self.isolation_gate = (
            isolation_gate if isolation_gate is not None else PRODUCTION_ISOLATION_GATE
        )
        self.tenant_registry = tenant_registry
        self.store = store or vector_store or chroma_store or chroma
        self.persist_directory = persist_directory
        self.collection_name = collection_name
        self.k1 = float(k1)
        self.b = float(b)

        if self.store is None and persist_directory is not None:
            try:
                self.store = ChromaVectorStore(
                    persist_directory=persist_directory,
                    collection_name=collection_name or "opspilot_embeddings",
                )
            except Exception as exc:  # pragma: no cover - defensive
                raise BM25SearchError(f"failed to open store: {exc}") from exc

        self.readiness_gate = TenantReadinessGate(
            registry=tenant_registry,
            store=self.store,
            settings_service=settings_service,
            production_gate=self.isolation_gate,
        )

        # Index state: one isolated entry per tenant, built lazily.
        self._indexes: dict[str, _TenantIndex] = {}

    # ------------------------------------------------------------------ #
    # Index management
    # ------------------------------------------------------------------ #
    def _fetch_tenant(
        self, tenant: TenantContext
    ) -> tuple[list[str], list[str], list[dict[str, Any]]]:
        """Read only ``tenant``'s records through the tenant-scoped store API."""
        store = self.store
        if store is None:
            raise BM25SearchError("no vector store configured")
        get_tenant = getattr(store, "get_tenant", None)
        if not callable(get_tenant):
            # A store without tenant-scoped reads cannot build an isolated index.
            raise BM25SearchError("store does not support tenant-scoped reads")
        try:
            raw = get_tenant(tenant.tenant_id, include=["documents", "metadatas"])
        except Exception as exc:
            raise BM25SearchError("failed to read tenant records") from exc
        ids = list(raw.get("ids") or [])
        docs = list(raw.get("documents") or [])
        metas = list(raw.get("metadatas") or [])
        while len(docs) < len(ids):
            docs.append("")
        while len(metas) < len(ids):
            metas.append({})
        metas = [m or {} for m in metas]
        return ids, docs, metas

    @staticmethod
    def _statistics(
        tenant: TenantContext, ids: list[str], docs: list[str], metas: list[dict[str, Any]]
    ) -> _TenantIndex:
        """Compute BM25 statistics from the eligible tenant corpus only."""
        kept_ids: list[str] = []
        kept_docs: list[str] = []
        kept_metas: list[dict[str, Any]] = []
        kept_tokens: list[list[str]] = []
        for index, raw_id in enumerate(ids):
            metadata = metas[index] if index < len(metas) else {}
            # Missing ownership is never eligible for any tenant, even if a
            # store double ignored the tenant predicate.
            if metadata.get("tenant_id") != tenant.tenant_id:
                continue
            text = "" if index >= len(docs) or docs[index] is None else str(docs[index])
            kept_ids.append(str(raw_id))
            kept_docs.append(text)
            kept_metas.append(dict(metadata))
            kept_tokens.append(tokenize(text))

        index = _TenantIndex(tenant_id=tenant.tenant_id, ids=kept_ids, documents=kept_docs)
        index.metadatas = kept_metas
        index.tokens = kept_tokens
        if not kept_tokens:
            return index

        index.doc_lengths = np.asarray([len(t) for t in kept_tokens], dtype=np.float64)
        mean = float(index.doc_lengths.mean()) if index.doc_lengths.size else 0.0
        index.avgdl = mean if mean > 0.0 else 1.0

        # Document frequency over this tenant's documents only.
        df: dict[str, int] = {}
        for tokens in kept_tokens:
            for term in set(tokens):
                df[term] = df.get(term, 0) + 1

        n = len(kept_tokens)
        index.idf = {
            term: math.log(1.0 + (n - freq + 0.5) / (freq + 0.5))
            for term, freq in df.items()
        }
        return index

    def build_index(self, *, tenant: TenantContext) -> int:
        """Build (or rebuild) the index for exactly one tenant."""
        require_tenant_scope(tenant)
        if not self.readiness_gate.is_open(tenant):
            # Production default: no corpus read at all, not even per tenant.
            self._indexes.pop(tenant.tenant_id, None)
            return 0
        require_active_tenant(tenant, self.tenant_registry)
        ids, docs, metas = self._fetch_tenant(tenant)
        index = self._statistics(tenant, ids, docs, metas)
        self._indexes[tenant.tenant_id] = index
        return index.size

    def refresh(self, *, tenant: TenantContext) -> int:
        self._indexes.pop(tenant.tenant_id, None)
        return self.build_index(tenant=tenant)

    def _ensure_index(self, tenant: TenantContext) -> _TenantIndex:
        index = self._indexes.get(tenant.tenant_id)
        if index is None:
            self.build_index(tenant=tenant)
            index = self._indexes.get(tenant.tenant_id) or _TenantIndex(tenant_id=tenant.tenant_id)
        return index

    # ------------------------------------------------------------------ #
    # Scoring
    # ------------------------------------------------------------------ #
    def _score_one(self, query_tokens: list[str], index: _TenantIndex, idx: int) -> float:
        if not query_tokens:
            return 0.0
        tokens = index.tokens[idx]
        if not tokens:
            return 0.0
        tf_map: dict[str, int] = {}
        for t in tokens:
            tf_map[t] = tf_map.get(t, 0) + 1
        dl = float(index.doc_lengths[idx]) if index.doc_lengths.size else 0.0
        score = 0.0
        for term in query_tokens:
            if term not in index.idf:
                continue
            tf = tf_map.get(term, 0)
            if tf == 0:
                continue
            idf = index.idf[term]
            denom = tf + self.k1 * (1.0 - self.b + self.b * (dl / index.avgdl))
            score += idf * (tf * (self.k1 + 1.0)) / denom
        return float(score)

    def search(
        self,
        query: Any = None,
        *,
        tenant: TenantContext,
        top_k: int | None = None,
        k: int | None = None,
        n_results: int | None = None,
        limit: int | None = None,
        filters: Any = None,
        where: Any = None,
        doc_id: Any = None,
        category: Any = None,
        component: Any = None,
        severity: Any = None,
        parent_chunk_id: Any = None,
        title: Any = None,
        source_path: Any = None,
        **extra: Any,
    ) -> list[SearchResult]:
        require_tenant_scope(tenant)

        collected = collect_filters(
            filters=filters,
            where=where,
            doc_id=doc_id,
            category=category,
            component=component,
            severity=severity,
            parent_chunk_id=parent_chunk_id,
            title=title,
            source_path=source_path,
            **extra,
        )

        # Per-tenant readiness gate: global kill-switch + tenant lifecycle + indexed records.
        if not self.readiness_gate.is_open(tenant):
            # Production default: never touch the corpus.
            return []

        require_active_tenant(tenant, self.tenant_registry)
        index = self._ensure_index(tenant)

        # Resolve top-k.
        tk = top_k
        if tk is None:
            tk = k
        if tk is None:
            tk = n_results
        if tk is None:
            tk = limit
        if tk is None:
            tk = 5
        try:
            tk = int(tk)
        except (TypeError, ValueError):
            tk = 5
        if tk < 1:
            tk = 1

        # Query tokens. Support query text or a simple object with .text.
        if hasattr(query, "text") and not isinstance(query, str):
            query_text = getattr(query, "text")
        else:
            query_text = query
        q_tokens = tokenize(query_text)

        # Candidate selection happens *before* scoring. Ownership is checked
        # again here even though the index was built per tenant: a missing or
        # foreign owner can never enter the scoring set.
        candidates: list[int] = []
        for i, meta in enumerate(index.metadatas):
            if meta.get("tenant_id") != tenant.tenant_id:
                continue
            if metadata_matches(meta, collected):
                candidates.append(i)

        if not candidates or not q_tokens:
            return []

        scored: list[tuple[int, float]] = []
        for i in candidates:
            s = self._score_one(q_tokens, index, i)
            if s > 0.0:
                scored.append((i, s))

        # Sort by score desc, then id asc for stability.
        scored.sort(key=lambda x: (-x[1], index.ids[x[0]]))

        tk = min(tk, len(scored))
        out: list[SearchResult] = []
        for rank, (i, s) in enumerate(scored[:tk], start=1):
            meta = index.metadatas[i]
            # Assert result ownership before it can be returned or fused.
            require_metadata_owner(meta, tenant)

            def _g(key: str, default: Any = "") -> Any:
                return meta.get(key, default)

            token_count_raw = _g("token_count", 0)
            try:
                token_count = int(token_count_raw) if token_count_raw not in (None, "") else 0
            except (TypeError, ValueError):
                token_count = 0
            scs = _g("source_char_start", None)
            sce = _g("source_char_end", None)
            try:
                scs = int(scs) if scs not in (None, "") else None
            except (TypeError, ValueError):
                scs = None
            try:
                sce = int(sce) if sce not in (None, "") else None
            except (TypeError, ValueError):
                sce = None

            out.append(
                SearchResult(
                    chunk_id=str(index.ids[i]),
                    parent_chunk_id=str(_g("parent_chunk_id", "")),
                    doc_id=str(_g("doc_id", "")),
                    title=str(_g("title", "")),
                    category=str(_g("category", "")),
                    component=str(_g("component", "")),
                    severity=str(_g("severity", "")),
                    source_path=str(_g("source_path", "")),
                    chunk_text=index.documents[i],
                    cosine_distance=None,
                    similarity_score=None,
                    bm25_score=float(s),
                    bm25_rank=rank,
                    tokenizer_name=str(_g("tokenizer_name", "")),
                    tokenizer_revision=str(_g("tokenizer_revision", "")),
                    token_count=token_count,
                    source_char_start=scs,
                    source_char_end=sce,
                    source_doc_id=str(_g("source_doc_id", "")),
                    source_chunk_id=str(_g("source_token_chunk_id", "")),
                    metadata=dict(meta),
                )
            )
        return out

    # Aliases.
    def search_query(self, *a: Any, **kw: Any) -> list[SearchResult]:
        return self.search(*a, **kw)

    def query(self, *a: Any, **kw: Any) -> list[SearchResult]:
        return self.search(*a, **kw)

    def __call__(self, *a: Any, **kw: Any) -> list[SearchResult]:
        return self.search(*a, **kw)

    @property
    def size(self) -> int:
        return sum(index.size for index in self._indexes.values())

    def close(self) -> None:
        pass


def _to_int(value: Any) -> int:
    if value in (None, ""):
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _to_optional_int(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


__all__ = [
    "BM25SearchEngine",
    "BM25SearchError",
    "tokenize",
]
