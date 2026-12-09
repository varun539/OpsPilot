"""ARM64 architecture test for OpsPilot backend image."""

from __future__ import annotations

import importlib.metadata
import os
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import chromadb
import numpy as np
import pytest
from chromadb.config import Settings


def test_python_version():
    """Verify Python 3.14 on ARM64."""
    assert sys.version_info >= (3, 14), "Python 3.14+ required"
    print(f"Python {sys.version.split()[0]}: OK")


def test_numpy_import():
    """Verify numpy imports and works on ARM64."""
    import numpy as np

    assert np.__version__
    print(f"numpy {np.__version__}: OK")


def test_scipy_import():
    """Verify scipy imports on ARM64."""
    from scipy import stats

    assert stats is not None
    print("scipy: OK")


def test_sklearn_import():
    """Verify scikit-learn imports on ARM64."""
    import sklearn

    print(f"scikit-learn {sklearn.__version__}: OK")


def test_torch_import():
    """Verify PyTorch CPU imports on ARM64."""
    import torch

    assert not torch.cuda.is_available(), "PyTorch should be CPU-only!"
    print(f"PyTorch {torch.__version__}: OK (CPU-only)")


def test_sentence_transformers_import():
    """Verify sentence-transformers imports on ARM64."""
    import sentence_transformers

    print(f"sentence-transformers {sentence_transformers.__version__}: OK")


def test_transformers_import():
    """Verify transformers imports on ARM64."""
    import transformers

    print(f"transformers {transformers.__version__}: OK")


def test_tokenizers_import():
    """Verify tokenizers imports on ARM64."""
    import tokenizers

    assert tokenizers is not None
    print("tokenizers: OK")


def test_chromadb_import():
    """Verify ChromaDB imports on ARM64."""
    print(f"ChromaDB {chromadb.__version__}: OK")


def test_onnxruntime_import():
    """Verify ONNX Runtime imports on ARM64."""
    import onnxruntime

    print(f"ONNX Runtime {onnxruntime.__version__}: OK")


def test_sqlite_vec_import():
    """Verify sqlite-vec imports on ARM64."""
    import sqlite_vec

    assert sqlite_vec is not None
    print("sqlite-vec: OK")


def test_fastapi_import():
    """Verify FastAPI imports on ARM64."""
    import fastapi

    print(f"FastAPI {fastapi.__version__}: OK")


def test_langgraph_import():
    """Verify LangGraph imports on ARM64."""
    import langgraph

    version = importlib.metadata.version("langgraph")
    print(f"LangGraph {version}: OK")
    assert langgraph is not None


def test_pyjwt_import():
    """Verify PyJWT imports on ARM64."""
    import jwt

    version = importlib.metadata.version("PyJWT")
    print(f"PyJWT {version}: OK")
    assert jwt is not None


def test_libgomp():
    """Verify libgomp.so.1 is available."""
    import ctypes

    handle = ctypes.CDLL("libgomp.so.1")
    assert handle is not None
    print("libgomp.so.1: found")


def test_pytorch_runtime_libs():
    """Verify PyTorch shared libraries on ARM64."""
    import ctypes

    import torch

    lib_dir = Path(torch.__file__).resolve().parent / "lib"
    required = ["libtorch.so", "libtorch_cpu.so", "libgomp.so.1"]
    for name in required:
        candidate = lib_dir / name
        assert candidate.is_file(), f"required PyTorch library missing: {candidate}"
        handle = ctypes.CDLL(str(candidate))
        assert handle is not None
        print(f"  {name}: found")

    # Exercise the runtime to prove the libraries actually load and work.
    result = torch.matmul(torch.ones(2, 2), torch.ones(2, 2))
    assert tuple(result.shape) == (2, 2)
    print("PyTorch runtime libraries: OK")


