"""Phase 26.4 Stage 3B: Secure tenant retrieval settings API tests.

Every test uses a temporary migrated SQLite database and explicitly provisioned
test tenants. No production database, ChromaDB index, checkpoint database or
LLM provider is touched.
"""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from conftest import provision_tenant_database
from fastapi.testclient import TestClient

from backend.app.auth.config import AuthSettings
from backend.app.auth.dependencies import get_current_principal
from backend.app.auth.models import Principal
from backend.app.main import create_app
from backend.app.tenant_retrieval_settings import get_tenant_retrieval_settings_service

TENANT_A_ID = "tenant-a-01"
TENANT_B_ID = "tenant-b-02"
TENANT_C_ID = "tenant-c-03"

A = Principal(subject="user-a", roles=["admin"], tenant_id=TENANT_A_ID)
B = Principal(subject="user-b", roles=["admin"], tenant_id=TENANT_B_ID)
C = Principal(subject="user-c", roles=["viewer"], tenant_id=TENANT_C_ID)
D = Principal(subject="user-d", roles=["operator"], tenant_id=TENANT_A_ID)
E = Principal(subject="user-e", roles=["viewer"], tenant_id=TENANT_A_ID)
F = Principal(subject="user-f", roles=["operator"], tenant_id=TENANT_B_ID)


def _dev_settings(**overrides) -> AuthSettings:
    values = {
        "auth_mode": "development",
        "dev_auth_enabled": True,
        "host": "127.0.0.1",
        "dev_tenant_id": TENANT_A_ID,
    }
    values.update(overrides)
    return AuthSettings(**values)


def _provision_db(
    tmp_path: Path,
    *,
    statuses: dict[str, str] | None = None,
    present: set[str] | None = None,
    enable_retrieval: dict[str, bool] | None = None,
) -> Path:
    """Create a migrated database with the requested tenant rows and statuses."""
    statuses = statuses or {}
    present = present if present is not None else {TENANT_A_ID, TENANT_B_ID, TENANT_C_ID}
    enable_retrieval = enable_retrieval or {}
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
            # Configure retrieval settings per tenant
            if tenant_id in enable_retrieval:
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
                    (
                        tenant_id,
                        int(enable_retrieval[tenant_id]),
                        datetime.now(timezone.utc).isoformat(),
                        "test",
                    ),
                )
        connection.commit()
    finally:
        connection.close()
    return path


def _make_client(
    tmp_path: Path,
    db_path: Path | None = None,
    *,
    dev_auth: bool = True,
    dev_tenant_id: str = TENANT_A_ID,
) -> tuple[TestClient, Path]:
    """Create a test client with a temporary database."""
    if db_path is None:
        db_path = _provision_db(tmp_path)
    settings = (
        _dev_settings(dev_tenant_id=dev_tenant_id)
        if dev_auth
        else AuthSettings(auth_mode="development", dev_auth_enabled=False, host="127.0.0.1")
    )
    app = create_app(
        db_path=str(db_path),
        checkpoint_db_path=str(tmp_path / "checkpoints.sqlite"),
        auth_settings=settings,
    )
    return TestClient(app), db_path


# --------------------------------------------------------------------------- #
# 1. Authenticated viewer can read its own settings
# --------------------------------------------------------------------------- #
def test_viewer_can_read_own_settings(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path, dev_tenant_id=TENANT_A_ID)
    app = client.app
    app.dependency_overrides[get_current_principal] = lambda: E  # viewer role
    try:
        response = client.get("/api/v1/tenant/retrieval-settings")
        assert response.status_code == 200
        data = response.json()
        assert data["tenant_id"] == TENANT_A_ID
        assert data["retrieval_enabled"] is False  # Default disabled
        assert data["global_kill_switch_open"] is False
        assert "retrieval_ready" in data
        assert "has_indexed_knowledge" in data
        assert "tenant_status" in data
        assert "tenant_active" in data
        assert "updated_at" in data
        assert "updated_by" in data
    finally:
        app.dependency_overrides.clear()


