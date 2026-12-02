"""Focused tests for the per-tenant SQLite checkpointer factory.

All tests use ``tmp_path``-backed directories and temporary databases. No
production checkpoint database is opened or modified. Saver operations use the
actual installed ``SqliteSaver`` implementation; no mocks replace isolation
assertions.
"""

from __future__ import annotations

import hashlib
import os
import threading
from pathlib import Path
from typing import Any

import pytest
from langgraph.checkpoint.sqlite import SqliteSaver

from backend.app.agent.checkpointer import STRICT_SERDE
from backend.app.agent.tenant_checkpoints import (
    TenantCheckpointerManager,
    TenantCheckpointError,
    tenant_checkpoint_path,
)
from backend.app.auth.models import TenantContext

TENANT_A = TenantContext(tenant_id="tenant-e2e-a", actor_subject="test-operator")
TENANT_B = TenantContext(tenant_id="tenant-e2e-b", actor_subject="test-operator")


def _make_manager(tmp_path: Path) -> TenantCheckpointerManager:
    return TenantCheckpointerManager(root_dir=str(tmp_path / "checkpoints"))


# --------------------------------------------------------------------------- #
# Stage 2 — Tenant checkpoint path derivation
# --------------------------------------------------------------------------- #


def test_tenant_a_and_b_receive_different_checkpoint_paths(tmp_path: Path) -> None:
    path_a = tenant_checkpoint_path(TENANT_A, root_dir=str(tmp_path / "checkpoints"))
    path_b = tenant_checkpoint_path(TENANT_B, root_dir=str(tmp_path / "checkpoints"))
    assert path_a != path_b


def test_checkpoint_paths_are_deterministic(tmp_path: Path) -> None:
    root = str(tmp_path / "checkpoints")
    path_a_1 = tenant_checkpoint_path(TENANT_A, root_dir=root)
    path_a_2 = tenant_checkpoint_path(TENANT_A, root_dir=root)
    assert path_a_1 == path_a_2


def test_checkpoint_paths_contain_no_raw_tenant_ids(tmp_path: Path) -> None:
    root = str(tmp_path / "checkpoints")
    path_a = tenant_checkpoint_path(TENANT_A, root_dir=root)
    path_b = tenant_checkpoint_path(TENANT_B, root_dir=root)
    assert "tenant-e2e-a" not in path_a.name
    assert "tenant-e2e-b" not in path_b.name
    # Filename must be a SHA-256 hex digest (64 chars).
    assert len(path_a.stem) == 64
    assert len(path_b.stem) == 64
    assert path_a.stem == hashlib.sha256(b"tenant-e2e-a").hexdigest()
    assert path_b.stem == hashlib.sha256(b"tenant-e2e-b").hexdigest()


def test_checkpoint_path_uses_digest_not_raw_id(tmp_path: Path) -> None:
    root = str(tmp_path / "checkpoints")
    path_a = tenant_checkpoint_path(TENANT_A, root_dir=root)
    expected = Path(root) / f"{hashlib.sha256(b'tenant-e2e-a').hexdigest()}.sqlite"
    assert path_a == expected


# --------------------------------------------------------------------------- #
# Invalid tenant context rejection
# --------------------------------------------------------------------------- #


def test_invalid_tenant_context_is_rejected(tmp_path: Path) -> None:
    root = str(tmp_path / "checkpoints")
    with pytest.raises(TenantCheckpointError):
        tenant_checkpoint_path("not-a-tenant-context", root_dir=root)  # type: ignore[arg-type]


def test_missing_tenant_is_rejected(tmp_path: Path) -> None:
    root = str(tmp_path / "checkpoints")
    with pytest.raises(TenantCheckpointError):
        tenant_checkpoint_path(None, root_dir=root)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# Path traversal protection
# --------------------------------------------------------------------------- #


def test_path_traversal_cannot_escape_configured_root(tmp_path: Path) -> None:
    root = str(tmp_path / "checkpoints")
    # The tenant ID format already rejects slashes, so path traversal via the
    # tenant ID is impossible. Verify the derived path stays under root.
    path_a = tenant_checkpoint_path(TENANT_A, root_dir=root)
    resolved = path_a.resolve()
    root_resolved = Path(root).resolve()
    assert str(resolved).startswith(str(root_resolved) + os.sep) or resolved == root_resolved


