from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from backend.app.auth.models import TenantContext
from backend.app.embeddings import EmbeddedChunk
from backend.app.retrieval import (
    HybridSearchEngine,
    HybridSearchResult,
)
from backend.app.retrieval.bm25_search import BM25SearchEngine
from backend.app.retrieval.semantic_search import SemanticSearchEngine
from backend.app.retrieval_scope import synthetic_corpus_gate
from backend.app.tenant_registry import TenantRegistry
from backend.app.vectorstore import ChromaVectorStore
from conftest import provision_tenant_database

pytestmark = pytest.mark.filterwarnings
TENANT = TenantContext("test-tenant-01", "test-operator")
TENANT_ID = TENANT.tenant_id
("ignore::DeprecationWarning")


def _make_registry(tmp_path: Path) -> TenantRegistry:
    """Create a temporary tenant registry for testing."""
    db_path = provision_tenant_database(tmp_path / "app.sqlite", tenant_id=TENANT_ID)
    return TenantRegistry(db_path)


def _make_semantic_engine(store, tmp_path: Path, model=None) -> SemanticSearchEngine:
    """Create a SemanticSearchEngine with a test registry."""
    registry = _make_registry(tmp_path)
    return SemanticSearchEngine(
        store,
        model=model,
        expected_dimension=4,
        isolation_gate=synthetic_corpus_gate(),
        tenant_registry=registry,
    )


def _make_bm25_engine(store, tmp_path: Path) -> BM25SearchEngine:
    """Create a BM25SearchEngine with a test registry."""
    registry = _make_registry(tmp_path)
    return BM25SearchEngine(
        store,
        isolation_gate=synthetic_corpus_gate(),
        tenant_registry=registry,
    )


def _make_hybrid_engine(store, tmp_path: Path, model=None) -> HybridSearchEngine:
    """Create a HybridSearchEngine with a test registry."""
    registry = _make_registry(tmp_path)
    return HybridSearchEngine(
        semantic_engine=_make_semantic_engine(store, tmp_path, model=model),
        bm25_engine=_make_bm25_engine(store, tmp_path),
        store=store,
        isolation_gate=synthetic_corpus_gate(),
        tenant_registry=registry,
    )


def _normalized_vectors(n: int, dim: int = 4, seed: int = 7) -> np.ndarray:
    rng = np.random.default_rng(seed)
    arr = rng.standard_normal((n, dim)).astype(np.float64)
    arr /= np.linalg.norm(arr, axis=1, keepdims=True)
    return arr.astype(np.float32)


def _populate(store: ChromaVectorStore, n: int = 6, dim: int = 4, seed: int = 7) -> np.ndarray:
    vectors = _normalized_vectors(n, dim, seed=seed)
    embedded = [
        EmbeddedChunk(
            token_chunk_id=f"chunk-{i}",
            parent_chunk_id=f"parent-{i}",
            doc_id=f"doc-{i % 2}",
            embedding=vectors[i],
        )
        for i in range(n)
    ]
    tokens = []
    for i in range(n):
        tokens.append(
            SimpleNamespace(
                token_chunk_id=f"chunk-{i}",
                parent_chunk_id=f"parent-{i}",
                parent_chunk_index=i,
                doc_id=f"doc-{i % 2}",
                title=f"Title {i}",
                category="configuration" if i % 2 == 0 else "networking",
                component="api" if i % 3 == 0 else "database",
                severity="high" if i % 2 == 0 else "medium",
                source_type="synthetic",
                source_path=f"data/knowledge_base/KB-00{i}.md",
                tokenizer_name="tok",
                tokenizer_revision="rev",
                token_count=10 + i,
                max_tokens=240,
                token_overlap=0,
                source_char_start=i * 100,
                source_char_end=i * 100 + 50,
                applies_to="fastapi",
                last_updated=None,
                related_documents=[],
                extra_metadata={},
                text=f"chunk text {i}",
            )
        )
    store.upsert(embedded, token_chunks=tokens, tenant_id=TENANT_ID)
    return vectors


class _MockModel:
    def __init__(self, vector: np.ndarray) -> None:
        self._vector = vector

    def get_sentence_embedding_dimension(self) -> int:
        return self._vector.shape[0]

    def encode(
        self,
        texts,
        batch_size=16,
        normalize_embeddings=True,
        convert_to_numpy=True,
        show_progress_bar=False,
    ):
        return np.tile(self._vector, (len(texts), 1))


