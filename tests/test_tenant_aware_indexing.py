"""Phase 26.4 Stage 2: trusted tenant ownership during indexing and persistence.

Every test uses ``tmp_path``-backed ChromaDB storage, temporary migrated SQLite
databases with explicitly provisioned tenants, deterministic embedding doubles
and synthetic documents. No production index, production database, checkpoint
database or external LLM is touched.

The production retrieval gate stays closed throughout: this suite proves that
records are *written* with trustworthy ownership, not that they are served.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from conftest import provision_tenant_database
from pydantic import ValidationError

from backend.app.auth.models import TenantContext
from backend.app.embeddings import EmbeddedChunk
from backend.app.indexing import index_knowledge_base
from backend.app.indexing.__main__ import main as cli_main
from backend.app.indexing.tenant_preflight import IndexingTenantError, verify_indexing_target
from backend.app.ingestion import (
    MetadataValidationError,
    chunk_documents,
    ingest_knowledge_base,
    token_chunk_documents,
)
from backend.app.ingestion.models import DocumentChunk
from backend.app.ingestion.token_chunker import TokenDocumentChunk
from backend.app.mcp_server import create_dependencies, create_server
from backend.app.mcp_server.exceptions import MCPToolError
from backend.app.retrieval.semantic_search import SemanticSearchEngine
from backend.app.retrieval_scope import PRODUCTION_ISOLATION_GATE, synthetic_corpus_gate
from backend.app.tenant_namespace import (
    TenantNamespaceError,
    TenantOwnershipError,
    local_id_of,
    namespace_id,
    parse_namespaced_id,
    require_trusted_tenant_id,
)
from backend.app.vectorstore import ChromaVectorStore
from tests.ai_fakes import StubEmbeddingModel

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

TENANT_A = "tenant-a-01"
TENANT_B = "tenant-b-02"
NOW = datetime.now(timezone.utc).isoformat()
DIMENSION = 384

DOC_BODY = (
    "# Connection pool exhaustion\n\n"
    "FastAPI returns HTTP 500 when the database connection pool is exhausted.\n"
    "Inspect pool saturation and slow queries before raising the limit.\n\n"
    "## Symptoms\n\n"
    "Timeouts and 500 responses appear together under load.\n"
)


# --------------------------------------------------------------------------- #
# Fixtures and helpers
# --------------------------------------------------------------------------- #
def _provision(tmp_path: Path, *tenant_ids: str) -> Path:
    """Create a migrated database and explicitly provision every given tenant."""
    path = provision_tenant_database(tmp_path / "app.sqlite", tenant_id=tenant_ids[0])
    connection = sqlite3.connect(str(path))
    try:
        for tenant_id in tenant_ids[1:]:
            connection.execute(
                "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
                (tenant_id, "active", NOW),
            )
        connection.commit()
    finally:
        connection.close()
    return path


def _document(doc_id: str = "KB-001", extra_frontmatter: str = "") -> str:
    return (
        "---\n"
        f"id: {doc_id}\n"
        "title: Connection pool exhaustion\n"
        "category: database\n"
        "component: api\n"
        "severity: high\n"
        "tags: [database, pool]\n"
        "source_type: synthetic\n"
        f"{extra_frontmatter}"
        "---\n\n"
        f"{DOC_BODY}"
    )


def _knowledge_base(
    tmp_path: Path,
    *,
    directory: str = "kb",
    doc_id: str = "KB-001",
    extra_frontmatter: str = "",
) -> Path:
    kb = tmp_path / directory
    kb.mkdir(parents=True, exist_ok=True)
    (kb / f"{doc_id}.md").write_text(
        _document(doc_id, extra_frontmatter), encoding="utf-8"
    )
    return kb


def _store(tmp_path: Path) -> ChromaVectorStore:
    return ChromaVectorStore(
        persist_directory=tmp_path / "chroma", expected_dimension=DIMENSION
    )


def _index(kb: Path, store: ChromaVectorStore, tenant_id: str) -> Any:
    return index_knowledge_base(
        tenant_id=tenant_id,
        directory=kb,
        store=store,
        model=StubEmbeddingModel(),
    )


def _normalized_vector(seed: int = 0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    vector = rng.standard_normal(DIMENSION).astype(np.float64)
    return (vector / np.linalg.norm(vector)).astype(np.float32)


def _all_records(store: ChromaVectorStore) -> list[tuple[str, dict[str, Any]]]:
    payload = store.get(include=["metadatas"])
    return list(zip(payload["ids"], payload["metadatas"], strict=True))


class _QueryGuard:
    """Fails loudly if any vector query reaches the corpus."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.calls = 0

    def query(self, **kwargs: Any) -> Any:
        self.calls += 1
        raise AssertionError("no corpus query is expected while the gate is closed")

    def upsert(self, **kwargs: Any) -> Any:
        return self.inner.upsert(**kwargs)

    def count(self) -> int:
        return int(self.inner.count())