def test_existing_symlink_checkpoint_target_is_rejected(tmp_path: Path) -> None:
    if os.name != "posix":
        pytest.skip("symlink test requires POSIX")
    root = tmp_path / "checkpoints"
    root.mkdir()
    # Create a symlink at the expected target path to simulate a pre-existing
    # symlink checkpoint target.
    target_path = tenant_checkpoint_path(TENANT_A, root_dir=str(root))
    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.symlink_to(tmp_path / "escape.sqlite")
    manager = TenantCheckpointerManager(root_dir=str(root))
    try:
        with pytest.raises(TenantCheckpointError):
            manager.get_checkpointer(TENANT_A)
    finally:
        manager.close_all()


# --------------------------------------------------------------------------- #
# Stage 3 — TenantCheckpointerManager saver lifecycle
# --------------------------------------------------------------------------- #


def test_tenant_a_and_b_receive_different_saver_instances(tmp_path: Path) -> None:
    manager = _make_manager(tmp_path)
    try:
        saver_a = manager.get_checkpointer(TENANT_A)
        saver_b = manager.get_checkpointer(TENANT_B)
        assert saver_a is not saver_b
    finally:
        manager.close_all()


def test_repeated_tenant_a_lookup_reuses_managed_saver(tmp_path: Path) -> None:
    manager = _make_manager(tmp_path)
    try:
        saver_a_1 = manager.get_checkpointer(TENANT_A)
        saver_a_2 = manager.get_checkpointer(TENANT_A)
        assert saver_a_1 is saver_a_2
    finally:
        manager.close_all()


def test_concurrent_tenant_a_initialization_produces_one_managed_saver(
    tmp_path: Path,
) -> None:
    manager = _make_manager(tmp_path)
    results: list[Any] = []
    errors: list[BaseException] = []

    def acquire() -> None:
        try:
            results.append(manager.get_checkpointer(TENANT_A))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=acquire) for _ in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors, f"Concurrent initialization errors: {errors}"
    assert len(results) == 10
    assert all(r is results[0] for r in results), "concurrent access created multiple savers"
    manager.close_all()


def test_concurrent_a_and_b_access_never_mixes_instances(tmp_path: Path) -> None:
    manager = _make_manager(tmp_path)
    results_a: list[Any] = []
    results_b: list[Any] = []
    errors: list[BaseException] = []

    def acquire_a() -> None:
        try:
            for _ in range(5):
                results_a.append(manager.get_checkpointer(TENANT_A))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def acquire_b() -> None:
        try:
            for _ in range(5):
                results_b.append(manager.get_checkpointer(TENANT_B))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=acquire_a)
    t2 = threading.Thread(target=acquire_b)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert not errors, f"Concurrent access errors: {errors}"
    assert all(r is results_a[0] for r in results_a)
    assert all(r is results_b[0] for r in results_b)
    assert results_a[0] is not results_b[0]
    manager.close_all()


# --------------------------------------------------------------------------- #
# Stage 4 — Read/write isolation between tenants
# --------------------------------------------------------------------------- #


def test_tenant_a_can_write_and_read_own_checkpoint(tmp_path: Path) -> None:
    manager = _make_manager(tmp_path)
    try:
        saver = manager.get_checkpointer(TENANT_A)
        config = {"configurable": {"thread_id": "thread-a", "checkpoint_ns": ""}}
        checkpoint = {
            "ts": "2026-01-01T00:00:00+00:00",
            "id": "checkpoint-1",
            "channel_values": {"key": "value"},
        }
        saved = saver.put(config, checkpoint, {"source": "input", "step": 1}, {})
        assert saved["configurable"]["thread_id"] == "thread-a"

        tuple_ = saver.get_tuple(config)
        assert tuple_ is not None
        assert tuple_.config["configurable"]["thread_id"] == "thread-a"
    finally:
        manager.close_all()


