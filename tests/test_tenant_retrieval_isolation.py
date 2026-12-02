"""Phase 26.4 Stage 3: mandatory tenant isolation in retrieval.

Every test uses a temporary ChromaDB directory, deterministic synthetic
embeddings and a temporary, explicitly provisioned tenant database. No
production index, production database, checkpoint database or LLM is touched.

The isolation gate is open only for these temporary corpora
(``synthetic_corpus_gate()``); the production gate is asserted closed at the end.
"""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from conftest import TEST_TENANT_SUBJECT, provision_tenant_database

from backend.app.ai.runtime import AIRuntime
from backend.app.auth.models import TenantContext
from backend.app.embeddings import EmbeddedChunk
from backend.app.incidents.exceptions import TenantBoundaryError
from backend.app.mcp_server.exceptions import MCPToolError
from backend.app.mcp_server.server import MCPServer
from backend.app.mcp_server.tools import register_tools
from backend.app.rag.citation_validator import CitationValidator
from backend.app.rag.generator import RAGService
from backend.app.rag.models import (
    InvestigationReport,
    RetrievedEvidence,
    RootCauseHypothesis,
)
from backend.app.retrieval import (
    BM25SearchEngine,
    HybridSearchEngine,
    QueryValidationError,
    SemanticSearchEngine,
)
from backend.app.retrieval_scope import (
    PRODUCTION_ISOLATION_GATE,
    RetrievalTenantBoundaryError,
    TenantScopeError,
    synthetic_corpus_gate,
)
from backend.app.tenant_registry import (
    TENANT_KNOWLEDGE_EMPTY,
    TENANT_REGISTRY_UNAVAILABLE,
    TENANT_RETRIEVAL_NOT_READY,
    TenantReadinessGate,
    TenantRegistry,
    evaluate_tenant_readiness,
)
from backend.app.tenant_retrieval_settings import get_tenant_retrieval_settings_service
from backend.app.vectorstore import ChromaVectorStore

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

TENANT_A_ID = "tenant-a-01"
TENANT_B_ID = "tenant-b-02"
TENANT_C_ID = "tenant-c-03"
DIM = 4

A = TenantContext(tenant_id=TENANT_A_ID, actor_subject=TEST_TENANT_SUBJECT)
B = TenantContext(tenant_id=TENANT_B_ID, actor_subject=TEST_TENANT_SUBJECT)
C = TenantContext(tenant_id=TENANT_C_ID, actor_subject=TEST_TENANT_SUBJECT)


# --------------------------------------------------------------------------- #
# Fixtures and fakes
# --------------------------------------------------------------------------- #
def _provision_db(
    tmp_path: Path,
    *,
    statuses: dict[str, str] | None = None,
    present: set[str] | None = None,
    enable_retrieval: bool = True,
) -> Path:
    """Create a migrated database with the requested tenant rows and statuses."""
    statuses = statuses or {}
    present = present if present is not None else {TENANT_A_ID, TENANT_B_ID, TENANT_C_ID}
    first = next(iter(present))
    path = provision_tenant_database(tmp_path / "app.sqlite", tenant_id=first)
    connection = sqlite3.connect(str(path))
    try:
        for tenant_id in sorted(present):
            status = statuses.get(tenant_id, "active")
            row = connection.execute("SELECT 1 FROM tenants WHERE id = ?", (tenant_id,)).fetchone()
            if row is None:
                connection.execute(
                    "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
                    (tenant_id, status, datetime.now(timezone.utc).isoformat()),
                )
            else:
                connection.execute(
                    "UPDATE tenants SET status = ? WHERE id = ?", (status, tenant_id)
                )
            # Enable retrieval for test tenants by default.
            if enable_retrieval:
                connection.execute(
                    """
                    INSERT INTO tenant_retrieval_settings (
                        tenant_id, retrieval_enabled, updated_at, updated_by
                    )
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(tenant_id) DO UPDATE SET
                        retrieval_enabled = excluded.retrieval_enabled,
                        updated_at = excluded.updated_at,
                        updated_by = excluded.updated_by
                    """,
                    (tenant_id, 1, datetime.now(timezone.utc).isoformat(), "test"),
                )
        connection.commit()
    finally:
        connection.close()
    return path