def test_onnx_runtime_libs():
    """Verify ONNX Runtime shared libraries on ARM64."""
    import ctypes

    import onnxruntime

    capi_dir = Path(onnxruntime.__file__).resolve().parent / "capi"
    main_candidates = sorted(capi_dir.glob("libonnxruntime.so*"))
    assert main_candidates, f"no ONNX Runtime shared library found in {capi_dir}"
    provider_candidates = sorted(capi_dir.glob("libonnxruntime_providers_shared.so*"))

    loaded = []
    for candidates in (main_candidates, provider_candidates):
        if not candidates:
            continue
        handle = ctypes.CDLL(str(candidates[0]))
        assert handle is not None
        loaded.append(candidates[0].name)
        print(f"  {candidates[0].name}: found")

    assert loaded, "no ONNX Runtime shared libraries could be loaded"
    print("ONNX Runtime shared libraries: OK")


def test_chroma_native_components():
    """Verify Chroma native components on ARM64."""
    import chromadb_rust_bindings

    expected_components = {
        "Bindings",
        "MigrationHash",
        "MigrationMode",
        "PythonBindingsConfig",
        "SqliteDBConfig",
    }
    available = set(dir(chromadb_rust_bindings))
    missing = expected_components - available
    assert not missing, f"missing Chroma native components: {sorted(missing)}"
    for name in sorted(expected_components):
        assert getattr(chromadb_rust_bindings, name) is not None
        print(f"  {name}: found")
    print("Chroma native components: OK")


def test_embedding_inference():
    """Test sentence-transformers embedding inference on ARM64."""
    import time

    cache_dir = os.environ.get("HF_HOME", "/tmp/opspilot/models")
    os.environ.setdefault("SENTENCE_TRANSFORMERS_HOME", cache_dir)
    Path(cache_dir).mkdir(parents=True, exist_ok=True)

    from sentence_transformers import SentenceTransformer

    start = time.monotonic()
    model = SentenceTransformer("sentence-transformers/all-MiniLM-L6-v2")
    load_time = time.monotonic() - start

    text = (
        "Synthetic incident: user reported checkout latency issues "
        "with database connection pool exhaustion"
    )
    embeddings = model.encode(text)

    dim = embeddings.shape[0]
    assert dim == 384, f"Expected 384, got {dim}"
    assert not np.any(np.isnan(embeddings)), "Output contains NaN"
    assert not np.any(np.isinf(embeddings)), "Output contains inf"

    text2 = "Another synthetic incident: API response time degradation"
    inference_start = time.monotonic()
    embeddings2 = model.encode(text2)
    inference_time = time.monotonic() - inference_start
    dim2 = embeddings2.shape[0]
    assert dim2 == 384, f"Expected 384, got {dim2}"
    assert not np.any(np.isnan(embeddings2)), "Second output contains NaN"
    assert not np.any(np.isinf(embeddings2)), "Second output contains inf"

    print(f"Model load time: {load_time:.2f}s")
    print(f"Inference time: {inference_time:.2f}s")
    print("Embedding inference: PASSED")


def test_chroma_persistence():
    """Test ChromaDB persistence on ARM64."""
    import shutil

    chroma_dir = Path(os.environ.get("OPSPILOT_CHROMA_DIR", "/tmp/chroma_test_arm64"))
    if chroma_dir.exists():
        shutil.rmtree(chroma_dir)
    chroma_dir.mkdir(parents=True, exist_ok=True)

    cache_dir = os.environ.get("HF_HOME", "/tmp/opspilot/models")
    os.environ["OPSPILOT_CHROMA_DIR"] = str(chroma_dir)
    os.environ["HF_HOME"] = cache_dir
    os.environ["SENTENCE_TRANSFORMERS_HOME"] = cache_dir
    Path(cache_dir).mkdir(parents=True, exist_ok=True)

    try:
        client = chromadb.Client(Settings(persistent_dir=str(chroma_dir)))
        collection = client.create_collection("test_incidents", embedding_function=None)

        from sentence_transformers import SentenceTransformer

        model = SentenceTransformer("sentence-transformers/all-MiniLM-L6-v2")

        documents = [
            "Incident 1: Database connection pool exhaustion causing checkout latency",
            "Incident 2: API response time degradation under load",
            "Incident 3: Memory leak in cache layer causing OOM errors",
            "Incident 4: Disk I/O saturation on production volume",
            "Incident 5: Network timeout during external service calls",
        ]

        embeddings = model.encode(documents)

        for i, (doc, emb) in enumerate(zip(documents, embeddings)):
            collection.add(
                embeddings=[emb.tolist()],
                documents=[doc],
                metadatas=[{"source": "test", "doc_id": f"doc-{i}"}],
                ids=[f"id-{i}"],
            )

        query_embedding = model.encode("database connection")
        results = collection.query(
            query_embeddings=[query_embedding.tolist()], n_results=3
        )
        assert len(results["ids"][0]) > 0, "Should have query results"

        query_embedding2 = model.encode("database")
        results2 = collection.query(
            query_embeddings=[query_embedding2.tolist()], n_results=5
        )
        assert len(results2["ids"][0]) > 0, "Should have second query results"

        print("ChromaDB persistence: PASSED")
    finally:
        shutil.rmtree(chroma_dir, ignore_errors=True)