# --------------------------------------------------------------------------- #
# 1-2. Tenant identity is mandatory and validated
# --------------------------------------------------------------------------- #
def test_production_indexing_without_tenant_is_rejected(tmp_path: Path) -> None:
    kb = _knowledge_base(tmp_path)
    store = _store(tmp_path)
    try:
        with pytest.raises(TypeError):
            index_knowledge_base(directory=kb, store=store, model=StubEmbeddingModel())

        for missing in (None, "", "   "):
            with pytest.raises(TenantOwnershipError):
                index_knowledge_base(
                    tenant_id=missing,
                    directory=kb,
                    store=store,
                    model=StubEmbeddingModel(),
                )
        assert store.count() == 0
    finally:
        store.close()


@pytest.mark.parametrize(
    "tenant_id",
    ["tenant a", "tenant/a", "tenant.a", "-leading", "x" * 65, 123, ["tenant-a-01"]],
)
def test_invalid_tenant_id_is_rejected(tmp_path: Path, tenant_id: object) -> None:
    kb = _knowledge_base(tmp_path)
    store = _store(tmp_path)
    try:
        with pytest.raises(TenantOwnershipError):
            index_knowledge_base(
                tenant_id=tenant_id,  # type: ignore[arg-type]
                directory=kb,
                store=store,
                model=StubEmbeddingModel(),
            )
        assert store.count() == 0
    finally:
        store.close()


def test_dry_run_still_requires_a_tenant(tmp_path: Path) -> None:
    kb = _knowledge_base(tmp_path)
    with pytest.raises(TenantOwnershipError):
        index_knowledge_base(tenant_id=None, directory=kb, dry_run=True)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# 3-4. Provisioned-tenant preflight and successful indexing