def _normalized(n: int, dim: int = DIM, seed: int = 7) -> np.ndarray:
    rng = np.random.default_rng(seed)
    arr = rng.standard_normal((n, dim)).astype(np.float64)
    arr /= np.linalg.norm(arr, axis=1, keepdims=True)
    return arr.astype(np.float32)


class _MockModel:
    """Deterministic embedding double; the same vector for every query."""

    def __init__(self, vector: np.ndarray) -> None:
        self._vector = np.asarray(vector, dtype=np.float32)

    def get_sentence_embedding_dimension(self) -> int:
        return int(self._vector.shape[0])

    def encode(self, texts, **_: object) -> np.ndarray:
        return np.tile(self._vector, (len(texts), 1))


def _token_chunk(
    *,
    token_chunk_id: str,
    parent_chunk_id: str,
    doc_id: str,
    text: str,
    component: str = "api",
    category: str = "configuration",
) -> SimpleNamespace:
    return SimpleNamespace(
        token_chunk_id=token_chunk_id,
        parent_chunk_id=parent_chunk_id,
        parent_chunk_index=0,
        doc_id=doc_id,
        title=f"Title {token_chunk_id}",
        category=category,
        component=component,
        severity="high",
        source_type="synthetic",
        source_path=f"data/knowledge_base/{doc_id}.md",
        tokenizer_name="tok",
        tokenizer_revision="rev",
        token_count=len(text.split()),
        max_tokens=240,
        token_overlap=0,
        source_char_start=0,
        source_char_end=len(text),
        applies_to="fastapi",
        last_updated=None,
        related_documents=[],
        extra_metadata={},
        text=text,
    )


def _populate(
    store: ChromaVectorStore,
    tenant_id: str,
    rows: list[tuple[str, str, str, str]],
    *,
    seed: int = 7,
) -> np.ndarray:
    """Insert ``(chunk_local_id, doc_local_id, text, component)`` rows."""
    vectors = _normalized(len(rows), seed=seed)
    embedded: list[EmbeddedChunk] = []
    tokens: list[SimpleNamespace] = []
    for index, (chunk_id, doc_id, text, component) in enumerate(rows):
        embedded.append(
            EmbeddedChunk(
                token_chunk_id=chunk_id,
                parent_chunk_id=f"{doc_id}::parent",
                doc_id=doc_id,
                embedding=vectors[index],
            )
        )
        tokens.append(
            _token_chunk(
                token_chunk_id=chunk_id,
                parent_chunk_id=f"{doc_id}::parent",
                doc_id=doc_id,
                text=text,
                component=component,
            )
        )
    store.upsert(embedded, token_chunks=tokens, tenant_id=tenant_id)
    return vectors


A_ROWS = [
    ("chunk-0", "doc-1", "alpha database pool exhausted", "database"),
    ("chunk-1", "doc-1", "alpha networking latency spike", "network"),
    ("chunk-2", "doc-2", "alpha cache eviction storm", "cache"),
]
B_ROWS = [
    ("chunk-0", "doc-1", "beta database pool exhausted", "database"),
    ("chunk-1", "doc-2", "beta billing invoice failure", "billing"),
    ("chunk-2", "doc-3", "beta authentication token expiry", "auth"),
]


class _Corpus(SimpleNamespace):
    pass


@pytest.fixture()
def corpus(tmp_path: Path) -> _Corpus:
    db_path = _provision_db(tmp_path)
    store = ChromaVectorStore(persist_directory=tmp_path / "chroma", expected_dimension=DIM)
    vectors_a = _populate(store, TENANT_A_ID, A_ROWS, seed=7)
    _populate(store, TENANT_B_ID, B_ROWS, seed=11)
    registry = TenantRegistry(db_path)
    gate = synthetic_corpus_gate()
    settings_service = get_tenant_retrieval_settings_service(db_path)
    corpus = _Corpus(
        store=store,
        registry=registry,
        db_path=db_path,
        gate=gate,
        model=_MockModel(vectors_a[0]),
        tmp_path=tmp_path,
        settings_service=settings_service,
    )
    try:
        yield corpus
    finally:
        store.close()