def _make_engines(tmp_path: Path, seed: int = 7):
    store = ChromaVectorStore(persist_directory=tmp_path / "chroma", expected_dimension=4)
    vectors = _populate(store, n=6, dim=4, seed=seed)
    mock = _MockModel(vectors[0])
    semantic = _make_semantic_engine(store, tmp_path, model=mock)
    bm25 = _make_bm25_engine(store, tmp_path)
    bm25.build_index(tenant=TENANT)
    hybrid = _make_hybrid_engine(store, tmp_path, model=mock)
    return store, vectors, semantic, bm25, hybrid


def test_rrf_calculation(tmp_path: Path) -> None:
    store, vectors, semantic, bm25, hybrid = _make_engines(tmp_path)
    try:
        results = hybrid.search("chunk text 0", top_k=5, tenant=TENANT)
        assert results
        for r in results:
            expected = 0.0
            if r.semantic_rank is not None:
                expected += 1.0 / (60 + r.semantic_rank)
            if r.bm25_rank is not None:
                expected += 1.0 / (60 + r.bm25_rank)
            assert abs(r.rrf_score - expected) < 1e-12
    finally:
        store.close()


def test_deduplication(tmp_path: Path) -> None:
    store, vectors, semantic, bm25, hybrid = _make_engines(tmp_path)
    try:
        results = hybrid.search("chunk text 0", top_k=10, tenant=TENANT)
        ids = [r.chunk_id for r in results]
        assert len(ids) == len(set(ids))
    finally:
        store.close()


def test_stable_ids(tmp_path: Path) -> None:
    store, vectors, semantic, bm25, hybrid = _make_engines(tmp_path)
    try:
        r1 = hybrid.search("chunk text 0", top_k=3, tenant=TENANT)
        r2 = hybrid.search("chunk text 0", top_k=3, tenant=TENANT)
        assert [r.chunk_id for r in r1] == [r.chunk_id for r in r2]
    finally:
        store.close()


def test_ranking_order(tmp_path: Path) -> None:
    store, vectors, semantic, bm25, hybrid = _make_engines(tmp_path)
    try:
        results = hybrid.search("chunk text 0", top_k=5, tenant=TENANT)
        scores = [r.rrf_score for r in results]
        assert scores == sorted(scores, reverse=True)
    finally:
        store.close()


def test_missing_results_in_one_source(tmp_path: Path) -> None:
    store, vectors, semantic, bm25, hybrid = _make_engines(tmp_path)
    try:
        # Query vector only -> BM25 skipped.
        results = hybrid.search(vectors[0].tolist(), top_k=3, tenant=TENANT)
        assert len(results) > 0
        for r in results:
            assert r.bm25_rank is None
            assert r.semantic_rank is not None
    finally:
        store.close()


def test_metadata_filter_consistency(tmp_path: Path) -> None:
    store, vectors, semantic, bm25, hybrid = _make_engines(tmp_path)
    try:
        results = hybrid.search("chunk text 0", top_k=10, category="configuration", tenant=TENANT)
        assert all(r.category == "configuration" for r in results)
    finally:
        store.close()


def test_empty_search_results(tmp_path: Path) -> None:
    store = ChromaVectorStore(persist_directory=tmp_path / "chroma", expected_dimension=4)
    try:
        semantic = _make_semantic_engine(store, tmp_path)
        bm25 = _make_bm25_engine(store, tmp_path)
        bm25.build_index(tenant=TENANT)
        hybrid = _make_hybrid_engine(store, tmp_path)
        assert hybrid.search("anything", top_k=3, tenant=TENANT) == []
    finally:
        store.close()


def test_top_k_behavior(tmp_path: Path) -> None:
    store, vectors, semantic, bm25, hybrid = _make_engines(tmp_path)
    try:
        for k in (1, 2, 4):
            results = hybrid.search("chunk text 0", top_k=k, tenant=TENANT)
            assert len(results) <= k
    finally:
        store.close()


def test_score_preservation(tmp_path: Path) -> None:
    store, vectors, semantic, bm25, hybrid = _make_engines(tmp_path)
    try:
        sem_results = semantic.search("chunk text 0", top_k=5, tenant=TENANT)
        sem_map = {r.chunk_id: r for r in sem_results}
        bm25_results = bm25.search("chunk text 0", top_k=5, tenant=TENANT)
        bm25_map = {r.chunk_id: r for r in bm25_results}
        hybrid_results = hybrid.search("chunk text 0", top_k=5, tenant=TENANT)
        for r in hybrid_results:
            if r.chunk_id in sem_map:
                assert r.semantic_similarity == sem_map[r.chunk_id].similarity_score
            if r.chunk_id in bm25_map:
                assert r.bm25_score == bm25_map[r.chunk_id].bm25_score
    finally:
        store.close()