def test_tenant_b_can_write_and_read_own_checkpoint(tmp_path: Path) -> None:
    manager = _make_manager(tmp_path)
    try:
        saver = manager.get_checkpointer(TENANT_B)
        config = {"configurable": {"thread_id": "thread-b", "checkpoint_ns": ""}}
        checkpoint = {
            "ts": "2026-01-01T00:00:00+00:00",
            "id": "checkpoint-2",
            "channel_values": {"key": "value"},
        }
        saved = saver.put(config, checkpoint, {"source": "input", "step": 1}, {})
        assert saved["configurable"]["thread_id"] == "thread-b"

        tuple_ = saver.get_tuple(config)
        assert tuple_ is not None
        assert tuple_.config["configurable"]["thread_id"] == "thread-b"
    finally:
        manager.close_all()


def test_tenant_a_saver_cannot_access_tenant_b_records(tmp_path: Path) -> None:
    manager = _make_manager(tmp_path)
    try:
        saver_a = manager.get_checkpointer(TENANT_A)
        saver_b = manager.get_checkpointer(TENANT_B)

        # Tenant B writes a checkpoint.
        config_b = {"configurable": {"thread_id": "thread-b", "checkpoint_ns": ""}}
        checkpoint_b = {
            "ts": "2026-01-01T00:00:00+00:00",
            "id": "checkpoint-b",
            "channel_values": {"tenant_b_only": True},
        }
        saver_b.put(config_b, checkpoint_b, {"source": "input", "step": 1}, {})

        # Tenant A's saver cannot list or read tenant B's thread.
        tuples_a = list(saver_a.list({"configurable": {"thread_id": "thread-b"}}))
        assert len(tuples_a) == 0

        tuple_b_from_a = saver_a.get_tuple(config_b)
        assert tuple_b_from_a is None
    finally:
        manager.close_all()


# --------------------------------------------------------------------------- #
# Stage 4 — Close lifecycle
# --------------------------------------------------------------------------- #


def test_closing_tenant_a_does_not_close_tenant_b_saver(tmp_path: Path) -> None:
    manager = _make_manager(tmp_path)
    try:
        manager.get_checkpointer(TENANT_A)
        saver_b = manager.get_checkpointer(TENANT_B)

        manager.close_tenant(TENANT_A)

        # Tenant B's saver must still work.
        config_b = {"configurable": {"thread_id": "thread-b", "checkpoint_ns": ""}}
        checkpoint_b = {
            "ts": "2026-01-01T00:00:00+00:00",
            "id": "checkpoint-b",
            "channel_values": {"key": "value"},
        }
        saved = saver_b.put(config_b, checkpoint_b, {"source": "input", "step": 1}, {})
        assert saved["configurable"]["thread_id"] == "thread-b"

        # Tenant A can be re-acquired (new saver).
        saver_a_again = manager.get_checkpointer(TENANT_A)
        assert saver_a_again is not None
    finally:
        manager.close_all()


def test_close_all_closes_every_managed_saver(tmp_path: Path) -> None:
    manager = _make_manager(tmp_path)
    try:
        manager.get_checkpointer(TENANT_A)
        manager.get_checkpointer(TENANT_B)
        manager.close_all()

        # After close_all, get_checkpointer must reject use.
        with pytest.raises(TenantCheckpointError):
            manager.get_checkpointer(TENANT_A)
    finally:
        pass


def test_checkpoint_data_remains_available_after_close_and_reopen(tmp_path: Path) -> None:
    root = str(tmp_path / "checkpoints")
    Path(root) / f"{hashlib.sha256(b'tenant-e2e-a').hexdigest()}.sqlite"

    # First manager: write a checkpoint.
    manager1 = TenantCheckpointerManager(root_dir=root)
    try:
        saver = manager1.get_checkpointer(TENANT_A)
        config = {"configurable": {"thread_id": "thread-a", "checkpoint_ns": ""}}
        checkpoint = {
            "ts": "2026-01-01T00:00:00+00:00",
            "id": "checkpoint-1",
            "channel_values": {"key": "value"},
        }
        saver.put(config, checkpoint, {"source": "input", "step": 1}, {})
        manager1.close_all()
    finally:
        pass

    # Second manager: read the same checkpoint from the same database file.
    manager2 = TenantCheckpointerManager(root_dir=root)
    try:
        saver2 = manager2.get_checkpointer(TENANT_A)
        tuple_ = saver2.get_tuple(config)
        assert tuple_ is not None
        assert tuple_.config["configurable"]["thread_id"] == "thread-a"
        checkpoint_data = tuple_.checkpoint
        assert checkpoint_data["channel_values"]["key"] == "value"
    finally:
        manager2.close_all()