def _semantic(corpus: _Corpus, *, gate=None, registry=None) -> SemanticSearchEngine:
    return SemanticSearchEngine(
        corpus.store,
        model=corpus.model,
        expected_dimension=DIM,
        isolation_gate=gate or corpus.gate,
        tenant_registry=corpus.registry if registry is None else registry,
        settings_service=corpus.settings_service,
    )


def _bm25(corpus: _Corpus, *, gate=None, registry=None) -> BM25SearchEngine:
    return BM25SearchEngine(
        corpus.store,
        isolation_gate=gate or corpus.gate,
        tenant_registry=corpus.registry if registry is None else registry,
        settings_service=corpus.settings_service,
    )


def _hybrid(corpus: _Corpus, *, gate=None, registry=None) -> HybridSearchEngine:
    registry = corpus.registry if registry is None else registry
    return HybridSearchEngine(
        semantic_engine=_semantic(corpus, gate=gate, registry=registry),
        bm25_engine=_bm25(corpus, gate=gate, registry=registry),
        store=corpus.store,
        isolation_gate=gate or corpus.gate,
        tenant_registry=registry,
        settings_service=corpus.settings_service,
    )


def _owners(results) -> set[str]:
    return {str(getattr(r, "metadata", {}).get("tenant_id")) for r in results}


def _prefixes(results) -> set[str]:
    return {str(r.chunk_id).split("#", 1)[0] for r in results}


# --------------------------------------------------------------------------- #
# 1-4. Semantic isolation
# --------------------------------------------------------------------------- #
def test_a_semantic_search_returns_only_a_documents(corpus) -> None:
    results = _semantic(corpus).search("pool exhausted", tenant=A, top_k=5)
    assert results
    assert _owners(results) == {TENANT_A_ID}
    assert _prefixes(results) == {TENANT_A_ID}


def test_b_semantic_search_returns_only_b_documents(corpus) -> None:
    results = _semantic(corpus).search("pool exhausted", tenant=B, top_k=5)
    assert results
    assert _owners(results) == {TENANT_B_ID}
    assert _prefixes(results) == {TENANT_B_ID}


def test_a_cannot_retrieve_b_exclusive_documents(corpus) -> None:
    engine = _semantic(corpus)
    # ``billing`` exists only in tenant B's corpus.
    assert engine.search("invoice", tenant=A, filters={"component": "billing"}) == []
    for result in engine.search("anything", tenant=A, top_k=10):
        assert result.doc_id != f"{TENANT_B_ID}#doc-2"
        assert result.metadata["tenant_id"] == TENANT_A_ID


def test_b_cannot_retrieve_a_exclusive_documents(corpus) -> None:
    engine = _semantic(corpus)
    assert engine.search("eviction", tenant=B, filters={"component": "cache"}) == []
    for result in engine.search("anything", tenant=B, top_k=10):
        assert result.doc_id != f"{TENANT_A_ID}#doc-2"
        assert result.metadata["tenant_id"] == TENANT_B_ID


# --------------------------------------------------------------------------- #
# 5. Metadata filtering happens inside Chroma, before top-k
# --------------------------------------------------------------------------- #
def test_chroma_filter_applies_before_top_k(corpus) -> None:
    engine = _semantic(corpus)
    results = engine.search("anything", tenant=A, top_k=1, filters={"component": "cache"})
    assert len(results) == 1
    assert results[0].chunk_id == f"{TENANT_A_ID}#chunk-2"
    assert results[0].metadata["tenant_id"] == TENANT_A_ID


def test_tenant_clause_is_combined_with_allowed_filters(corpus) -> None:
    engine = _semantic(corpus)
    results = engine.search("anything", tenant=A, top_k=5, category="configuration")
    assert results
    assert all(r.category == "configuration" for r in results)
    assert _owners(results) == {TENANT_A_ID}


# --------------------------------------------------------------------------- #
# 6. Tenantless records are excluded
# --------------------------------------------------------------------------- #
def _insert_legacy(store: ChromaVectorStore) -> None:
    vector = _normalized(1, seed=99)[0]
    store.collection.upsert(
        ids=["legacy-chunk-0"],
        embeddings=[vector.tolist()],
        documents=["legacy tenantless pool exhausted"],
        metadatas=[{"doc_id": "LEG-1", "title": "Legacy", "component": "database"}],
    )