# --------------------------------------------------------------------------- #
# 2. Unauthenticated request is rejected
# --------------------------------------------------------------------------- #
def test_unauthenticated_request_rejected(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path, dev_auth=False)
    response = client.get("/api/v1/tenant/retrieval-settings")
    assert response.status_code == 401


# --------------------------------------------------------------------------- #
# 3. Tenant A cannot read Tenant B's settings
# --------------------------------------------------------------------------- #
def test_tenant_a_cannot_read_tenant_b_settings(tmp_path: Path) -> None:
    # Tenant A authenticated, but database has both tenants
    db_path = _provision_db(tmp_path, present={TENANT_A_ID, TENANT_B_ID})
    client, _ = _make_client(tmp_path, db_path=db_path, dev_tenant_id=TENANT_A_ID)
    app = client.app
    app.dependency_overrides[get_current_principal] = lambda: A
    try:
        response = client.get("/api/v1/tenant/retrieval-settings")
        assert response.status_code == 200
        data = response.json()
        # Must return Tenant A's settings, not Tenant B's
        assert data["tenant_id"] == TENANT_A_ID
    finally:
        app.dependency_overrides.clear()


# --------------------------------------------------------------------------- #
# 4. Tenant admin can update its own retrieval setting
# --------------------------------------------------------------------------- #
def test_admin_can_update_own_retrieval_setting(tmp_path: Path) -> None:
    db_path = _provision_db(tmp_path, enable_retrieval={TENANT_A_ID: False})
    client, _ = _make_client(tmp_path, db_path=db_path, dev_tenant_id=TENANT_A_ID)
    app = client.app
    app.dependency_overrides[get_current_principal] = lambda: A  # admin role
    try:
        # First verify disabled
        response = client.get("/api/v1/tenant/retrieval-settings")
        assert response.json()["retrieval_enabled"] is False

        # Update to enabled
        response = client.patch(
            "/api/v1/tenant/retrieval-settings",
            json={"retrieval_enabled": True},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["tenant_id"] == TENANT_A_ID
        assert data["retrieval_enabled"] is True
        assert data["updated_by"] == "user-a"

        # Verify persisted
        response = client.get("/api/v1/tenant/retrieval-settings")
        assert response.json()["retrieval_enabled"] is True
    finally:
        app.dependency_overrides.clear()


# --------------------------------------------------------------------------- #
# 5. Viewer cannot update settings
# --------------------------------------------------------------------------- #
def test_viewer_cannot_update_settings(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path, dev_tenant_id=TENANT_A_ID)
    app = client.app
    app.dependency_overrides[get_current_principal] = lambda: E  # viewer role
    try:
        response = client.patch(
            "/api/v1/tenant/retrieval-settings",
            json={"retrieval_enabled": True},
        )
        assert response.status_code == 403
    finally:
        app.dependency_overrides.clear()


# --------------------------------------------------------------------------- #
# 6. Operator cannot update unless explicitly allowed by existing RBAC policy
# --------------------------------------------------------------------------- #
def test_operator_cannot_update_settings(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path, dev_tenant_id=TENANT_A_ID)
    app = client.app
    app.dependency_overrides[get_current_principal] = lambda: D  # operator role
    try:
        response = client.patch(
            "/api/v1/tenant/retrieval-settings",
            json={"retrieval_enabled": True},
        )
        assert response.status_code == 403
    finally:
        app.dependency_overrides.clear()


# --------------------------------------------------------------------------- #
# 7. Tenant A cannot update Tenant B
# --------------------------------------------------------------------------- #
def test_tenant_a_cannot_update_tenant_b(tmp_path: Path) -> None:
    db_path = _provision_db(tmp_path, present={TENANT_A_ID, TENANT_B_ID})
    client, _ = _make_client(tmp_path, db_path=db_path, dev_tenant_id=TENANT_A_ID)
    app = client.app
    app.dependency_overrides[get_current_principal] = lambda: A  # admin for Tenant A
    try:
        response = client.patch(
            "/api/v1/tenant/retrieval-settings",
            json={"retrieval_enabled": True},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["tenant_id"] == TENANT_A_ID

        # Verify Tenant B's settings unchanged by checking directly
        service = get_tenant_retrieval_settings_service(db_path)
        from backend.app.auth.models import TenantContext
        from backend.app.tenant_registry import TenantRegistry

        registry = TenantRegistry(db_path)
        b_context = TenantContext(tenant_id=TENANT_B_ID, actor_subject="test")
        b_settings = service.get_settings(b_context, registry=registry)
        assert b_settings.retrieval_enabled is False  # Default
    finally:
        app.dependency_overrides.clear()


# --------------------------------------------------------------------------- #
# 8. Body-supplied tenant_id is rejected
# --------------------------------------------------------------------------- #
def test_body_supplied_tenant_id_rejected(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path, dev_tenant_id=TENANT_A_ID)
    app = client.app
    app.dependency_overrides[get_current_principal] = lambda: A
    try:
        response = client.patch(
            "/api/v1/tenant/retrieval-settings",
            json={"retrieval_enabled": True, "tenant_id": TENANT_B_ID},
        )
        assert response.status_code == 422  # Pydantic validation error (extra fields forbidden)
    finally:
        app.dependency_overrides.clear()


# --------------------------------------------------------------------------- #
# 9. Unknown request fields are rejected
# --------------------------------------------------------------------------- #
def test_unknown_request_fields_rejected(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path, dev_tenant_id=TENANT_A_ID)
    app = client.app
    app.dependency_overrides[get_current_principal] = lambda: A
    try:
        response = client.patch(
            "/api/v1/tenant/retrieval-settings",
            json={"retrieval_enabled": True, "unknown_field": "value"},
        )
        assert response.status_code == 422
    finally:
        app.dependency_overrides.clear()


# --------------------------------------------------------------------------- #
# 10. Invalid boolean values are rejected
# --------------------------------------------------------------------------- #
def test_invalid_boolean_rejected(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path, dev_tenant_id=TENANT_A_ID)
    app = client.app
    app.dependency_overrides[get_current_principal] = lambda: A
    try:
        for bad_value in ["true", "false", 1, 0, "yes", None, [], {}]:
            response = client.patch(
                "/api/v1/tenant/retrieval-settings",
                json={"retrieval_enabled": bad_value},
            )
            assert response.status_code == 422, f"Value {bad_value!r} should be rejected"
    finally:
        app.dependency_overrides.clear()


# --------------------------------------------------------------------------- #
# 11. Missing configuration defaults to disabled
# --------------------------------------------------------------------------- #
def test_missing_configuration_defaults_to_disabled(tmp_path: Path) -> None:
    # Database with tenant but NO retrieval settings row
    db_path = _provision_db(tmp_path, present={TENANT_A_ID}, enable_retrieval={})
    client, _ = _make_client(tmp_path, db_path=db_path, dev_tenant_id=TENANT_A_ID)
    app = client.app
    app.dependency_overrides[get_current_principal] = lambda: A
    try:
        response = client.get("/api/v1/tenant/retrieval-settings")
        assert response.status_code == 200
        data = response.json()
        assert data["retrieval_enabled"] is False
        assert data["updated_by"] == "system-default"
    finally:
        app.dependency_overrides.clear()


# --------------------------------------------------------------------------- #
# 12. Updating settings survives application restart
# --------------------------------------------------------------------------- #
def test_updating_settings_survives_restart(tmp_path: Path) -> None:
    db_path = _provision_db(tmp_path, enable_retrieval={TENANT_A_ID: False})

    # First app instance: update setting
    client1, _ = _make_client(tmp_path, db_path=db_path, dev_tenant_id=TENANT_A_ID)
    app1 = client1.app
    app1.dependency_overrides[get_current_principal] = lambda: A
    try:
        response = client1.patch(
            "/api/v1/tenant/retrieval-settings",
            json={"retrieval_enabled": True},
        )
        assert response.status_code == 200
        assert response.json()["retrieval_enabled"] is True
    finally:
        app1.dependency_overrides.clear()

    # Second app instance (simulates restart): verify persisted
    client2, _ = _make_client(tmp_path, db_path=db_path, dev_tenant_id=TENANT_A_ID)
    app2 = client2.app
    app2.dependency_overrides[get_current_principal] = lambda: A
    try:
        response = client2.get("/api/v1/tenant/retrieval-settings")
        assert response.status_code == 200
        assert response.json()["retrieval_enabled"] is True
    finally:
        app2.dependency_overrides.clear()


# --------------------------------------------------------------------------- #
# 13. Tenant settings never override the global kill switch
# --------------------------------------------------------------------------- #
def test_tenant_settings_never_override_global_kill_switch(tmp_path: Path) -> None:
    db_path = _provision_db(tmp_path, enable_retrieval={TENANT_A_ID: True})
    client, _ = _make_client(tmp_path, db_path=db_path, dev_tenant_id=TENANT_A_ID)
    app = client.app
    app.dependency_overrides[get_current_principal] = lambda: A
    try:
        response = client.get("/api/v1/tenant/retrieval-settings")
        assert response.status_code == 200
        data = response.json()
        assert data["retrieval_enabled"] is True  # Configured preference
        assert data["global_kill_switch_open"] is False  # Production gate closed
        assert data["retrieval_ready"] is False  # Effective readiness
        assert data["retrieval_reason"] == "tenant_retrieval_not_ready"  # Global gate reason
    finally:
        app.dependency_overrides.clear()


# --------------------------------------------------------------------------- #
# 14. Inactive tenants remain ineligible
# --------------------------------------------------------------------------- #
def test_inactive_tenant_ineligible(tmp_path: Path) -> None:
    db_path = _provision_db(tmp_path, statuses={TENANT_A_ID: "suspended"})
    client, _ = _make_client(tmp_path, db_path=db_path, dev_tenant_id=TENANT_A_ID)
    app = client.app
    app.dependency_overrides[get_current_principal] = lambda: A
    try:
        response = client.get("/api/v1/tenant/retrieval-settings")
        assert response.status_code == 200
        data = response.json()
        assert data["tenant_active"] is False
        assert data["tenant_status"] == "suspended"
        assert data["retrieval_ready"] is False
        assert data["retrieval_reason"] == "tenant_inactive"
    finally:
        app.dependency_overrides.clear()


# --------------------------------------------------------------------------- #
# 15. Unknown tenants fail closed
# --------------------------------------------------------------------------- #
def test_unknown_tenant_fails_closed(tmp_path: Path) -> None:
    # Tenant in JWT but not in database
    client, _ = _make_client(tmp_path, dev_tenant_id="unknown-tenant")
    app = client.app
    app.dependency_overrides[get_current_principal] = lambda: Principal(
        subject="user", roles=["admin"], tenant_id="unknown-tenant"
    )
    try:
        response = client.get("/api/v1/tenant/retrieval-settings")
        assert response.status_code == 404  # Fail closed: tenant not provisioned
    finally:
        app.dependency_overrides.clear()


# --------------------------------------------------------------------------- #
# 16. Concurrent setting updates remain consistent
# --------------------------------------------------------------------------- #
def test_concurrent_setting_updates_consistent(tmp_path: Path) -> None:
    db_path = _provision_db(tmp_path, enable_retrieval={TENANT_A_ID: False})
    errors: list[BaseException] = []
    results: list[dict] = []
    lock = threading.Lock()

    def worker(enabled: bool) -> None:
        try:
            client, _ = _make_client(tmp_path, db_path=db_path, dev_tenant_id=TENANT_A_ID)
            app = client.app
            app.dependency_overrides[get_current_principal] = lambda: Principal(
                subject="user", roles=["admin"], tenant_id=TENANT_A_ID
            )
            try:
                response = client.patch(
                    "/api/v1/tenant/retrieval-settings",
                    json={"retrieval_enabled": enabled},
                )
                with lock:
                    results.append({"enabled": enabled, "status": response.status_code})
            finally:
                app.dependency_overrides.clear()
        except BaseException as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(True,)),
        threading.Thread(target=worker, args=(False,)),
        threading.Thread(target=worker, args=(True,)),
        threading.Thread(target=worker, args=(False,)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert not errors, errors
    # All requests should succeed (200)
    assert all(r["status"] == 200 for r in results)

    # Final value should be one of the written values (last write wins, but consistent)
    client, _ = _make_client(tmp_path, db_path=db_path, dev_tenant_id=TENANT_A_ID)
    app = client.app
    app.dependency_overrides[get_current_principal] = lambda: A
    try:
        response = client.get("/api/v1/tenant/retrieval-settings")
        assert response.status_code == 200
        final_value = response.json()["retrieval_enabled"]
        assert final_value in (True, False)
    finally:
        app.dependency_overrides.clear()


# --------------------------------------------------------------------------- #
# 17. Responses do not expose internal database paths or sensitive metadata
# --------------------------------------------------------------------------- #
def test_responses_do_not_expose_sensitive_metadata(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path, dev_tenant_id=TENANT_A_ID)
    app = client.app
    app.dependency_overrides[get_current_principal] = lambda: A
    try:
        response = client.get("/api/v1/tenant/retrieval-settings")
        assert response.status_code == 200
        data = response.json()
        # Check no internal paths
        response_text = str(data)
        assert "sqlite" not in response_text.lower()
        assert ".db" not in response_text.lower()
        assert "path" not in response_text.lower()
        assert "chroma" not in response_text.lower()
        # Check only expected fields
        expected_fields = {
            "tenant_id",
            "retrieval_enabled",
            "updated_at",
            "updated_by",
            "tenant_status",
            "tenant_active",
            "has_indexed_knowledge",
            "retrieval_ready",
            "retrieval_reason",
            "global_kill_switch_open",
        }
        assert set(data.keys()) == expected_fields
    finally:
        app.dependency_overrides.clear()


# --------------------------------------------------------------------------- #
# Additional: PATCH with missing retrieval_enabled field
# --------------------------------------------------------------------------- #
def test_patch_missing_retrieval_enabled_rejected(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path, dev_tenant_id=TENANT_A_ID)
    app = client.app
    app.dependency_overrides[get_current_principal] = lambda: A
    try:
        response = client.patch(
            "/api/v1/tenant/retrieval-settings",
            json={},
        )
        assert response.status_code == 422
    finally:
        app.dependency_overrides.clear()


# --------------------------------------------------------------------------- #
# Additional: PATCH returns updated readiness
# --------------------------------------------------------------------------- #
def test_patch_returns_updated_readiness(tmp_path: Path) -> None:
    db_path = _provision_db(tmp_path, enable_retrieval={TENANT_A_ID: False})
    client, _ = _make_client(tmp_path, db_path=db_path, dev_tenant_id=TENANT_A_ID)
    app = client.app
    app.dependency_overrides[get_current_principal] = lambda: A
    try:
        response = client.patch(
            "/api/v1/tenant/retrieval-settings",
            json={"retrieval_enabled": True},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["retrieval_enabled"] is True
        assert data["updated_by"] == "user-a"
        assert data["tenant_id"] == TENANT_A_ID
        assert data["global_kill_switch_open"] is False
    finally:
        app.dependency_overrides.clear()