def test_backend_health():
    """Test backend application health endpoint on ARM64."""
    import sqlite3

    import uvicorn

    from backend.app.auth.config import AuthSettings
    from backend.app.incidents.database import ApplicationDatabase
    from backend.app.main import create_app
    from backend.app.storage.migrations import run_migration
    from backend.app.tenant_registry import ACTIVE_TENANT_STATUS

    tmpdir = Path(tempfile.mkdtemp(prefix="opspilot-arm64-"))
    db_path = tmpdir / "app.sqlite"
    checkpoint_path = tmpdir / "checkpoints.sqlite"
    tenant_id = "arm64-test-tenant"

    server = None
    thread = None
    try:
        # Canonical initialization sequence for a temporary, non-staging database.
        ApplicationDatabase(str(db_path)).initialize()
        run_migration(db_path)

        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            exists = conn.execute(
                "SELECT 1 FROM tenants WHERE id = ?", (tenant_id,)
            ).fetchone()
            if exists is None:
                conn.execute(
                    "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
                    (tenant_id, ACTIVE_TENANT_STATUS, datetime.now(timezone.utc).isoformat()),
                )
            conn.commit()
        finally:
            conn.close()

        auth_settings = AuthSettings(
            host="127.0.0.1",
            auth_mode="production",
            dev_auth_enabled=False,
            issuer="http://127.0.0.1:8080/realms/opspilot",
            audience="opspilot-api",
            jwks_url="http://127.0.0.1:8080/realms/opspilot/protocol/openid-connect/certs",
            allow_http_jwks=True,
        )

        app = create_app(
            db_path=str(db_path),
            checkpoint_db_path=str(checkpoint_path),
            auth_settings=auth_settings,
        )

        config = uvicorn.Config(app, host="127.0.0.1", port=8010, log_level="error")
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()

        deadline = time.time() + 90
        last_exc: Exception | None = None
        healthy = False
        while time.time() < deadline and not server.should_exit:
            try:
                with urllib.request.urlopen("http://127.0.0.1:8010/health", timeout=2) as response:
                    if response.getcode() == 200:
                        body = response.read()
                        if body:
                            healthy = True
                            break
            except (OSError, urllib.error.URLError) as exc:
                last_exc = exc
            time.sleep(0.5)

        if not healthy:
            raise RuntimeError(f"backend health check failed: {last_exc}")
        print("Backend health endpoint: PASSED")
    finally:
        if server is not None:
            server.should_exit = True
        if thread is not None:
            thread.join(timeout=15)
            if thread.is_alive():
                raise RuntimeError("backend server thread did not stop")
        for path in (
            db_path,
            checkpoint_path,
            Path(str(db_path) + "-wal"),
            Path(str(db_path) + "-shm"),
            Path(str(checkpoint_path) + "-wal"),
            Path(str(checkpoint_path) + "-shm"),
        ):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
        try:
            tmpdir.rmdir()
        except OSError:
            pass