def test_tenantless_records_are_excluded_from_semantic_search(corpus) -> None:
    _insert_legacy(corpus.store)
    results = _semantic(corpus).search("pool exhausted", tenant=A, top_k=10)
    assert results
    assert all(r.chunk_id != "legacy-chunk-0" for r in results)
    assert _owners(results) == {TENANT_A_ID}


# --------------------------------------------------------------------------- #
# 7. Ownership metadata mismatch raises
# --------------------------------------------------------------------------- #
class _MismatchedCollection:
    def query(self, **_kwargs):
        return {
            "ids": [[f"{TENANT_B_ID}#chunk-0"]],
            "documents": [["beta database pool exhausted"]],
            "metadatas": [[{"tenant_id": TENANT_B_ID, "doc_id": f"{TENANT_B_ID}#doc-1"}]],
            "distances": [[0.1]],
        }


class _MismatchedStore:
    expected_dimension = DIM

    def __init__(self) -> None:
        self.collection = _MismatchedCollection()

    def count(self) -> int:  # pragma: no cover - a query path must not use this
        raise AssertionError("global count used by retrieval")

    def count_tenant(self, tenant_id: str) -> int:
        return 1


def test_missing_or_mismatched_ownership_raises(tmp_path: Path) -> None:
    store = _MismatchedStore()
    registry = TenantRegistry(_provision_db(tmp_path, statuses={TENANT_A_ID: "active"}))
    settings_service = get_tenant_retrieval_settings_service(
        _provision_db(tmp_path, statuses={TENANT_A_ID: "active"})
    )
    engine = SemanticSearchEngine(
        store=store,
        model=_MockModel(np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)),
        expected_dimension=DIM,
        isolation_gate=synthetic_corpus_gate(),
        tenant_registry=registry,
        settings_service=settings_service,
    )
    with pytest.raises(RetrievalTenantBoundaryError):
        engine.search("pool", tenant=A)


def test_forged_tenant_filter_is_rejected(corpus) -> None:
    engine = _semantic(corpus)
    with pytest.raises(QueryValidationError):
        engine.search("pool", tenant=A, filters={"tenant_id": TENANT_B_ID})
    with pytest.raises(QueryValidationError):
        engine.search("pool", tenant=A, where={"tenant_id": TENANT_A_ID})


def test_unknown_filters_fail_closed(corpus) -> None:
    engine = _semantic(corpus)
    with pytest.raises(QueryValidationError):
        engine.search("pool", tenant=A, filters={"is_admin": True})
    with pytest.raises(QueryValidationError):
        _bm25(corpus).search("pool", tenant=A, filters={"tenant": TENANT_B_ID})


# --------------------------------------------------------------------------- #
# 10-13. BM25 isolation and tenant-local statistics
# --------------------------------------------------------------------------- #
def test_bm25_filters_candidates_before_scoring(corpus) -> None:
    engine = _bm25(corpus)
    assert engine.build_index(tenant=A) == len(A_ROWS)
    assert engine.search("billing invoice", tenant=A) == []
    results = engine.search("pool exhausted", tenant=A, top_k=5)
    assert results
    assert _owners(results) == {TENANT_A_ID}
    assert _prefixes(results) == {TENANT_A_ID}


def test_bm25_statistics_are_tenant_local(corpus) -> None:
    engine = _bm25(corpus)
    assert engine.build_index(tenant=A) == 3
    assert engine.build_index(tenant=B) == 3
    index_a = engine._indexes[TENANT_A_ID]
    index_b = engine._indexes[TENANT_B_ID]

    # Document frequencies come from each tenant's three documents only.
    assert index_a.idf["database"] == pytest.approx(np.log(1.0 + (3 - 1 + 0.5) / (1 + 0.5)))
    assert index_b.idf["database"] == pytest.approx(np.log(1.0 + (3 - 1 + 0.5) / (1 + 0.5)))
    # A tenant-exclusive term never enters the other tenant's vocabulary.
    assert "billing" not in index_a.idf
    assert "cache" not in index_b.idf
    # Average document length is computed per tenant corpus.
    assert index_a.avgdl == pytest.approx(float(index_a.doc_lengths.mean()))
    assert index_b.avgdl == pytest.approx(float(index_b.doc_lengths.mean()))