class _FakeReranker:
    def rerank(self, query, candidates):
        # Reverse order and assign scores.
        out = list(reversed(candidates))
        for i, c in enumerate(out):
            c.reranker_score = float(len(out) - i)
        return out


def test_reranker_integration(tmp_path: Path) -> None:
    store, vectors, semantic, bm25, hybrid = _make_engines(tmp_path)
    try:
        hybrid.reranker = _FakeReranker()
        results = hybrid.search("chunk text 0", top_k=3, rerank=True, tenant=TENANT)
        assert all(r.reranker_score is not None for r in results)
        # Scores descending.
        scores = [r.reranker_score for r in results]
        assert scores == sorted(scores, reverse=True)
    finally:
        store.close()


def test_document_diversity_cap(tmp_path: Path) -> None:
    """One document must not occupy the whole window when others also match."""
    store, vectors, semantic, bm25, hybrid = _make_engines(tmp_path)
    try:
        capped = hybrid.search("chunk text 0", top_k=4, max_chunks_per_document=2, tenant=TENANT)
        per_doc: dict[str, int] = {}
        for result in capped:
            per_doc[result.doc_id] = per_doc.get(result.doc_id, 0) + 1
        assert len(capped) == 4
        assert len(per_doc) == 2
        assert all(count <= 2 for count in per_doc.values())
        # Rank order and final ranks stay contiguous after selection.
        scores = [r.rrf_score for r in capped]
        assert scores == sorted(scores, reverse=True)
        assert [r.final_rank for r in capped] == list(range(1, len(capped) + 1))
    finally:
        store.close()


def test_diversity_cap_falls_back_when_window_cannot_fill(tmp_path: Path) -> None:
    """A single-document store still returns the full plain top-k."""
    store = ChromaVectorStore(persist_directory=tmp_path / "chroma", expected_dimension=4)
    try:
        vectors = _normalized_vectors(4, 4, seed=11)
        embedded = [
            EmbeddedChunk(
                token_chunk_id=f"only-{i}",
                parent_chunk_id=f"only-parent-{i}",
                doc_id="doc-only",
                embedding=vectors[i],
            )
            for i in range(4)
        ]
        tokens = [
            SimpleNamespace(
                token_chunk_id=f"only-{i}",
                parent_chunk_id=f"only-parent-{i}",
                parent_chunk_index=i,
                doc_id="doc-only",
                title=f"Only {i}",
                category="configuration",
                component="api",
                severity="high",
                source_type="synthetic",
                source_path="data/knowledge_base/KB-001.md",
                tokenizer_name="tok",
                tokenizer_revision="rev",
                token_count=10,
                max_tokens=240,
                token_overlap=0,
                source_char_start=i * 100,
                source_char_end=i * 100 + 50,
                applies_to="fastapi",
                last_updated=None,
                related_documents=[],
                extra_metadata={},
                text=f"only chunk {i}",
            )
            for i in range(4)
        ]
        store.upsert(embedded, token_chunks=tokens, tenant_id=TENANT_ID)
        mock = _MockModel(vectors[0])
        semantic = _make_semantic_engine(store, tmp_path, model=mock)
        bm25 = _make_bm25_engine(store, tmp_path)
        bm25.build_index(tenant=TENANT)
        hybrid = _make_hybrid_engine(store, tmp_path, model=mock)
        hybrid.max_chunks_per_document = 2
        results = hybrid.search("only chunk 0", top_k=4, tenant=TENANT)
        assert len(results) == 4
        scores = [r.rrf_score for r in results]
        assert scores == sorted(scores, reverse=True)
    finally:
        store.close()


def test_hybrid_result_type(tmp_path: Path) -> None:
    store, vectors, semantic, bm25, hybrid = _make_engines(tmp_path)
    try:
        results = hybrid.search("chunk text 0", top_k=2, tenant=TENANT)
        assert all(isinstance(r, HybridSearchResult) for r in results)
    finally:
        store.close()


def test_canonical_imports() -> None:
    from backend.app.retrieval import (
        BM25SearchEngine,
        CrossEncoderReranker,
        HybridSearchEngine,
        HybridSearchResult,
    )

    assert all(
        x is not None
        for x in (BM25SearchEngine, HybridSearchEngine, HybridSearchResult, CrossEncoderReranker)
    )