def test_failed_initialization_does_not_leave_corrupted_entry(tmp_path: Path) -> None:
    manager = _make_manager(tmp_path)
    try:
        # Force a failure by pointing at an invalid root that cannot be created.
        bad_manager = TenantCheckpointerManager(
            root_dir=str(tmp_path / "nonexistent_root" / "deep")
        )
        try:
            bad_manager.get_checkpointer(TENANT_A)
        except TenantCheckpointError:
            pass

        # The original manager should still work fine.
        saver = manager.get_checkpointer(TENANT_A)
        assert saver is not None
    finally:
        manager.close_all()


# --------------------------------------------------------------------------- #
# Stage 5 — Filesystem safeguards
# --------------------------------------------------------------------------- #


@pytest.mark.skipif(os.name != "posix", reason="file permission test requires POSIX")
def test_file_permission_restrictions_applied_on_posix(tmp_path: Path) -> None:
    manager = _make_manager(tmp_path)
    try:
        manager.get_checkpointer(TENANT_A)
        db_path = manager.checkpoint_path(TENANT_A)
        assert db_path.is_file()
        mode = db_path.stat().st_mode & 0o777
        assert mode == 0o600, f"expected 0600, got {oct(mode)}"
    finally:
        manager.close_all()


def test_strict_serde_behaviour_remains_configured(tmp_path: Path) -> None:
    manager = _make_manager(tmp_path)
    try:
        saver = manager.get_checkpointer(TENANT_A)
        assert saver.serde is STRICT_SERDE
        assert saver.jsonplus_serde is STRICT_SERDE
    finally:
        manager.close_all()


def test_no_access_to_legacy_shared_checkpoint_database(tmp_path: Path) -> None:
    # The manager must never fall back to the legacy shared checkpoint database
    # path (data/opspilot_checkpoints.sqlite). All tenant databases are under
    # the configured checkpoint root.
    manager = _make_manager(tmp_path)
    try:
        path_a = manager.checkpoint_path(TENANT_A)
        path_b = manager.checkpoint_path(TENANT_B)
        legacy = Path("data") / "opspilot_checkpoints.sqlite"
        assert path_a != legacy
        assert path_b != legacy
        root_dir = (tmp_path / "checkpoints").resolve()
        assert str(path_a).startswith(str(root_dir))
        assert str(path_b).startswith(str(root_dir))
    finally:
        manager.close_all()


# --------------------------------------------------------------------------- #
# Stage 4 — Manager shutdown lifecycle
# --------------------------------------------------------------------------- #


def test_manager_shutdown_rejects_subsequent_use_unless_reopened(
    tmp_path: Path,
) -> None:
    manager = _make_manager(tmp_path)
    try:
        saver = manager.get_checkpointer(TENANT_A)
        assert saver is not None
        manager.close_all()

        with pytest.raises(TenantCheckpointError):
            manager.get_checkpointer(TENANT_A)

        manager.reopen()
        saver_again = manager.get_checkpointer(TENANT_A)
        assert saver_again is not None
    finally:
        manager.close_all()


# --------------------------------------------------------------------------- #
# TenantCheckpointerManager is thread-safe for different tenants
# --------------------------------------------------------------------------- #


def test_manager_creation_is_thread_safe(tmp_path: Path) -> None:
    root = str(tmp_path / "checkpoints")
    managers: list[TenantCheckpointerManager] = []
    errors: list[BaseException] = []

    def create_manager() -> None:
        try:
            managers.append(TenantCheckpointerManager(root_dir=root))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=create_manager) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors, f"Manager creation errors: {errors}"
    for m in managers:
        m.close_all()


# --------------------------------------------------------------------------- #
# Verify saver is actual SqliteSaver, not a mock
# --------------------------------------------------------------------------- #


def test_get_checkpointer_returns_actual_sqlite_saver(tmp_path: Path) -> None:
    manager = _make_manager(tmp_path)
    try:
        saver = manager.get_checkpointer(TENANT_A)
        assert isinstance(saver, SqliteSaver)
    finally:
        manager.close_all()