def test_bm25_top_k_contains_only_requested_tenant(corpus) -> None:
    engine = _bm25(corpus)
    engine.build_index(tenant=A)
    results = engine.search("alpha database cache", tenant=A, top_k=10)
    assert results
    assert len(results) <= len(A_ROWS)
    assert _owners(results) == {TENANT_A_ID}


def test_tenantless_records_are_excluded_from_bm25(corpus) -> None:
    _insert_legacy(corpus.store)
    engine = _bm25(corpus)
    engine.build_index(tenant=A)
    assert "legacy-chunk-0" not in engine._indexes[TENANT_A_ID].ids
    results = engine.search("legacy tenantless pool", tenant=A, top_k=10)
    assert all(r.chunk_id != "legacy-chunk-0" for r in results)


# --------------------------------------------------------------------------- #
# 14. Missing tenant performs no query
# --------------------------------------------------------------------------- #
class _NeverReadStore:
    expected_dimension = DIM

    def __init__(self) -> None:
        # ``_is_store`` probes attributes during construction only; queries are
        # what must fail here.
        self.collection = object()

    def count(self):  # pragma: no cover
        raise AssertionError("global count accessed without a tenant")

    def count_tenant(self, tenant_id):  # pragma: no cover
        raise AssertionError("tenant count accessed without a tenant")

    def get(self, *a, **kw):  # pragma: no cover
        raise AssertionError("global get accessed without a tenant")

    def get_tenant(self, *a, **kw):  # pragma: no cover
        raise AssertionError("tenant get accessed without a tenant")


def test_missing_tenant_context_performs_no_query() -> None:
    store = _NeverReadStore()
    model = _MockModel(np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32))
    semantic = SemanticSearchEngine(
        store=store, model=model, expected_dimension=DIM, isolation_gate=synthetic_corpus_gate()
    )
    bm25 = BM25SearchEngine(store=store, isolation_gate=synthetic_corpus_gate())
    hybrid = HybridSearchEngine(
        semantic_engine=semantic,
        bm25_engine=bm25,
        isolation_gate=synthetic_corpus_gate(),
    )
    for engine in (semantic, bm25, hybrid):
        with pytest.raises(TenantScopeError):
            engine.search("pool", tenant=None)
    with pytest.raises(TenantScopeError):
        bm25.build_index(tenant=None)


# --------------------------------------------------------------------------- #
# 15-17. Hybrid RRF, namespace and reranking isolation
# --------------------------------------------------------------------------- #
def test_hybrid_rrf_never_mixes_tenant_candidates(corpus) -> None:
    results = _hybrid(corpus).search("alpha database pool", tenant=A, top_k=10)
    assert results
    assert _owners(results) == {TENANT_A_ID}
    assert _prefixes(results) == {TENANT_A_ID}


def test_identical_local_ids_remain_isolated_by_namespace(corpus) -> None:
    engine = _hybrid(corpus)
    results_a = engine.search("database pool exhausted", tenant=A, top_k=10)
    results_b = engine.search("database pool exhausted", tenant=B, top_k=10)

    ids_a = {r.chunk_id for r in results_a}
    ids_b = {r.chunk_id for r in results_b}
    assert ids_a and ids_b
    assert ids_a.isdisjoint(ids_b)
    assert ids_a == {f"{TENANT_A_ID}#chunk-0", f"{TENANT_A_ID}#chunk-1", f"{TENANT_A_ID}#chunk-2"}
    # Both tenants have a local doc-1 and chunk-0; they never merge.
    assert {r.doc_id for r in results_a} & {r.doc_id for r in results_b} == set()
    assert all("#" in r.chunk_id for r in results_a + results_b)


class _RecordingReranker:
    def __init__(self) -> None:
        self.owners: set[str] = set()

    def rerank(self, query, candidates):
        self.owners.update(str(getattr(c, "metadata", {}).get("tenant_id")) for c in candidates)
        return list(candidates)


def test_reranking_receives_only_tenant_local_documents(corpus) -> None:
    engine = _hybrid(corpus)
    reranker = _RecordingReranker()
    engine.reranker = reranker
    results = engine.search("alpha database pool", tenant=A, top_k=5, rerank=True)
    assert results
    assert reranker.owners == {TENANT_A_ID}


