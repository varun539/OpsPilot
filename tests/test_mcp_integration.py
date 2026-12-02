from __future__ import annotations

from pathlib import Path

import anyio
from conftest import provision_tenant_database
from mcp.client._memory import InMemoryTransport
from mcp.client.session import ClientSession

from backend.app.auth.models import TenantContext
from backend.app.incidents import IncidentService
from backend.app.mcp_server import create_dependencies, create_server


def _run(coro):
    return anyio.run(coro)


def test_incident_tools_fail_closed_without_tenant_transport(
    migrated_app_db: Path, tenant_context: TenantContext
) -> None:
    # MCP has no authenticated tenant identity yet, so writes and reads fail
    # closed rather than returning global tenant data.
    service = IncidentService(db_path=migrated_app_db)
    incident = service.create_incident(
        title="API 500", severity="high", tenant=tenant_context
    )

    async def main():
        deps = create_dependencies(db_path=str(migrated_app_db), incident_service=service)
        server = create_server(deps)
        async with InMemoryTransport(server) as streams:
            read, write = streams
            async with ClientSession(read, write) as session:
                await session.initialize()
                created = await session.call_tool(
                    "create_incident",
                    {"title": "API 500", "severity": "high"},
                )
                assert created.is_error is True
                fetched = await session.call_tool("get_incident", {"incident_id": incident.id})
                assert fetched.is_error is True
                rendered = " ".join(
                    getattr(part, "text", "") for part in fetched.content
                )
                assert "Traceback" not in rendered
                assert "API 500" not in rendered

    _run(main)


def test_list_incidents_and_filter(
    migrated_app_db: Path, tenant_context: TenantContext
) -> None:
    service = IncidentService(db_path=migrated_app_db)
    service.create_incident(title="a", severity="high", tenant=tenant_context)
    service.create_incident(title="b", severity="low", tenant=tenant_context)

    async def main():
        deps = create_dependencies(db_path=str(migrated_app_db), incident_service=service)
        server = create_server(deps)
        async with InMemoryTransport(server) as streams:
            read, write = streams
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool(
                    "list_incidents", {"limit": 10, "severity": "high"}
                )
                assert result.is_error is True

    _run(main)


def test_create_ticket_and_list(
    migrated_app_db: Path, tenant_context: TenantContext
) -> None:
    service = IncidentService(db_path=migrated_app_db)
    incident = service.create_incident(title="incident", tenant=tenant_context)

    async def main():
        deps = create_dependencies(db_path=str(migrated_app_db), incident_service=service)
        server = create_server(deps)
        async with InMemoryTransport(server) as streams:
            read, write = streams
            async with ClientSession(read, write) as session:
                await session.initialize()
                incident_id = incident.id
                # MCP has no tenant identity yet; create_ticket is fail-closed until MCP auth lands.
                ticket = await session.call_tool(
                    "create_ticket",
                    {"incident_id": incident_id, "title": "ticket", "priority": "high"},
                )
                assert ticket.is_error is True, "Phase 26.3.1b: MCP create_ticket must fail closed"

    _run(main)


def test_missing_records_handled(tmp_path: Path) -> None:
    async def main():
        deps = create_dependencies(db_path=str(tmp_path / "app.sqlite"), incident_service=None)
        server = create_server(deps)
        async with InMemoryTransport(server) as streams:
            read, write = streams
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool("get_incident", {"incident_id": "missing"})
                assert result.is_error is True
                ticket = await session.call_tool("get_ticket", {"ticket_id": "missing"})
                assert ticket.is_error is True
                investigation = await session.call_tool(
                    "get_investigation", {"investigation_id": "missing"}
                )
                assert investigation.is_error is True

    _run(main)


def test_incident_history_and_investigation_evidence_fail_closed(
    migrated_app_db: Path, tenant_context: TenantContext
) -> None:
    db_path = str(migrated_app_db)
    service = IncidentService(db_path=db_path)
    incident = service.create_incident(title="x", tenant=tenant_context)
    investigation = service.create_investigation(incident_id=incident.id, tenant=tenant_context)
    report = {
        "summary": "done",
        "root_cause_hypotheses": [{"title": "db pool"}],
        "confidence": 0.9,
    }
    service.persist_investigation_report(
        investigation.id, report, tenant=tenant_context
    )
    service.store_evidence(
        investigation.id, "log", source="logs", content={"pattern": "boom"}, tenant=tenant_context
    )

    async def main():
        deps = create_dependencies(db_path=db_path, incident_service=service)
        server = create_server(deps)
        async with InMemoryTransport(server) as streams:
            read, write = streams
            async with ClientSession(read, write) as session:
                await session.initialize()
                history = await session.call_tool(
                    "get_incident_history", {"incident_id": incident.id}
                )
                assert history.is_error is True
                inv = await session.call_tool(
                    "get_investigation", {"investigation_id": investigation.id}
                )
                assert inv.is_error is True
                evidence = await session.call_tool(
                    "list_investigation_evidence",
                    {"investigation_id": investigation.id},
                )
                assert evidence.is_error is True

    _run(main)


def test_invalid_incident_reference_rejected(tmp_path: Path) -> None:
    async def main():
        deps = create_dependencies(db_path=str(tmp_path / "app.sqlite"))
        server = create_server(deps)
        async with InMemoryTransport(server) as streams:
            read, write = streams
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool(
                    "create_ticket", {"incident_id": "missing", "title": "t"}
                )
                assert result.is_error is True

    _run(main)


def test_application_db_separate_from_checkpoint(
    tmp_path: Path, tenant_context: TenantContext
) -> None:
    db_path = provision_tenant_database(tmp_path / "app.sqlite")
    checkpoint_path = tmp_path / "checkpoint.sqlite"
    service = IncidentService(db_path=db_path)

    async def main():
        deps = create_dependencies(db_path=str(db_path), incident_service=service)
        server = create_server(deps)
        async with InMemoryTransport(server) as streams:
            read, write = streams
            async with ClientSession(read, write) as session:
                await session.initialize()
                await session.call_tool("create_incident", {"title": "x"})
    _run(main)
    service.create_incident(title="x", tenant=tenant_context)
    assert db_path.exists()
    assert not checkpoint_path.exists()


def test_knowledge_base_search_fails_closed_until_tenant_partitioning(
    tmp_path: Path,
) -> None:
    class ExplodingEngine:
        def search(self, *args, **kwargs):  # pragma: no cover - must not run
            raise AssertionError("global retrieval must not be consulted")

    async def main():
        deps = create_dependencies(db_path=str(tmp_path / "app.sqlite"))
        deps.search_engine = ExplodingEngine()
        server = create_server(deps)
        async with InMemoryTransport(server) as streams:
            read, write = streams
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool(
                    "search_knowledge_base",
                    {"query": "database connection pool", "top_k": 3},
                )
                assert result.is_error is True
                text = " ".join(getattr(part, "text", "") for part in result.content)
                assert "knowledge base search unavailable" in text
                assert result.structured_content is None

    _run(main)


def test_input_length_limit_enforced(tmp_path: Path) -> None:
    async def main():
        deps = create_dependencies(db_path=str(tmp_path / "app.sqlite"))
        server = create_server(deps)
        async with InMemoryTransport(server) as streams:
            read, write = streams
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool(
                    "analyze_logs", {"log_text": "x" * 300000}
                )
                assert result.is_error is True

    _run(main)