"""Phase 26.4 Stage 1: mandatory tenant contract for retrieval.

Every test here uses temporary ChromaDB storage, deterministic embedding
doubles and in-process fakes. No production index, database or LLM is touched,
and no test relies on an ambient or inferred tenant: scope always arrives
through an explicit ``TenantContext`` argument.

The isolation gate is closed everywhere except where a test needs real ranking
over a temporary synthetic corpus (``synthetic_corpus_gate()``).
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from conftest import TEST_TENANT_SUBJECT, provision_tenant_database

from backend.app.agent.agent import OpsPilotAgent
from backend.app.agent.models import InvestigationRequest
from backend.app.auth.dependencies import has_minimum_role
from backend.app.auth.models import TenantContext
from backend.app.embeddings import EmbeddedChunk
from backend.app.error_safety import (
    MISSING_TENANT_CONTEXT,
    TENANT_BOUNDARY_VIOLATION,
    sanitize_exception,
)
from backend.app.incidents.service import IncidentService
from backend.app.mcp_server.exceptions import MCPToolError
from backend.app.mcp_server.server import MCPServer
from backend.app.mcp_server.tools import register_tools
from backend.app.orchestration.schemas import InvestigationStartRequest
from backend.app.orchestration.service import InvestigationOrchestrationService
from backend.app.rag.generator import RAGService
from backend.app.retrieval import (
    HybridSearchEngine,
    QueryValidationError,
    SemanticSearchEngine,
)
from backend.app.retrieval.bm25_search import BM25SearchEngine
from backend.app.retrieval.semantic_search import collect_filters
from backend.app.retrieval_scope import (
    PRODUCTION_ISOLATION_GATE,
    EvidenceTenantError,
    TenantScopeError,
    synthetic_corpus_gate,
)
from backend.app.tenant_registry import TenantRegistry
from backend.app.vectorstore import ChromaVectorStore

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

TENANT_A = "tenant-a-01"
TENANT_B = "tenant-b-02"
TENANT_ID = "test-tenant-01"
DIM = 4
CHUNKS = 3


def _context(tenant_id: str) -> TenantContext:
    return TenantContext(tenant_id=tenant_id, actor_subject=TEST_TENANT_SUBJECT)


A = _context(TENANT_A)
B = _context(TENANT_B)


# --- deterministic fakes ----------------------------------------------------


class _MockModel:
    """Deterministic embedding double: every text maps to the same vector."""

    def __init__(self, vector: np.ndarray) -> None:
        self._vector = np.asarray(vector, dtype=np.float32)

    def get_sentence_embedding_dimension(self) -> int:
        return int(self._vector.shape[0])

    def encode(self, texts, **_: object) -> np.ndarray:
        return np.tile(self._vector, (len(texts), 1))


class _CollectionSpy:
    """Counts vector queries instead of allowing silent corpus reads."""

    def __init__(self, spy: "StoreSpy") -> None:
        self._spy = spy

    def query(self, **kwargs):
        self._spy.vector_queries += 1
        return self._spy.store.collection.query(**kwargs)


class StoreSpy:
    """Temporary Chroma store that records every vector and lexical read."""

    def __init__(self, store: ChromaVectorStore) -> None:
        self.store = store
        self.vector_queries = 0
        self.corpus_reads = 0
        self.counts = 0

    @property
    def collection(self) -> _CollectionSpy:
        return _CollectionSpy(self)

    def count(self) -> int:
        self.counts += 1
        return self.store.count()

    def count_tenant(self, tenant_id: str) -> int:
        self.counts += 1
        return self.store.count_tenant(tenant_id)

    def get(self, *args, **kwargs):
        self.corpus_reads += 1
        return self.store.get(*args, **kwargs)

    def get_tenant(self, *args, **kwargs):
        self.corpus_reads += 1
        return self.store.get_tenant(*args, **kwargs)


class _NeverCalledProvider:
    """Fails loudly if any path reaches an LLM."""

    provider_name = "fake"
    model = "fake-v1"

    def generate_structured(self, **_: object):
        raise AssertionError("no LLM call is expected")


class _RaisingEngine:
    def __init__(self, exc: BaseException) -> None:
        self.exc = exc
        self.calls = 0

    def search(self, *_args, **_kwargs):
        self.calls += 1
        raise self.exc


class _RecordingEngine:
    def __init__(self, barrier: threading.Barrier | None = None) -> None:
        self.barrier = barrier
        self.calls: list[tuple[str, str]] = []
        self._lock = threading.Lock()

    def search(self, query, *, tenant, **_kwargs):
        with self._lock:
            self.calls.append((str(query), tenant.tenant_id))
        if self.barrier is not None:
            # Both invocations must be inside retrieval at the same time, so a
            # shared/global context would be observable here.
            self.barrier.wait(timeout=10)
        return []


def _populate(store: ChromaVectorStore, n: int = CHUNKS, dim: int = DIM) -> np.ndarray:
    rng = np.random.default_rng(7)
    vectors = rng.standard_normal((n, dim)).astype(np.float64)
    vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)
    embedded = [
        EmbeddedChunk(
            token_chunk_id=f"chunk-{i}",
            parent_chunk_id=f"parent-{i}",
            doc_id=f"doc-{i}",
            embedding=vectors[i].astype(np.float32),
        )
        for i in range(n)
    ]
    tokens = [
        SimpleNamespace(
            token_chunk_id=f"chunk-{i}",
            parent_chunk_id=f"parent-{i}",
            parent_chunk_index=i,
            doc_id=f"doc-{i}",
            title=f"Title {i}",
            category="configuration",
            component="api",
            severity="high",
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
        for i in range(n)
    ]
    # The open-gate control cases query as tenant A, so the temporary corpus is
    # owned by tenant A. Tenant filtering is mandatory in Stage 3, which is why
    # a Stage 1 corpus with no matching owner can no longer be observed.
    store.upsert(embedded, token_chunks=tokens, tenant_id=TENANT_A)
    return vectors


@pytest.fixture()
def corpus(tmp_path: Path):
    store = ChromaVectorStore(persist_directory=tmp_path / "chroma", expected_dimension=DIM)
    vectors = _populate(store)
    spy = StoreSpy(store)
    db_path = provision_tenant_database(tmp_path / "app.sqlite", tenant_id=TENANT_A)
    registry = TenantRegistry(db_path)
    try:
        yield SimpleNamespace(spy=spy, store=store, model=_MockModel(vectors[0]), registry=registry)
    finally:
        store.close()


def _semantic(corpus, gate=None) -> SemanticSearchEngine:
    return SemanticSearchEngine(
        corpus.spy,
        model=corpus.model,
        expected_dimension=DIM,
        tenant_registry=corpus.registry,
        **({} if gate is None else {"isolation_gate": gate}),
    )


def _bm25(corpus, gate=None) -> BM25SearchEngine:
    return BM25SearchEngine(
        corpus.spy,
        tenant_registry=corpus.registry,
        **({} if gate is None else {"isolation_gate": gate}),
    )


def _hybrid(corpus, gate=None) -> HybridSearchEngine:
    return HybridSearchEngine(
        semantic_engine=_semantic(corpus),
        bm25_engine=_bm25(corpus),
        store=corpus.spy,
        tenant_registry=corpus.registry,
        **({} if gate is None else {"isolation_gate": gate}),
    )


def _agent(engine, **kwargs) -> OpsPilotAgent:
    return OpsPilotAgent(
        retrieval_engine=engine,
        llm_provider=_NeverCalledProvider(),
        in_memory=True,
        **kwargs,
    )


# 1. Semantic search without tenant context fails.
def test_semantic_search_without_tenant_context_fails(corpus) -> None:
    engine = _semantic(corpus)
    with pytest.raises(TypeError):
        engine.search("pool exhausted")  # type: ignore[call-arg]
    with pytest.raises(TenantScopeError):
        engine.search("pool exhausted", tenant=None)  # type: ignore[arg-type]
    assert corpus.spy.vector_queries == 0


# 2. BM25 search without tenant context fails.
def test_bm25_search_without_tenant_context_fails(corpus) -> None:
    engine = _bm25(corpus)
    with pytest.raises(TypeError):
        engine.search("pool exhausted")  # type: ignore[call-arg]
    with pytest.raises(TenantScopeError):
        engine.search("pool exhausted", tenant="tenant-a-01")  # type: ignore[arg-type]
    assert corpus.spy.vector_queries == 0
    assert corpus.spy.corpus_reads == 0


# 3. Hybrid search without tenant context fails.
def test_hybrid_search_without_tenant_context_fails(corpus) -> None:
    engine = _hybrid(corpus)
    with pytest.raises(TypeError):
        engine.search("pool exhausted")  # type: ignore[call-arg]
    with pytest.raises(TenantScopeError):
        engine.search("pool exhausted", tenant=None)  # type: ignore[arg-type]
    assert corpus.spy.vector_queries == 0
    assert corpus.spy.corpus_reads == 0


# 4. RAG investigate without tenant context fails.
def test_rag_investigate_without_tenant_context_fails(corpus) -> None:
    service = RAGService(_hybrid(corpus), _NeverCalledProvider())
    with pytest.raises(TypeError):
        service.investigate("pool exhausted")  # type: ignore[call-arg]
    with pytest.raises(TenantScopeError):
        service.investigate("pool exhausted", tenant=None)  # type: ignore[arg-type]
    result = service.investigate("pool exhausted", tenant=A)
    assert result.generation_status == "insufficient_evidence"
    assert result.retrieved_evidence == []
    assert corpus.spy.vector_queries == 0


# 5. Agent investigation without tenant context fails.
def test_agent_investigation_without_tenant_context_fails(corpus) -> None:
    agent = _agent(_hybrid(corpus))
    request = InvestigationRequest(question="pool exhausted")
    try:
        with pytest.raises(TypeError):
            agent.investigate(request)  # type: ignore[call-arg]
        with pytest.raises(TenantScopeError):
            agent.investigate(request, tenant="tenant-a-01")  # type: ignore[arg-type]
    finally:
        agent.close()
    assert corpus.spy.vector_queries == 0


class _StubAgent:
    checkpointer = None

    def __init__(self) -> None:
        self.investigate_calls: list[dict] = []
        self.resume_calls: list[dict] = []

    def investigate(self, request, **kwargs):
        self.investigate_calls.append(dict(kwargs))
        return {
            "__interrupt__": [{"value": {"type": "approval"}}],
            "investigation_report": {
                "summary": "pool exhausted",
                "valid": True,
                "citation_valid": True,
                "generation_status": "success",
            },
            "execution_status": "pending",
        }

    def resume(self, **kwargs):
        self.resume_calls.append(dict(kwargs))
        return {
            "investigation_report": {
                "summary": "pool exhausted",
                "valid": True,
                "citation_valid": True,
                "generation_status": "success",
            },
            "execution_status": "completed",
        }


# 6. Orchestration passes verified tenant context to agent retrieval.
def test_orchestration_forwards_verified_tenant_to_agent(tmp_path: Path) -> None:
    path = provision_tenant_database(tmp_path / "app.sqlite", tenant_id=TENANT_A)
    service = IncidentService(db_path=path)
    stub = _StubAgent()
    orchestration = InvestigationOrchestrationService(incident_service=service, agent=stub)
    incident = service.create_incident(title="a outage", tenant=A)
    orchestration.start_investigation(
        incident.id, InvestigationStartRequest(logs="ERROR a"), tenant=A
    )
    assert stub.investigate_calls
    assert stub.investigate_calls[0]["tenant"] is A


# 7. Tenant A context cannot be replaced by client retrieval filters.
def test_client_filters_cannot_replace_tenant_context(corpus) -> None:
    engine = _semantic(corpus, gate=synthetic_corpus_gate())
    with pytest.raises(QueryValidationError):
        engine.search("pool exhausted", tenant=A, filters={"tenant_id": B.tenant_id})
    with pytest.raises(QueryValidationError):
        engine.search("pool exhausted", tenant=B, where={"tenant_id": A.tenant_id})
    assert corpus.spy.vector_queries == 0


# 8. Tenant B context cannot be supplied through an untrusted request body.
def test_tenant_cannot_be_supplied_through_request_body(corpus) -> None:
    request = InvestigationRequest(
        question="pool exhausted",
        retrieval_filters={"tenant_id": B.tenant_id},
    )

    # The verified tenant is the only scope retrieval observes; the forged value
    # stays an inert client filter echo.
    recorder = _RecordingEngine()
    agent = _agent(recorder)
    try:
        agent.investigate(request, tenant=A)
    finally:
        agent.close()
    assert recorder.calls == [("pool exhausted", TENANT_A)]

    # Against the real engines the forged filter is rejected before any read.
    agent = _agent(_hybrid(corpus))
    try:
        state = agent.investigate(request, tenant=A)
    finally:
        agent.close()
    assert corpus.spy.vector_queries == 0
    assert corpus.spy.corpus_reads == 0
    assert state["retrieval_results"] == []
    assert state["evidence_status"] == "insufficient"


# 9. `tenant_id` inside retrieval filters is rejected.
def test_tenant_id_filter_is_rejected() -> None:
    with pytest.raises(QueryValidationError):
        collect_filters({"tenant_id": TENANT_A})
    with pytest.raises(QueryValidationError):
        collect_filters({"tenant_id": None})


# 10. Unknown filter fields are rejected.
def test_unknown_filter_fields_are_rejected() -> None:
    with pytest.raises(QueryValidationError):
        collect_filters({"is_admin": True})
    with pytest.raises(QueryValidationError):
        collect_filters(None, legacy_scope="shared")


# 11. Unknown filter fields do not become unfiltered queries.
def test_rejected_filters_never_become_unfiltered_query(corpus) -> None:
    engine = _semantic(corpus, gate=synthetic_corpus_gate())
    for bad_filter in ({"is_admin": True}, {"tenant_id": TENANT_B}, "not-a-mapping"):
        with pytest.raises(QueryValidationError):
            engine.search("pool exhausted", tenant=A, filters=bad_filter)
    assert corpus.spy.vector_queries == 0

    # Control: an allowlisted filter is honoured and still issues one query.
    engine.search("pool exhausted", tenant=A, filters={"component": "api"})
    assert corpus.spy.vector_queries == 1


# 12. Arbitrary kwargs cannot overwrite tenant scope.
def test_arbitrary_kwargs_cannot_overwrite_tenant_scope(corpus) -> None:
    service = RAGService(_hybrid(corpus), _NeverCalledProvider())
    # The keyword-merging surface that used to widen filters is gone entirely.
    with pytest.raises(TypeError):
        service.investigate("pool exhausted", tenant=A, component="api")  # type: ignore[call-arg]

    # A scope-shaped filter is rejected below and degrades to the existing
    # insufficient-evidence response, never to an expanded query.
    response = service.investigate("pool exhausted", tenant=A, filters={"tenant_id": B.tenant_id})
    assert response.generation_status in {"retrieval_error", "insufficient_evidence"}
    assert response.retrieved_evidence == []
    assert corpus.spy.vector_queries == 0
    assert corpus.spy.corpus_reads == 0


# 13. ChromaDB query is never executed while the isolation gate is disabled.
def test_disabled_gate_never_queries_chromadb(corpus) -> None:
    engine = _semantic(corpus)
    assert engine.isolation_gate.closed
    assert engine.search("chunk text 0", tenant=A) == []
    assert corpus.spy.vector_queries == 0

    # Control: the same spy records a query when the gate is explicitly opened.
    open_engine = _semantic(corpus, gate=synthetic_corpus_gate())
    assert open_engine.search("chunk text 0", tenant=A)
    assert corpus.spy.vector_queries == 1


# 14. BM25 does not call global store.get while the isolation gate is disabled.
def test_disabled_gate_never_loads_bm25_corpus(corpus) -> None:
    engine = _bm25(corpus)
    assert engine.isolation_gate.closed
    assert engine.build_index(tenant=A) == 0
    assert engine.search("chunk text 0", tenant=A) == []
    assert corpus.spy.corpus_reads == 0

    # Control: opening the gate for a temporary corpus loads it exactly once.
    open_engine = _bm25(corpus, gate=synthetic_corpus_gate())
    assert open_engine.build_index(tenant=A) == CHUNKS
    assert corpus.spy.corpus_reads == 1


# 15. Hybrid fallback cannot retry without tenant scope.
def test_hybrid_does_not_retry_without_tenant_scope(tmp_path: Path) -> None:
    semantic = _RaisingEngine(TenantScopeError("tenant context is required"))
    bm25 = _RecordingEngine()
    db_path = provision_tenant_database(tmp_path / "app.sqlite", tenant_id=TENANT_A)
    registry = TenantRegistry(db_path)

    class _MockStore:
        expected_dimension = 4

        def count_tenant(self, tenant_id: str) -> int:
            return 1

    store = _MockStore()
    hybrid = HybridSearchEngine(
        semantic_engine=semantic,
        bm25_engine=bm25,
        store=store,
        isolation_gate=synthetic_corpus_gate(),
        tenant_registry=registry,
    )
    with pytest.raises(TenantScopeError):
        hybrid.search("pool exhausted", tenant=A)
    assert semantic.calls == 1
    assert bm25.calls == []

    invalid = _RaisingEngine(QueryValidationError("unsupported filter field"))
    db_path2 = provision_tenant_database(tmp_path / "app2.sqlite", tenant_id=TENANT_A)
    registry2 = TenantRegistry(db_path2)

    class _MockStore2:
        expected_dimension = 4

        def count_tenant(self, tenant_id: str) -> int:
            return 1

    store2 = _MockStore2()
    hybrid = HybridSearchEngine(
        semantic_engine=_RecordingEngine(),
        bm25_engine=invalid,
        store=store2,
        isolation_gate=synthetic_corpus_gate(),
        tenant_registry=registry2,
    )
    with pytest.raises(QueryValidationError):
        hybrid.search("pool exhausted", tenant=A)


# 16. Valid TenantContext receives an explicit insufficient-evidence result.
def test_valid_tenant_receives_explicit_insufficient_evidence(corpus) -> None:
    engine = _hybrid(corpus)
    agent = _agent(engine)
    try:
        state = agent.investigate(InvestigationRequest(question="pool exhausted"), tenant=A)
    finally:
        agent.close()
    assert state["retrieval_results"] == []
    assert state["retrieval_metadata"]["retrieved_count"] == 0
    assert state["evidence_status"] == "insufficient"
    assert corpus.spy.vector_queries == 0
    assert corpus.spy.corpus_reads == 0


def _evidence(tenant_id: str | None) -> dict:
    metadata = {} if tenant_id is None else {"tenant_id": tenant_id}
    return {
        "chunk_id": "chunk-1",
        "doc_id": "doc-1",
        "chunk_text": "connection pool exhausted",
        "metadata": metadata,
    }


# 17. Evidence missing tenant ownership is rejected.
def test_evidence_without_tenant_ownership_is_rejected(corpus) -> None:
    service = RAGService(_hybrid(corpus), _NeverCalledProvider())
    with pytest.raises(EvidenceTenantError):
        service.investigate_with_evidence("pool exhausted", [_evidence(None)], tenant=A)
    with pytest.raises(TypeError):
        service.investigate_with_evidence("pool exhausted", [_evidence(TENANT_A)])  # type: ignore[call-arg]

    # Control: properly owned evidence is accepted and reaches citation
    # validation (the deterministic provider double then fails generation, which
    # is a provider error, not an ownership rejection).
    response = service.investigate_with_evidence("pool exhausted", [_evidence(TENANT_A)], tenant=A)
    assert len(response.retrieved_evidence) == 1
    assert response.generation_status != "success"


# 18. Evidence with a different tenant ID is rejected.
def test_evidence_from_another_tenant_is_rejected(corpus) -> None:
    service = RAGService(_hybrid(corpus), _NeverCalledProvider())
    with pytest.raises(EvidenceTenantError):
        service.investigate_with_evidence("pool exhausted", [_evidence(TENANT_B)], tenant=A)
    with pytest.raises(EvidenceTenantError):
        service.investigate_with_evidence(
            "pool exhausted", [_evidence(TENANT_A), _evidence(TENANT_B)], tenant=A
        )


# 19. Two concurrent graph invocations preserve separate tenant contexts.
def test_concurrent_graph_invocations_keep_separate_tenants(corpus) -> None:
    barrier = threading.Barrier(2, timeout=10)
    engine = _RecordingEngine(barrier=barrier)
    agent = _agent(engine)
    errors: list[BaseException] = []

    def run(tenant: TenantContext, thread_id: str) -> None:
        try:
            agent.investigate(
                InvestigationRequest(question=f"pool exhausted for {tenant.tenant_id}"),
                tenant=tenant,
                thread_id=thread_id,
            )
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [
        threading.Thread(target=run, args=(A, "thread-a")),
        threading.Thread(target=run, args=(B, "thread-b")),
    ]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
    finally:
        agent.close()

    assert not errors, errors
    assert sorted(engine.calls) == [
        (f"pool exhausted for {TENANT_A}", TENANT_A),
        (f"pool exhausted for {TENANT_B}", TENANT_B),
    ]


# 20. Tenant identity is not written to graph checkpoint state by this change.
def test_tenant_identity_is_not_persisted_in_checkpoint(corpus) -> None:
    agent = _agent(_hybrid(corpus))
    try:
        agent.investigate(
            InvestigationRequest(question="pool exhausted"),
            tenant=A,
            thread_id="checkpoint-thread",
        )
        checkpointer = agent.checkpointer
        config = {"configurable": {"thread_id": "checkpoint-thread"}}
        saved = checkpointer.get_tuple(config)
    finally:
        agent.close()

    assert saved is not None
    payload = json.dumps(saved.checkpoint, default=str)
    assert TENANT_A not in payload
    assert A.actor_subject not in payload
    channel_values = saved.checkpoint.get("channel_values") or {}
    assert "tenant" not in channel_values
    assert "tenant_context" not in channel_values


# 21. MCP `search_knowledge_base` remains fail-closed.
def test_mcp_knowledge_search_remains_disabled() -> None:
    server = MCPServer("contract-test")
    deps = SimpleNamespace(requires_authentication=False)
    register_tools(server, deps)
    tool = server._tool_manager._tools["search_knowledge_base"].fn
    with pytest.raises(MCPToolError):
        tool("pool exhausted")


# 22. Existing viewer/operator RBAC remains unchanged.
def test_viewer_operator_rbac_is_unchanged() -> None:
    assert has_minimum_role(["viewer"], "viewer") is True
    assert has_minimum_role(["viewer"], "operator") is False
    assert has_minimum_role(["operator"], "viewer") is True
    assert has_minimum_role(["operator"], "admin") is False
    assert has_minimum_role(["admin"], "operator") is True
    assert has_minimum_role(["admin", "viewer"], "operator") is True


# 23. Existing sanitized error responses remain intact.
def test_sanitized_tenant_errors_are_unchanged() -> None:
    missing = sanitize_exception(
        TenantScopeError(f"tenant {TENANT_A} is not allowed"), stage="retrieval"
    )
    assert missing.code == MISSING_TENANT_CONTEXT
    assert missing.as_text() == MISSING_TENANT_CONTEXT
    assert TENANT_A not in json.dumps(missing.as_metadata())

    mismatch = sanitize_exception(
        EvidenceTenantError(f"evidence owned by {TENANT_B}"), stage="evidence"
    )
    assert mismatch.code == TENANT_BOUNDARY_VIOLATION
    assert TENANT_B not in json.dumps(mismatch.as_metadata())

    assert PRODUCTION_ISOLATION_GATE.closed


# 24. Regression: injected engines must still expose the store to the
# readiness gate. The production runtime constructs the hybrid engine from
# prebuilt semantic/BM25 engines without a separate ``store`` argument; before
# this fix every tenant looked like it had an empty corpus, so retrieval
# returned [] even with an open gate.
def test_hybrid_derives_store_from_injected_engines() -> None:
    from backend.app.retrieval.hybrid_search import HybridSearchEngine

    store = SimpleNamespace()
    semantic = SimpleNamespace(store=store)
    bm25 = SimpleNamespace(store=store)
    hybrid = HybridSearchEngine(semantic_engine=semantic, bm25_engine=bm25)
    assert hybrid.store is store
    assert hybrid.readiness_gate.store is store
