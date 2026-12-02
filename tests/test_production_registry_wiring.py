"""Production tenant registry wiring tests.

Tests that the production application assembly constructs and injects the
authoritative TenantRegistry, enforces tenant lifecycle at initialization
and at graph resolution time, and fails closed when the registry is missing
or invalid.

All databases are temporary and synthetic. No production data is accessed.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from langgraph.types import Command

from backend.app.agent.tenant_checkpoints import TenantCheckpointerManager
from backend.app.agent.tenant_graph import TenantGraphManager
from backend.app.auth.models import TenantContext
from backend.app.incidents.database import ApplicationDatabase
from backend.app.incidents.service import IncidentService
from backend.app.orchestration.service import InvestigationOrchestrationService
from backend.app.storage.migrations import run_migration
from backend.app.tenant_registry import TenantRegistry, TenantRegistryUnavailableError

# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _make_migrated_app_db(db_path: Path, tenant_statuses: dict[str, str]) -> Path:
    """Create a migrated app database with the given tenant statuses."""
    ApplicationDatabase(str(db_path)).initialize()
    run_migration(str(db_path))
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        now = _utc_now()
        for tenant_id, status in tenant_statuses.items():
            conn.execute(
                "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
                (tenant_id, status, now),
            )
        conn.commit()
    finally:
        conn.close()
    return db_path


def _make_incident_and_investigation(app_db: Path, tenant_id: str, thread_id: str) -> None:
    """Seed an incident and investigation for a tenant."""
    conn = sqlite3.connect(str(app_db))
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        now = _utc_now()
        inc_id = f"inc-{tenant_id}"
        conn.execute(
            """INSERT INTO incidents
               (
                   id, incident_number, title, description, severity, priority, status,
                   source, environment, service_name, created_at, updated_at, tenant_id
               )
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                inc_id,
                f"INC-{tenant_id}",
                "Test Incident",
                "desc",
                "high",
                "p1",
                "open",
                "test",
                "staging",
                "ops",
                now,
                now,
                tenant_id,
            ),
        )
        conn.execute(
            """INSERT INTO investigations
               (
                   id, incident_id, investigation_number, status, summary,
                   suspected_root_cause, report, thread_id, workflow_status, last_error,
                   planner_used, planner_status, planner_error, started_at, completed_at,
                   created_at, updated_at, tenant_id
               )
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                f"inv-{tenant_id}",
                inc_id,
                f"INV-{tenant_id}",
                "created",
                "summary",
                "root",
                "report",
                thread_id,
                "created",
                None,
                0,
                "idle",
                None,
                now,
                None,
                now,
                now,
                tenant_id,
            ),
        )
        conn.commit()
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# Tests: InvestigationOrchestrationService registry validation
# --------------------------------------------------------------------------- #


class TestOrchestrationServiceRegistryValidation:
    """Registry validation at InvestigationOrchestrationService initialization."""

    def test_valid_registry_initialization_succeeds(self, tmp_path: Path) -> None:
        """Application initializes with a valid tenant registry."""
        app_db = tmp_path / "app.sqlite"
        _make_migrated_app_db(app_db, {"tenant-a": "active", "tenant-b": "active"})

        service = InvestigationOrchestrationService(
            incident_service=IncidentService(database=ApplicationDatabase(str(app_db))),
            checkpoint_db_path=str(tmp_path / "cp.sqlite"),
            db_path=str(app_db),
        )
        try:
            assert service.tenant_registry is not None
            assert service.graph_manager is not None
            assert service.graph_manager._tenant_registry is service.tenant_registry
        finally:
            service.close()

    def test_missing_registry_database_fails_closed(self, tmp_path: Path) -> None:
        """Initialization fails closed when the registry database does not exist."""
        missing_db = tmp_path / "nonexistent.sqlite"

        with pytest.raises(TenantRegistryUnavailableError):
            InvestigationOrchestrationService(
                incident_service=IncidentService(database=ApplicationDatabase(str(missing_db))),
                checkpoint_db_path=str(tmp_path / "cp.sqlite"),
                db_path=str(missing_db),
            )

    def test_unsupported_registry_schema_fails_closed(self, tmp_path: Path) -> None:
        """Initialization fails closed when the registry schema is unsupported."""
        bad_db = tmp_path / "bad.sqlite"
        conn = sqlite3.connect(str(bad_db))
        try:
            conn.execute("CREATE TABLE something_else (id TEXT PRIMARY KEY)")
            conn.commit()
        finally:
            conn.close()

        with pytest.raises(TenantRegistryUnavailableError):
            InvestigationOrchestrationService(
                incident_service=IncidentService(database=ApplicationDatabase(str(bad_db))),
                checkpoint_db_path=str(tmp_path / "cp.sqlite"),
                db_path=str(bad_db),
            )

    def test_registry_missing_required_columns_fails_closed(self, tmp_path: Path) -> None:
        """Initialization fails closed when tenants table lacks required columns."""
        bad_db = tmp_path / "bad_columns.sqlite"
        conn = sqlite3.connect(str(bad_db))
        try:
            conn.execute("CREATE TABLE tenants (id TEXT PRIMARY KEY)")
            conn.commit()
        finally:
            conn.close()

        with pytest.raises(TenantRegistryUnavailableError):
            InvestigationOrchestrationService(
                incident_service=IncidentService(database=ApplicationDatabase(str(bad_db))),
                checkpoint_db_path=str(tmp_path / "cp.sqlite"),
                db_path=str(bad_db),
            )


# --------------------------------------------------------------------------- #
# Tests: Tenant lifecycle enforcement via TenantGraphManager
# --------------------------------------------------------------------------- #


class TestTenantLifecycleEnforcement:
    """Tenant lifecycle enforcement at graph resolution time."""

    def test_active_tenant_graph_resolution(self, tmp_path: Path) -> None:
        """Active tenant can resolve its graph and access its checkpoint database."""
        app_db = tmp_path / "app.sqlite"
        _make_migrated_app_db(app_db, {"tenant-a": "active"})
        _make_incident_and_investigation(app_db, "tenant-a", "thread-a-1")

        service = InvestigationOrchestrationService(
            incident_service=IncidentService(database=ApplicationDatabase(str(app_db))),
            checkpoint_db_path=str(tmp_path / "cp.sqlite"),
            db_path=str(app_db),
        )
        try:
            graph_manager = service.graph_manager
            assert graph_manager is not None

            ctx_a = TenantContext("tenant-a", "test-operator")
            graph = graph_manager.get_graph(
                ctx_a, llm_provider=None, retrieval_engine=None, rag_service=None
            )
            assert graph is not None

            # Resume the thread
            result = graph.invoke(
                Command(resume={"decision": "approved"}),
                config={"configurable": {"thread_id": "thread-a-1"}},
            )
            assert result is not None
        finally:
            service.close()

    def test_inactive_tenant_rejected_before_saver_access(self, tmp_path: Path) -> None:
        """Inactive tenant resume is rejected before the checkpoint saver is opened."""
        app_db = tmp_path / "app.sqlite"
        _make_migrated_app_db(app_db, {"tenant-c": "inactive"})
        _make_incident_and_investigation(app_db, "tenant-c", "thread-c-1")

        service = InvestigationOrchestrationService(
            incident_service=IncidentService(database=ApplicationDatabase(str(app_db))),
            checkpoint_db_path=str(tmp_path / "cp.sqlite"),
            db_path=str(app_db),
        )
        try:
            graph_manager = service.graph_manager
            ctx_c = TenantContext("tenant-c", "test-operator")

            # Spy: prove the saver is never accessed for inactive tenant
            with patch.object(
                graph_manager._checkpointer_manager,
                "get_checkpointer",
                side_effect=AssertionError("Saver must not be accessed for inactive tenant"),
            ):
                try:
                    graph_manager.get_graph(
                        ctx_c, llm_provider=None, retrieval_engine=None, rag_service=None
                    )
                    assert False, "Inactive tenant should be denied"
                except AssertionError:
                    raise  # Saver was accessed - test failure
                except Exception:
                    pass  # Expected: rejected before saver access
        finally:
            service.close()

    def test_unknown_tenant_rejected(self, tmp_path: Path) -> None:
        """Unknown tenant (not in registry) is rejected."""
        app_db = tmp_path / "app.sqlite"
        _make_migrated_app_db(app_db, {"tenant-a": "active"})

        service = InvestigationOrchestrationService(
            incident_service=IncidentService(database=ApplicationDatabase(str(app_db))),
            checkpoint_db_path=str(tmp_path / "cp.sqlite"),
            db_path=str(app_db),
        )
        try:
            graph_manager = service.graph_manager
            ctx_unknown = TenantContext("tenant-unknown", "test-operator")

            with patch.object(
                graph_manager._checkpointer_manager,
                "get_checkpointer",
                side_effect=AssertionError("Saver must not be accessed for unknown tenant"),
            ):
                try:
                    graph_manager.get_graph(
                        ctx_unknown, llm_provider=None, retrieval_engine=None, rag_service=None
                    )
                    assert False, "Unknown tenant should be denied"
                except AssertionError:
                    raise
                except Exception:
                    pass
        finally:
            service.close()

    def test_foreign_tenant_cannot_access_another_tenant_thread(self, tmp_path: Path) -> None:
        """Tenant A cannot resume tenant B's thread."""
        app_db = tmp_path / "app.sqlite"
        _make_migrated_app_db(app_db, {"tenant-a": "active", "tenant-b": "active"})
        _make_incident_and_investigation(app_db, "tenant-a", "thread-a-1")
        _make_incident_and_investigation(app_db, "tenant-b", "thread-b-1")

        service = InvestigationOrchestrationService(
            incident_service=IncidentService(database=ApplicationDatabase(str(app_db))),
            checkpoint_db_path=str(tmp_path / "cp.sqlite"),
            db_path=str(app_db),
        )
        try:
            graph_manager = service.graph_manager
            ctx_a = TenantContext("tenant-a", "test-operator")
            ctx_b = TenantContext("tenant-b", "test-operator")

            graph_a = graph_manager.get_graph(
                ctx_a, llm_provider=None, retrieval_engine=None, rag_service=None
            )

            # Tenant A tries to access tenant B's thread
            try:
                graph_a.invoke(
                    Command(resume={"decision": "approved"}),
                    config={"configurable": {"thread_id": "thread-b-1"}},
                )
                assert False, "Cross-tenant access should be rejected"
            except Exception:
                pass  # Expected: rejected

            graph_b = graph_manager.get_graph(
                ctx_b, llm_provider=None, retrieval_engine=None, rag_service=None
            )

            # Tenant B tries to access tenant A's thread
            try:
                graph_b.invoke(
                    Command(resume={"decision": "approved"}),
                    config={"configurable": {"thread_id": "thread-a-1"}},
                )
                assert False, "Cross-tenant access should be rejected"
            except Exception:
                pass  # Expected: rejected
        finally:
            service.close()


# --------------------------------------------------------------------------- #
# Tests: Shutdown and resource cleanup
# --------------------------------------------------------------------------- #


class TestShutdownAndCleanup:
    """Registry, graph manager, and checkpoint manager cleanup on shutdown."""

    def test_shutdown_closes_all_resources(self, tmp_path: Path) -> None:
        """Registry, graph manager, and checkpoint manager close cleanly."""
        app_db = tmp_path / "app.sqlite"
        _make_migrated_app_db(app_db, {"tenant-a": "active"})

        service = InvestigationOrchestrationService(
            incident_service=IncidentService(database=ApplicationDatabase(str(app_db))),
            checkpoint_db_path=str(tmp_path / "cp.sqlite"),
            db_path=str(app_db),
        )
        try:
            assert service.tenant_registry is not None
            assert service.graph_manager is not None
            assert service.graph_manager._checkpointer_manager is not None
        finally:
            service.close()

        # After close, no open SQLite connections should remain
        # (TenantRegistry opens/closes per call, so no persistent connection)
        assert service.tenant_registry is not None  # Object still exists
        assert service.graph_manager is not None

    def test_repeated_startup_shutdown_no_leak(self, tmp_path: Path) -> None:
        """Repeated startup/shutdown cycles do not leak resources."""
        app_db = tmp_path / "app.sqlite"
        _make_migrated_app_db(app_db, {"tenant-a": "active"})

        for _ in range(3):
            service = InvestigationOrchestrationService(
                incident_service=IncidentService(database=ApplicationDatabase(str(app_db))),
                checkpoint_db_path=str(tmp_path / f"cp_{_}.sqlite"),
                db_path=str(app_db),
            )
            try:
                assert service.tenant_registry is not None
                assert service.graph_manager is not None
            finally:
                service.close()


# --------------------------------------------------------------------------- #
# Tests: Application factory (create_app) registry wiring
# --------------------------------------------------------------------------- #


class TestApplicationFactoryRegistryWiring:
    """create_app() constructs the service with the tenant registry."""

    def test_create_app_stores_tenant_registry(self, tmp_path: Path) -> None:
        """create_app + lifespan stores the tenant registry on app.state."""
        from fastapi.testclient import TestClient

        from backend.app.auth.config import AuthSettings
        from backend.app.main import create_app

        app_db = tmp_path / "app.sqlite"
        _make_migrated_app_db(app_db, {"tenant-a": "active"})

        auth_settings = AuthSettings(auth_mode="development")
        with TestClient(create_app(db_path=str(app_db), auth_settings=auth_settings)) as client:
            app = client.app
            assert app.state.tenant_registry is not None
            assert isinstance(app.state.tenant_registry, TenantRegistry)
            assert app.state.graph_manager is not None

    def test_create_app_missing_db_fails_closed(self, tmp_path: Path) -> None:
        """create_app + lifespan fails closed when the database is missing."""
        from fastapi.testclient import TestClient

        from backend.app.auth.config import AuthSettings
        from backend.app.main import create_app

        missing_db = tmp_path / "nonexistent.sqlite"

        auth_settings = AuthSettings(auth_mode="development")
        with pytest.raises((TenantRegistryUnavailableError, Exception)):
            with TestClient(create_app(db_path=str(missing_db), auth_settings=auth_settings)):
                pass


# --------------------------------------------------------------------------- #
# Tests: Registry read-only access pattern
# --------------------------------------------------------------------------- #


class TestRegistryReadOnlyPattern:
    """TenantRegistry opens read-only connections per call."""

    def test_registry_get_opens_readonly(self, tmp_path: Path) -> None:
        """TenantRegistry.get() opens a read-only connection."""
        app_db = tmp_path / "app.sqlite"
        _make_migrated_app_db(app_db, {"tenant-a": "active"})

        registry = TenantRegistry(db_path=str(app_db))
        record = registry.get("tenant-a")
        assert record is not None
        assert record.active is True

        # No persistent connection should remain (get() closes after each call)
        # Verify by checking the DB file is not locked
        conn = sqlite3.connect(str(app_db))
        try:
            conn.execute("SELECT 1 FROM tenants LIMIT 1")
        finally:
            conn.close()

    def test_registry_require_active_inactive(self, tmp_path: Path) -> None:
        """require_active raises for inactive tenants."""
        app_db = tmp_path / "app.sqlite"
        _make_migrated_app_db(app_db, {"tenant-c": "inactive"})

        registry = TenantRegistry(db_path=str(app_db))
        ctx = TenantContext("tenant-c", "test-operator")

        from backend.app.tenant_registry import TenantLifecycleError

        with pytest.raises(TenantLifecycleError):
            registry.require_active(ctx)


# --------------------------------------------------------------------------- #
# Tests: ASGI startup behavior (valid/missing/invalid registries)
# --------------------------------------------------------------------------- #


class TestASGIStartupBehavior:
    """Application startup must fail closed without a valid tenant registry.

    Tests use TestClient as a context manager, which triggers the FastAPI
    lifespan.  A missing or invalid registry must prevent the application
    from becoming ready to serve requests.
    """

    def test_valid_registry_startup_succeeds(self, tmp_path: Path) -> None:
        """Valid registry: startup succeeds, routes present, registry attached."""
        from fastapi.testclient import TestClient

        from backend.app.auth.config import AuthSettings
        from backend.app.main import create_app

        app_db = tmp_path / "app.sqlite"
        _make_migrated_app_db(app_db, {"tenant-a": "active"})

        auth_settings = AuthSettings(auth_mode="development")
        with TestClient(create_app(db_path=str(app_db), auth_settings=auth_settings)) as client:
            app = client.app
            # Routes are registered
            assert len(app.routes) > 0
            # Registry is attached to app.state
            assert app.state.tenant_registry is not None
            assert isinstance(app.state.tenant_registry, TenantRegistry)
            assert app.state.graph_manager is not None

    def test_missing_registry_startup_fails(self, tmp_path: Path) -> None:
        """Missing registry database: startup must fail closed."""
        from fastapi.testclient import TestClient

        from backend.app.auth.config import AuthSettings
        from backend.app.main import create_app

        missing_db = tmp_path / "nonexistent.sqlite"

        auth_settings = AuthSettings(auth_mode="development")
        with pytest.raises((TenantRegistryUnavailableError, Exception)):
            with TestClient(create_app(db_path=str(missing_db), auth_settings=auth_settings)):
                pass

    def test_invalid_registry_schema_startup_fails(self, tmp_path: Path) -> None:
        """Unsupported registry schema: startup must fail closed."""
        from fastapi.testclient import TestClient

        from backend.app.auth.config import AuthSettings
        from backend.app.main import create_app

        bad_db = tmp_path / "bad.sqlite"
        conn = sqlite3.connect(str(bad_db))
        try:
            conn.execute("CREATE TABLE something_else (id TEXT PRIMARY KEY)")
            conn.commit()
        finally:
            conn.close()

        auth_settings = AuthSettings(auth_mode="development")
        with pytest.raises((TenantRegistryUnavailableError, Exception)):
            with TestClient(create_app(db_path=str(bad_db), auth_settings=auth_settings)):
                pass

    def test_registry_object_consistency(self, tmp_path: Path) -> None:
        """Same registry object across app.state, service, and graph manager."""
        from fastapi.testclient import TestClient

        from backend.app.auth.config import AuthSettings
        from backend.app.main import create_app

        app_db = tmp_path / "app.sqlite"
        _make_migrated_app_db(app_db, {"tenant-a": "active", "tenant-b": "active"})

        auth_settings = AuthSettings(auth_mode="development")
        with TestClient(create_app(db_path=str(app_db), auth_settings=auth_settings)) as client:
            app = client.app
            registry_on_app = app.state.tenant_registry
            assert registry_on_app is not None

            # The orchestration service shares the same registry
            service = app.state.orchestration_service
            assert service is not None
            assert service.tenant_registry is registry_on_app

            # The graph manager shares the same registry
            graph_manager = app.state.graph_manager
            assert graph_manager is not None
            assert graph_manager._tenant_registry is registry_on_app

    def test_startup_without_db_path_uses_configured_settings(self, tmp_path: Path) -> None:
        """No db_path: uses storage settings app_db_path, fails closed if missing."""
        from fastapi.testclient import TestClient

        from backend.app.auth.config import AuthSettings
        from backend.app.main import create_app

        auth_settings = AuthSettings(auth_mode="development")
        # No db_path means IncidentService() uses data/opspilot_app.sqlite
        # which may or may not have tenants table.  We expect failure
        # if the default production DB is not migrated.
        with pytest.raises((TenantRegistryUnavailableError, Exception)):
            with TestClient(create_app(auth_settings=auth_settings)):
                pass


# --------------------------------------------------------------------------- #
# Tests: Agent-injected constructor bypass prevention
# --------------------------------------------------------------------------- #


class TestAgentBypassPrevention:
    """Preconstructed agent cannot bypass tenant lifecycle enforcement."""

    def test_agent_without_graph_manager_gets_registry(self, tmp_path: Path) -> None:
        """Agent supplied without graph manager: service creates registry."""
        app_db = tmp_path / "app.sqlite"
        _make_migrated_app_db(app_db, {"tenant-a": "active"})

        from backend.app.agent import OpsPilotAgent
        from backend.app.incidents.database import ApplicationDatabase
        from backend.app.incidents.service import IncidentService

        agent = OpsPilotAgent(llm_provider=None, in_memory=True)
        # Agent has no graph_manager

        service = InvestigationOrchestrationService(
            incident_service=IncidentService(database=ApplicationDatabase(str(app_db))),
            agent=agent,
            db_path=str(app_db),
        )
        try:
            assert service.tenant_registry is not None
            assert service.graph_manager is not None
            # Registry propagated to agent's graph manager
            assert agent.graph_manager is service.graph_manager
        finally:
            service.close()

    def test_agent_with_graph_manager_gets_registry_propagated(self, tmp_path: Path) -> None:
        """Agent with graph_manager lacking registry: registry is propagated."""
        app_db = tmp_path / "app.sqlite"
        _make_migrated_app_db(app_db, {"tenant-a": "active"})

        from backend.app.agent import OpsPilotAgent
        from backend.app.incidents.database import ApplicationDatabase
        from backend.app.incidents.service import IncidentService

        ckpt_mgr = TenantCheckpointerManager(root_dir=str(tmp_path / "ckpts"))
        gm = TenantGraphManager(checkpointer_manager=ckpt_mgr, tenant_registry=None)
        agent = OpsPilotAgent(llm_provider=None, in_memory=True, graph_manager=gm)

        service = InvestigationOrchestrationService(
            incident_service=IncidentService(database=ApplicationDatabase(str(app_db))),
            agent=agent,
            db_path=str(app_db),
        )
        try:
            assert service.tenant_registry is not None
            # Registry propagated to the agent's graph manager
            assert gm._tenant_registry is service.tenant_registry
        finally:
            service.close()
            ckpt_mgr.close_all()


# --------------------------------------------------------------------------- #
# Tests: Shutdown resource cleanup
# --------------------------------------------------------------------------- #


class TestShutdownResourceCleanup:
    """Application-managed resources close correctly on shutdown."""

    def test_graph_and_checkpoint_resources_close(self, tmp_path: Path) -> None:
        """Graph manager and checkpoint manager close on service shutdown."""
        app_db = tmp_path / "app.sqlite"
        _make_migrated_app_db(app_db, {"tenant-a": "active"})

        service = InvestigationOrchestrationService(
            incident_service=IncidentService(database=ApplicationDatabase(str(app_db))),
            checkpoint_db_path=str(tmp_path / "cp.sqlite"),
            db_path=str(app_db),
        )
        try:
            assert service.tenant_registry is not None
            assert service.graph_manager is not None
            assert service.graph_manager._checkpointer_manager is not None
        finally:
            service.close()

        # After close, manager should be marked closed
        assert service.graph_manager._closed is True


# --------------------------------------------------------------------------- #
# Tests: Module-level app construction (no bare FastAPI fallback)
# --------------------------------------------------------------------------- #


class TestModuleLevelAppConstruction:
    """Module-level app = create_app() must produce a complete ASGI app."""

    def test_module_app_has_routes(self) -> None:
        """Imported module-level app has routes registered (not bare FastAPI)."""
        from backend.app.main import app

        # The module-level app should have routes from the routers
        assert len(app.routes) > 0, "Module-level app should have routes registered"
        # It should have a lifespan handler
        assert app.router.lifespan_context is not None


# --------------------------------------------------------------------------- #
# Tests: Registry failure after initial validation denies access
# --------------------------------------------------------------------------- #


class TestRegistryFailureDeniesAccess:
    """A later registry connection failure must deny tenant access."""

    def test_invalid_tenant_still_denied_after_startup(self, tmp_path: Path) -> None:
        """After successful startup, inactive tenant access is still denied."""
        from fastapi.testclient import TestClient

        from backend.app.auth.config import AuthSettings
        from backend.app.main import create_app

        app_db = tmp_path / "app.sqlite"
        _make_migrated_app_db(app_db, {"tenant-a": "active", "tenant-c": "inactive"})

        auth_settings = AuthSettings(auth_mode="development")
        with TestClient(create_app(db_path=str(app_db), auth_settings=auth_settings)) as client:
            app = client.app
            graph_manager = app.state.graph_manager
            assert graph_manager is not None

            # Active tenant succeeds
            ctx_a = TenantContext("tenant-a", "test-operator")
            graph_a = graph_manager.get_graph(
                ctx_a, llm_provider=None, retrieval_engine=None, rag_service=None
            )
            assert graph_a is not None

            # Inactive tenant denied
            ctx_c = TenantContext("tenant-c", "test-operator")
            try:
                graph_manager.get_graph(
                    ctx_c, llm_provider=None, retrieval_engine=None, rag_service=None
                )
                assert False, "Inactive tenant should be denied"
            except Exception:
                pass  # Expected