def test_hybrid_backend_boundary_error_propagates(tmp_path: Path) -> None:
    class _ForeignEngine:
        def search(self, *_a, **_kw):
            return [
                SimpleNamespace(
                    chunk_id=f"{TENANT_B_ID}#chunk-0",
                    metadata={"tenant_id": TENANT_B_ID},
                    doc_id=f"{TENANT_B_ID}#doc-1",
                )
            ]

    class _EmptyEngine:
        def search(self, *_a, **_kw):
            return []

    class _MockStore:
        expected_dimension = 4

        def count_tenant(self, tenant_id: str) -> int:
            return 1

    registry = TenantRegistry(_provision_db(tmp_path, statuses={TENANT_A_ID: "active"}))
    settings_service = get_tenant_retrieval_settings_service(
        _provision_db(tmp_path, statuses={TENANT_A_ID: "active"})
    )
    store = _MockStore()
    hybrid = HybridSearchEngine(
        semantic_engine=_ForeignEngine(),
        bm25_engine=_EmptyEngine(),
        store=store,
        isolation_gate=synthetic_corpus_gate(),
        tenant_registry=registry,
        settings_service=settings_service,
    )
    with pytest.raises(TenantBoundaryError):
        hybrid.search("pool", tenant=A)


# --------------------------------------------------------------------------- #
# 18-19. Evidence and citation boundary
# --------------------------------------------------------------------------- #
class _NeverCalledProvider:
    provider_name = "fake"
    model = "fake-v1"

    def generate_structured(self, **_kw):
        raise AssertionError("no LLM call is expected")


def test_evidence_ownership_is_validated(corpus) -> None:
    service = RAGService(_hybrid(corpus), _NeverCalledProvider())
    foreign = {
        "chunk_id": f"{TENANT_B_ID}#chunk-0",
        "doc_id": f"{TENANT_B_ID}#doc-1",
        "chunk_text": "beta database pool exhausted",
        "metadata": {"tenant_id": TENANT_B_ID},
    }
    with pytest.raises(TenantBoundaryError):
        service.investigate_with_evidence("pool", [foreign], tenant=A)

    # A manually built evidence object cannot bypass ownership either.
    unowned = RetrievedEvidence(chunk_id=f"{TENANT_A_ID}#chunk-0", chunk_text="x")
    with pytest.raises(TenantBoundaryError):
        service.investigate_with_evidence("pool", [unowned], tenant=A)


def test_citations_cannot_reference_another_tenant(corpus) -> None:
    results = _hybrid(corpus).search("alpha database pool", tenant=A, top_k=5)
    assert results
    foreign_id = f"{TENANT_B_ID}#chunk-0"
    report = InvestigationReport(
        summary="foreign citation attempt",
        incident_category="database",
        evidence_status="sufficient",
        root_cause_hypotheses=[
            RootCauseHypothesis(
                title="pool",
                explanation="pool exhausted",
                supporting_chunk_ids=[foreign_id],
                evidence_strength="medium",
            )
        ],
    )
    validation = CitationValidator().validate(report, results)
    assert validation.valid is False
    assert foreign_id in validation.unknown_ids