# --------------------------------------------------------------------------- #
def test_cli_rejects_unknown_or_unprovisioned_tenant(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = _provision(tmp_path, TENANT_A)

    assert cli_main(["--db-path", str(db), "--tenant-id", TENANT_B]) == 1
    assert "not provisioned" in capsys.readouterr().err

    connection = sqlite3.connect(str(db))
    try:
        rows = connection.execute("SELECT id FROM tenants").fetchall()
    finally:
        connection.close()
    assert rows == [(TENANT_A,)], "preflight must never create a tenant"


def test_cli_requires_explicit_db_path_and_tenant_id() -> None:
    with pytest.raises(SystemExit) as missing_all:
        cli_main([])
    assert missing_all.value.code == 2

    with pytest.raises(SystemExit) as missing_tenant:
        cli_main(["--db-path", "app.sqlite"])
    assert missing_tenant.value.code == 2

    with pytest.raises(SystemExit) as missing_db:
        cli_main(["--tenant-id", TENANT_A])
    assert missing_db.value.code == 2


def test_cli_rejects_unmigrated_database(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plain = tmp_path / "plain.sqlite"
    sqlite3.connect(str(plain)).close()

    assert cli_main(["--db-path", str(plain), "--tenant-id", TENANT_A]) == 1
    assert "schema is not ready" in capsys.readouterr().err


def test_cli_rejects_tampered_migration_checksum(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = _provision(tmp_path, TENANT_A)
    connection = sqlite3.connect(str(db))
    try:
        connection.execute("UPDATE schema_migrations SET checksum = 'tampered' WHERE version = 1")
        connection.commit()
    finally:
        connection.close()

    assert cli_main(["--db-path", str(db), "--tenant-id", TENANT_A]) == 1
    assert "checksum mismatch" in capsys.readouterr().err


def test_verified_provisioned_tenant_indexes_successfully(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _provision(tmp_path, TENANT_A)
    kb = _knowledge_base(tmp_path)
    monkeypatch.setenv("OPSPILOT_CHROMA_DIR", str(tmp_path / "cli-chroma"))

    import backend.app.indexing.indexer as indexer

    monkeypatch.setattr(
        indexer, "_load_tokenizer", lambda **_: StubEmbeddingModel().tokenizer
    )

    assert (
        cli_main(
            [
                "--db-path",
                str(db),
                "--tenant-id",
                TENANT_A,
                "--knowledge-base",
                str(kb),
                "--dry-run",
            ]
        )
        == 0
    )
    output = json.loads(capsys.readouterr().out)
    assert output["tenant_id"] == TENANT_A
    assert output["dry_run"] is True
    assert output["documents"] == 1

    assert verify_indexing_target(db_path=db, tenant_id=TENANT_A) == TENANT_A

    store = _store(tmp_path)
    try:
        result = _index(kb, store, TENANT_A)
        assert result.tenant_id == TENANT_A
        assert result.upserted == result.token_chunks > 0
        assert store.count() == result.token_chunks
    finally:
        store.close()


def test_preflight_rejects_missing_database_file(tmp_path: Path) -> None:
    with pytest.raises(IndexingTenantError, match="not found"):
        verify_indexing_target(db_path=tmp_path / "missing.sqlite", tenant_id=TENANT_A)

    with pytest.raises(IndexingTenantError, match="required"):
        verify_indexing_target(db_path=None, tenant_id=TENANT_A)


# --------------------------------------------------------------------------- #
# 5-8. Trusted metadata and inheritance
# --------------------------------------------------------------------------- #
def test_every_record_has_top_level_trusted_tenant_metadata(tmp_path: Path) -> None:
    kb = _knowledge_base(tmp_path)
    store = _store(tmp_path)
    try:
        _index(kb, store, TENANT_A)
        records = _all_records(store)
        assert records
        for record_id, metadata in records:
            assert metadata["tenant_id"] == TENANT_A
            assert metadata["token_chunk_id"] == record_id
            assert record_id.startswith(f"{TENANT_A}#KB-001")
            assert metadata["doc_id"] == f"{TENANT_A}#KB-001"
            assert metadata["source_doc_id"] == "KB-001"
    finally:
        store.close()


def test_frontmatter_cannot_forge_tenant_ownership(tmp_path: Path) -> None:
    kb = _knowledge_base(
        tmp_path, extra_frontmatter="tenant_id: tenant-b-02\n"
    )
    store = _store(tmp_path)
    try:
        with pytest.raises(MetadataValidationError) as excinfo:
            ingest_knowledge_base(kb)
        assert "reserved" in str(excinfo.value)

        with pytest.raises(MetadataValidationError):
            _index(kb, store, TENANT_A)
        assert store.count() == 0
    finally:
        store.close()


def test_extra_metadata_cannot_supply_or_overwrite_tenant(tmp_path: Path) -> None:
    kb = _knowledge_base(tmp_path)
    model = StubEmbeddingModel()
    parents = chunk_documents(ingest_knowledge_base(kb))
    tokens = token_chunk_documents(parents, model.tokenizer)

    forged_chunk = dict(tokens[0].model_dump(), extra_metadata={"tenant_id": TENANT_B})
    with pytest.raises(ValidationError, match="reserved"):
        TokenDocumentChunk.model_validate(forged_chunk)

    forged_parent = dict(parents[0].model_dump(), extra_metadata={"tenant_id": TENANT_B})
    with pytest.raises(ValidationError, match="reserved"):
        DocumentChunk.model_validate(forged_parent)

    # A benign extra field is preserved opaquely, never flattened.
    store = _store(tmp_path)
    try:
        _index(kb, store, TENANT_A)
        metadata = _all_records(store)[0][1]
        assert metadata["tenant_id"] == TENANT_A
        assert "extra_metadata" not in metadata or isinstance(metadata["extra_metadata"], str)
    finally:
        store.close()


def test_parent_and_token_chunks_inherit_consistent_ownership(tmp_path: Path) -> None:
    kb = _knowledge_base(tmp_path)
    store = _store(tmp_path)
    try:
        _index(kb, store, TENANT_A)
        for record_id, metadata in _all_records(store):
            assert metadata["tenant_id"] == TENANT_A
            assert metadata["doc_id"].startswith(f"{TENANT_A}#")
            assert metadata["parent_chunk_id"].startswith(f"{TENANT_A}#")
            assert record_id.startswith(f"{TENANT_A}#{local_id_of(metadata['parent_chunk_id'])}")
            assert metadata["source_token_chunk_id"] == local_id_of(record_id)
            assert metadata["source_parent_chunk_id"] == local_id_of(
                metadata["parent_chunk_id"]
            )
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# 9-12. Collision safety, determinism and cross-tenant isolation
# --------------------------------------------------------------------------- #
def test_two_tenants_can_index_the_same_source_document(tmp_path: Path) -> None:
    store = _store(tmp_path)
    try:
        kb_a = _knowledge_base(tmp_path, directory="kb-a")
        kb_b = _knowledge_base(tmp_path, directory="kb-b")
        first = _index(kb_a, store, TENANT_A)
        second = _index(kb_b, store, TENANT_B)

        assert store.count() == first.token_chunks + second.token_chunks
        records = _all_records(store)
        by_tenant = {TENANT_A: 0, TENANT_B: 0}
        for _record_id, metadata in records:
            by_tenant[metadata["tenant_id"]] += 1
            assert metadata["source_doc_id"] == "KB-001"
        assert by_tenant == {TENANT_A: first.token_chunks, TENANT_B: second.token_chunks}
    finally:
        store.close()


def test_tenant_ids_do_not_collide(tmp_path: Path) -> None:
    store = _store(tmp_path)
    try:
        _index(_knowledge_base(tmp_path, directory="kb-a"), store, TENANT_A)
        _index(_knowledge_base(tmp_path, directory="kb-b"), store, TENANT_B)

        ids = [record_id for record_id, _ in _all_records(store)]
        assert len(ids) == len(set(ids))
        ids_a = {value for value in ids if value.startswith(f"{TENANT_A}#")}
        ids_b = {value for value in ids if value.startswith(f"{TENANT_B}#")}
        assert ids_a and ids_b and ids_a.isdisjoint(ids_b)
        assert {local_id_of(value) for value in ids_a} == {
            local_id_of(value) for value in ids_b
        }
    finally:
        store.close()


def test_reindexing_is_deterministic_and_does_not_double_prefix(tmp_path: Path) -> None:
    kb = _knowledge_base(tmp_path)
    store = _store(tmp_path)
    try:
        first = _index(kb, store, TENANT_A)
        before = _all_records(store)
        second = _index(kb, store, TENANT_A)
        after = _all_records(store)

        assert first.token_chunks == second.token_chunks
        assert store.count() == first.token_chunks
        assert after == before
        assert all(not record_id.startswith(f"{TENANT_A}#{TENANT_A}#") for record_id, _ in after)
    finally:
        store.close()


def test_tenant_a_indexing_cannot_overwrite_tenant_b(tmp_path: Path) -> None:
    store = _store(tmp_path)
    try:
        _index(_knowledge_base(tmp_path, directory="kb-b"), store, TENANT_B)
        b_records = [
            (record_id, metadata)
            for record_id, metadata in _all_records(store)
            if metadata["tenant_id"] == TENANT_B
        ]
        assert b_records

        _index(_knowledge_base(tmp_path, directory="kb-a"), store, TENANT_A)

        for record_id, metadata in b_records:
            current = store.get(ids=[record_id], include=["metadatas", "documents"])
            assert current["ids"] == [record_id]
            assert current["metadatas"][0] == metadata
            assert current["metadatas"][0]["tenant_id"] == TENANT_B

        # Presenting Tenant B's namespaced ID under Tenant A must fail closed.
        stolen = EmbeddedChunk(
            token_chunk_id=f"{TENANT_B}#KB-001::chunk::0000::tok::0000",
            parent_chunk_id=f"{TENANT_B}#KB-001::chunk::0000",
            doc_id=f"{TENANT_B}#KB-001",
            embedding=_normalized_vector(3),
        )
        with pytest.raises(TenantNamespaceError, match="different tenant"):
            store.upsert([stolen], tenant_id=TENANT_A)
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# 13-16. Write-API protections and forged ownership
# --------------------------------------------------------------------------- #
def test_unscoped_direct_chroma_upserts_are_rejected(tmp_path: Path) -> None:
    store = _store(tmp_path)
    try:
        embedded = EmbeddedChunk(
            token_chunk_id="KB-001::chunk::0000::tok::0000",
            parent_chunk_id="KB-001::chunk::0000",
            doc_id="KB-001",
            embedding=_normalized_vector(1),
        )
        with pytest.raises(TypeError):
            store.upsert([embedded])
        for missing in (None, "", "bad tenant"):
            with pytest.raises(TenantOwnershipError):
                store.upsert([embedded], tenant_id=missing)
        assert store.count() == 0
    finally:
        store.close()


def test_missing_trusted_ownership_fails_before_any_write(tmp_path: Path) -> None:
    store = _store(tmp_path)
    try:
        embedded = EmbeddedChunk(
            token_chunk_id="KB-001::chunk::0000::tok::0000",
            parent_chunk_id="KB-001::chunk::0000",
            doc_id="KB-001",
            embedding=_normalized_vector(2),
        )
        forged = SimpleNamespace(
            token_chunk_id=embedded.token_chunk_id,
            parent_chunk_id=embedded.parent_chunk_id,
            doc_id=embedded.doc_id,
            text="chunk text",
            extra_metadata={"tenant_id": TENANT_B},
        )
        with pytest.raises(TenantNamespaceError, match="reserved"):
            store.upsert([embedded], token_chunks=[forged], tenant_id=TENANT_A)
        assert store.count() == 0
    finally:
        store.close()


def test_multiple_write_paths_enforce_the_same_ownership_policy(tmp_path: Path) -> None:
    # Programmatic indexer.
    with pytest.raises(TypeError):
        index_knowledge_base(directory=_knowledge_base(tmp_path), model=StubEmbeddingModel())

    # Chroma store.
    store = _store(tmp_path)
    try:
        with pytest.raises(TypeError):
            store.upsert([])
    finally:
        store.close()

    # Operator CLI.
    with pytest.raises(SystemExit):
        cli_main([])

    # In-memory evaluation fixture.
    from backend.app.evaluation.offline import FixtureVectorStore

    with pytest.raises(TypeError):
        FixtureVectorStore().upsert([])


def test_embedding_artifact_cannot_establish_tenant_ownership(tmp_path: Path) -> None:
    source = (Path(__file__).resolve().parents[1] / "scripts" / "generate_embeddings.py").read_text(
        encoding="utf-8"
    )
    assert "ChromaVectorStore" not in source
    assert ".upsert(" not in source
    assert "tenant_id" not in EmbeddedChunk.__dataclass_fields__

    # An object carrying its own tenant_id is still written under the trusted
    # argument, because ownership never comes from the embedded record.
    store = _store(tmp_path)
    try:
        embedded = SimpleNamespace(
            token_chunk_id="KB-001::chunk::0000::tok::0000",
            parent_chunk_id="KB-001::chunk::0000",
            doc_id="KB-001",
            text="artifact text",
            embedding=_normalized_vector(4),
            tenant_id=TENANT_B,
        )
        store.upsert([embedded], tenant_id=TENANT_A)
        metadata = store.get(ids=[f"{TENANT_A}#KB-001::chunk::0000::tok::0000"])["metadatas"][0]
        assert metadata["tenant_id"] == TENANT_A
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# 17-20. Legacy protection, closed gate, no queries, MCP disabled
# --------------------------------------------------------------------------- #
def test_existing_legacy_records_remain_unchanged(tmp_path: Path) -> None:
    store = _store(tmp_path)
    try:
        legacy_id = "KB-001::chunk::0000::tok::0000"
        store.collection.upsert(
            ids=[legacy_id],
            embeddings=[_normalized_vector(5).tolist()],
            documents=["legacy tenantless record"],
            metadatas=[{"doc_id": "KB-001", "token_chunk_id": legacy_id}],
        )

        _index(_knowledge_base(tmp_path), store, TENANT_A)

        legacy = store.get(ids=[legacy_id], include=["metadatas", "documents"])
        assert legacy["ids"] == [legacy_id]
        assert legacy["metadatas"][0] == {"doc_id": "KB-001", "token_chunk_id": legacy_id}
        assert "tenant_id" not in legacy["metadatas"][0]
        assert legacy["documents"][0] == "legacy tenantless record"

        records = _all_records(store)
        assert store.count() == len(records)
        assert any(record_id == legacy_id for record_id, _ in records)
        assert all(
            "tenant_id" not in metadata
            for record_id, metadata in records
            if record_id == legacy_id
        )
    finally:
        store.close()


def test_production_retrieval_gate_remains_disabled() -> None:
    assert PRODUCTION_ISOLATION_GATE.enabled is False
    assert PRODUCTION_ISOLATION_GATE.closed is True
    assert synthetic_corpus_gate().enabled is True


def test_no_production_chroma_query_occurs(tmp_path: Path) -> None:
    store = _store(tmp_path)
    guard = _QueryGuard(store.collection)
    store.collection = guard  # type: ignore[assignment]
    try:
        _index(_knowledge_base(tmp_path), store, TENANT_A)
        assert guard.calls == 0

        engine = SemanticSearchEngine(
            store,
            model=StubEmbeddingModel(),
            expected_dimension=DIMENSION,
            isolation_gate=PRODUCTION_ISOLATION_GATE,
        )
        tenant = TenantContext(tenant_id=TENANT_A, actor_subject="operator")
        assert engine.search("database pool", tenant=tenant, top_k=3) == []
        assert guard.calls == 0
    finally:
        store.close()


def test_mcp_knowledge_search_remains_disabled(tmp_path: Path) -> None:
    deps = create_dependencies(db_path=str(tmp_path / "app.sqlite"))
    server = create_server(deps)
    tool = server._tool_manager._tools["search_knowledge_base"].fn

    with pytest.raises(MCPToolError, match="unavailable"):
        tool(query="database pool", top_k=3)


# --------------------------------------------------------------------------- #
# Canonical namespace helper (unit level)
# --------------------------------------------------------------------------- #
def test_namespace_format_is_unambiguous_and_idempotent() -> None:
    namespaced = namespace_id(TENANT_A, "KB-001::chunk::0000::tok::0000")
    assert namespaced == f"{TENANT_A}#KB-001::chunk::0000::tok::0000"
    assert parse_namespaced_id(namespaced) == (
        TENANT_A,
        "KB-001::chunk::0000::tok::0000",
    )
    assert namespace_id(TENANT_A, namespaced) == namespaced
    assert local_id_of(namespaced) == "KB-001::chunk::0000::tok::0000"

    # Legacy IDs are never mistaken for namespaced IDs.
    assert parse_namespaced_id("KB-001") is None
    assert parse_namespaced_id("KB-001::chunk::0000") is None

    with pytest.raises(TenantNamespaceError, match="different tenant"):
        namespace_id(TENANT_A, f"{TENANT_B}#KB-001")
    with pytest.raises(TenantOwnershipError):
        require_trusted_tenant_id("")