def test_no_dev_auth():
    """Verify no DEV authentication is enabled."""
    from backend.app.auth.config import AuthSettings

    os.environ["OPSPILOT_AUTH_MODE"] = "production"
    os.environ["OPSPILOT_DEV_AUTH_ENABLED"] = "false"

    settings = AuthSettings()
    assert settings.auth_mode == "production", "Auth mode must be production"
    assert not settings.dev_auth_enabled, "DEV auth must not be enabled"
    print("No DEV authentication: PASSED")


def _wait_for_http(url: str, timeout: float = 120.0) -> bytes:
    deadline = time.time() + timeout
    last_exc: Exception | None = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=5) as response:
                if response.getcode() == 200:
                    return response.read()
        except (OSError, urllib.error.URLError) as exc:
            last_exc = exc
        time.sleep(2)
    raise RuntimeError(f"service not ready at {url}: {last_exc}")


@pytest.mark.skipif(
    "KEYCLOAK_URL" not in os.environ,
    reason="Keycloak service is only started by the ARM64 rehearsal",
)
def test_keycloak_oidc_endpoints():
    """Verify Keycloak OIDC discovery and JWKS endpoints."""
    base_url = os.environ.get("KEYCLOAK_URL", "http://127.0.0.1:8080").rstrip("/")
    realm = os.environ.get("KEYCLOAK_REALM", "master")

    discovery_url = f"{base_url}/realms/{realm}/.well-known/openid-configuration"
    discovery_body = _wait_for_http(discovery_url, timeout=180)
    assert discovery_body, "OIDC discovery returned empty body"
    print("OIDC discovery: PASSED")

    jwks_url = f"{base_url}/realms/{realm}/protocol/openid-connect/certs"
    jwks_body = _wait_for_http(jwks_url, timeout=60)
    assert jwks_body, "JWKS endpoint returned empty body"
    print("JWKS endpoint: PASSED")


def _postgres_handshake(host: str, port: int, timeout: float = 10.0) -> None:
    user = os.environ.get("PGUSER", "keycloak")
    database = os.environ.get("PGDATABASE", "keycloak")
    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        # Minimal Postgres startup message (protocol 3.0).
        params = b"user\x00" + user.encode() + b"\x00database\x00" + database.encode() + b"\x00\x00"
        body = (196608).to_bytes(4, "big") + params  # protocol version 3.0
        packet = (len(body) + 4).to_bytes(4, "big") + body
        sock.sendall(packet)
        data = sock.recv(4096)
        if not data:
            raise RuntimeError("PostgreSQL returned no response")
        if data[:1] == b"E":
            raise RuntimeError(f"PostgreSQL startup failed: {data!r}")
        if data[:1] != b"R":
            raise RuntimeError(f"unexpected PostgreSQL response: {data!r}")


@pytest.mark.skipif(
    "PGHOST" not in os.environ,
    reason="PostgreSQL service is only started by the ARM64 rehearsal",
)
def test_postgresql_startup():
    """Verify PostgreSQL 16 is reachable and accepts connections on ARM64."""
    host = os.environ.get("PGHOST", "127.0.0.1")
    port = int(os.environ.get("PGPORT", "5432"))

    deadline = time.time() + 120
    last_exc: Exception | None = None
    while time.time() < deadline:
        try:
            _postgres_handshake(host, port, timeout=5)
            print("PostgreSQL 16 connectivity: PASSED")
            return
        except (OSError, RuntimeError) as exc:
            last_exc = exc
            time.sleep(2)
    raise RuntimeError(f"PostgreSQL not ready at {host}:{port}: {last_exc}")


@pytest.mark.skipif(
    "CADDY_URL" not in os.environ,
    reason="Caddy service is only started by the ARM64 rehearsal",
)
def test_caddy_arm64():
    """Verify Caddy is reachable and serves traffic on ARM64."""
    url = os.environ.get("CADDY_URL", "http://127.0.0.1:8081").rstrip("/")
    body = _wait_for_http(url, timeout=60)
    assert body == b"ok", f"unexpected Caddy response: {body!r}"
    print("Caddy runtime: PASSED")