# --------------------------------------------------------------------------- #
# 20. Concurrency
# --------------------------------------------------------------------------- #
def test_concurrent_tenants_do_not_mix_results(corpus) -> None:
    barrier = threading.Barrier(2, timeout=10)
    engines = {TENANT_A_ID: _hybrid(corpus), TENANT_B_ID: _hybrid(corpus)}
    outcomes: dict[str, list] = {}
    errors: list[BaseException] = []
    lock = threading.Lock()

    def run(tenant: TenantContext) -> None:
        try:
            barrier.wait()
            results = engines[tenant.tenant_id].search("database pool", tenant=tenant, top_k=5)
            with lock:
                outcomes[tenant.tenant_id] = results
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [
        threading.Thread(target=run, args=(A,)),
        threading.Thread(target=run, args=(B,)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)

    assert not errors, errors
    assert set(outcomes) == {TENANT_A_ID, TENANT_B_ID}
    assert _owners(outcomes[TENANT_A_ID]) == {TENANT_A_ID}
    assert _owners(outcomes[TENANT_B_ID]) == {TENANT_B_ID}


# --------------------------------------------------------------------------- #
# 21-22. Empty / legacy-only tenants
# --------------------------------------------------------------------------- #
def test_empty_tenant_corpus_returns_no_global_fallback(corpus) -> None:
    # Tenant C is active and provisioned but owns no records.
    semantic = _semantic(corpus).search("pool exhausted", tenant=C, top_k=5)
    bm25 = _bm25(corpus)
    assert bm25.build_index(tenant=C) == 0
    assert bm25.search("pool exhausted", tenant=C) == []
    hybrid = _hybrid(corpus).search("pool exhausted", tenant=C, top_k=5)
    assert semantic == []
    assert hybrid == []


def test_legacy_only_tenant_has_no_usable_knowledge(corpus) -> None:
    _insert_legacy(corpus.store)
    engine = _hybrid(corpus)
    assert engine.search("legacy tenantless pool", tenant=C, top_k=5) == []
    readiness = evaluate_tenant_readiness(
        C,
        registry=corpus.registry,
        store=corpus.store,
        gate_open=True,
        settings_service=corpus.settings_service,
    )
    assert readiness.ready is False
    assert readiness.reason == TENANT_KNOWLEDGE_EMPTY
    assert readiness.record_count == 0


# --------------------------------------------------------------------------- #
# 23-26. Lifecycle and readiness
# --------------------------------------------------------------------------- #
def test_inactive_tenant_cannot_retrieve(corpus) -> None:
    suspended = TenantRegistry(_provision_db(corpus.tmp_path, statuses={TENANT_A_ID: "suspended"}))
    semantic = _semantic(corpus, registry=suspended)
    bm25 = _bm25(corpus, registry=suspended)
    hybrid = _hybrid(corpus, registry=suspended)
    assert semantic.search("pool", tenant=A) == []
    assert bm25.build_index(tenant=A) == 0
    assert hybrid.search("pool", tenant=A) == []


def test_unknown_tenant_status_fails_closed(corpus) -> None:
    unknown = TenantRegistry(_provision_db(corpus.tmp_path, statuses={TENANT_B_ID: "quarantined"}))
    assert _semantic(corpus, registry=unknown).search("pool", tenant=B) == []


def test_active_tenant_retrieves_its_verified_records(corpus) -> None:
    results = _semantic(corpus, registry=corpus.registry).search(
        "pool exhausted", tenant=A, top_k=3
    )
    assert results
    assert _owners(results) == {TENANT_A_ID}


def test_per_tenant_readiness_is_accurate(corpus) -> None:
    ready = evaluate_tenant_readiness(
        A,
        registry=corpus.registry,
        store=corpus.store,
        gate_open=True,
        settings_service=corpus.settings_service,
    )
    assert ready.ready is True
    assert ready.active is True
    assert ready.status == "active"
    assert ready.record_count == len(A_ROWS)

    # The same store has B records, but they must not make C ready.
    empty = evaluate_tenant_readiness(
        C, registry=corpus.registry, store=corpus.store, gate_open=True
    )
    assert empty.ready is False
    assert empty.reason == TENANT_KNOWLEDGE_EMPTY

    # Production gate closed: ownership exists, retrieval is still closed.
    gated = evaluate_tenant_readiness(
        A, registry=corpus.registry, store=corpus.store, gate_open=False
    )
    assert gated.ready is False
    assert gated.reason == TENANT_RETRIEVAL_NOT_READY

    suspended_registry = TenantRegistry(
        _provision_db(corpus.tmp_path, statuses={TENANT_A_ID: "inactive"})
    )
    suspended = evaluate_tenant_readiness(
        A, registry=suspended_registry, store=corpus.store, gate_open=True
    )
    assert suspended.ready is False
    assert suspended.active is False


def test_synthetic_corpus_readiness_does_not_require_a_registry(corpus) -> None:
    readiness = evaluate_tenant_readiness(
        A,
        registry=None,
        store=corpus.store,
        gate_open=synthetic_corpus_gate().enabled,
    )

    assert readiness.ready is True
    assert readiness.record_count == len(A_ROWS)

    production_readiness = evaluate_tenant_readiness(
        A,
        registry=None,
        store=corpus.store,
        gate_open=False,
    )
    assert production_readiness.ready is False
    assert production_readiness.reason == TENANT_REGISTRY_UNAVAILABLE


def test_runtime_tenant_readiness_uses_tenant_records(corpus) -> None:
    readiness_gate = TenantReadinessGate(
        registry=corpus.registry,
        store=corpus.store,
        settings_service=corpus.settings_service,
        production_gate=synthetic_corpus_gate(),
    )
    runtime = AIRuntime(
        mode="live",
        provider=object(),
        store=corpus.store,
        retrieval_engine=object(),
        knowledge_chunks=corpus.store.count(),
        tenant_registry=corpus.registry,
        isolation_gate=synthetic_corpus_gate(),
        readiness_gate=readiness_gate,
    )
    assert runtime.tenant_ready(A) is True
    assert runtime.tenant_ready(C) is False

    production = AIRuntime(
        mode="live",
        provider=object(),
        store=corpus.store,
        retrieval_engine=object(),
        knowledge_chunks=corpus.store.count(),
        tenant_registry=corpus.registry,
        isolation_gate=PRODUCTION_ISOLATION_GATE,
    )
    assert production.tenant_ready(A) is False
    assert production.status()["retrieval_isolation"]["tenant_gate_open"] is False


# --------------------------------------------------------------------------- #
# 27. No ordinary query path uses an unfiltered read
# --------------------------------------------------------------------------- #
class _NoGlobalReadsStore:
    """Delegates only the tenant-scoped API; global reads are failures."""

    expected_dimension = DIM

    def __init__(self, store: ChromaVectorStore) -> None:
        self._store = store
        self.tenant_gets = 0
        self.tenant_counts = 0

    @property
    def collection(self):
        return self._store.collection

    def count(self):  # pragma: no cover - a query path must never reach this
        raise AssertionError("unfiltered global count used by retrieval")

    def get(self, *a, **kw):  # pragma: no cover
        raise AssertionError("unfiltered global get used by retrieval")

    def count_tenant(self, tenant_id: str) -> int:
        self.tenant_counts += 1
        return self._store.count_tenant(tenant_id)

    def get_tenant(self, *a, **kw):
        self.tenant_gets += 1
        return self._store.get_tenant(*a, **kw)


def test_query_paths_never_invoke_unfiltered_reads(corpus) -> None:
    guarded = _NoGlobalReadsStore(corpus.store)
    model = _MockModel(np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32))
    gate = synthetic_corpus_gate()
    semantic = SemanticSearchEngine(
        store=guarded,
        model=model,
        expected_dimension=DIM,
        isolation_gate=gate,
        tenant_registry=corpus.registry,
        settings_service=corpus.settings_service,
    )
    bm25 = BM25SearchEngine(
        store=guarded,
        isolation_gate=gate,
        tenant_registry=corpus.registry,
        settings_service=corpus.settings_service,
    )
    hybrid = HybridSearchEngine(
        semantic_engine=semantic,
        bm25_engine=bm25,
        store=guarded,
        isolation_gate=gate,
        tenant_registry=corpus.registry,
        settings_service=corpus.settings_service,
    )
    assert semantic.search("pool", tenant=A, top_k=3)
    assert bm25.build_index(tenant=A) == len(A_ROWS)
    assert bm25.search("pool", tenant=A, top_k=3)
    assert hybrid.search("pool", tenant=A, top_k=3)
    assert guarded.tenant_gets >= 1
    assert guarded.tenant_counts >= 1


# --------------------------------------------------------------------------- #
# 28-29. Gates and MCP remain closed
# --------------------------------------------------------------------------- #
def test_mcp_knowledge_search_remains_disabled() -> None:
    server = MCPServer("stage3-isolation")
    deps = SimpleNamespace(requires_authentication=False)
    register_tools(server, deps)
    tool = server._tool_manager._tools["search_knowledge_base"].fn
    with pytest.raises(MCPToolError):
        tool("pool exhausted")


def test_production_gate_remains_disabled() -> None:
    assert PRODUCTION_ISOLATION_GATE.enabled is False
    assert PRODUCTION_ISOLATION_GATE.closed is True
