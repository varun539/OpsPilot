#!/usr/bin/env python
"""Phase 5A — opt-in live end-to-end verification of the existing OpsPilot agent.

This command makes **real external LLM calls**. It is never imported or run by
the normal test suite. It uses only synthetic data under ``data/phase5a_live/``.

What it exercises, without mocks:

* the configured zero-cost LLM provider (Gemini by default) through the
  existing ``backend.app.llm`` factory;
* the pinned sentence-transformers embedding model from the local cache;
* a persistent ChromaDB collection in a temporary directory;
* real BM25 indexing and Reciprocal Rank Fusion hybrid retrieval;
* the existing ``RAGService`` and citation validator;
* the existing LangGraph investigation graph and orchestration service,
  including the human-review interrupt and checkpoint-based resume;
* tenant-scoped retrieval and persistence with a synthetic provisioned tenant.

Isolation: the temporary application database, checkpoint directory and
ChromaDB directory are created under a private temporary root. The production
``PRODUCTION_ISOLATION_GATE`` is untouched and remains closed. Temporary,
synthetic corpora use the repository's existing ``synthetic_corpus_gate()``
test seam, and every retrieval call still passes the full tenant ownership and
readiness checks.

Usage::

    export GEMINI_API_KEY=...
    export OPSPILOT_LLM_MODEL=gemini-3.1-flash-lite   # a free-tier model
    .venv/bin/python scripts/phase5a_live_verification.py

Exit codes: 0 all assertions passed, 1 a verification assertion failed,
2 the environment/configuration is not ready (no provider call attempted).
"""

# ruff: noqa: E402

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = Path(__file__).resolve().parent
for entry in (str(REPO_ROOT), str(SCRIPTS_DIR)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from provision_tenant import provision_tenant  # noqa: E402

from backend.app.agent.models import InvestigationRequest  # noqa: E402
from backend.app.auth.models import TenantContext  # noqa: E402
from backend.app.embeddings import (  # noqa: E402
    EXPECTED_DIMENSION,
    MODEL_ID,
    MODEL_REVISION,
    load_embedding_model,
)
from backend.app.incidents import IncidentService  # noqa: E402
from backend.app.incidents.database import ApplicationDatabase  # noqa: E402
from backend.app.indexing import index_knowledge_base  # noqa: E402
from backend.app.llm.config import LLMConfig  # noqa: E402
from backend.app.llm.factory import create_llm_provider  # noqa: E402
from backend.app.orchestration.schemas import InvestigationStartRequest  # noqa: E402
from backend.app.orchestration.service import InvestigationOrchestrationService  # noqa: E402
from backend.app.rag.generator import RAGService  # noqa: E402
from backend.app.retrieval import (  # noqa: E402
    BM25SearchEngine,
    HybridSearchEngine,
    SemanticSearchEngine,
)
from backend.app.retrieval_scope import synthetic_corpus_gate  # noqa: E402
from backend.app.storage.migrations import run_migration  # noqa: E402
from backend.app.tenant_registry import TenantRegistry  # noqa: E402
from backend.app.tenant_retrieval_settings import (  # noqa: E402
    TenantRetrievalSettingsService,
)
from backend.app.vectorstore import ChromaVectorStore  # noqa: E402

DEFAULT_SCENARIO = REPO_ROOT / "data" / "phase5a_live" / "incident.json"
DEFAULT_KNOWLEDGE_BASE = REPO_ROOT / "data" / "phase5a_live" / "knowledge_base"

SYNTHETIC_TENANT_ID = "phase5a-demo-tenant"
SYNTHETIC_OPERATOR = "phase5a-operator"
COLLECTION_NAME = "phase5a_live_embeddings"


class HarnessBlocked(RuntimeError):
    """The environment cannot support a live verification run."""


class HarnessAssertionError(AssertionError):
    """A structural or functional invariant of the live run failed."""


class Principal:
    """Minimal authenticated principal for the synthetic operator."""

    def __init__(self, subject: str) -> None:
        self.subject = subject


class CountingProvider:
    """Transparent wrapper that records real provider call metrics.

    It delegates every call to the real provider; it never fabricates output
    and never retries.
    """

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.calls: list[dict[str, Any]] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    @property
    def provider_name(self) -> str:
        return str(getattr(self._inner, "provider_name", type(self._inner).__name__))

    @property
    def model(self) -> str:
        return str(getattr(self._inner, "model", ""))

    @property
    def config(self) -> Any:
        return getattr(self._inner, "config", None)

    def generate_structured(self, **kwargs: Any) -> Any:
        started = time.perf_counter()
        record: dict[str, Any] = {"ok": False}
        try:
            result = self._inner.generate_structured(**kwargs)
            record["ok"] = True
            return result
        finally:
            record["latency_ms"] = round((time.perf_counter() - started) * 1000, 1)
            record["schema"] = getattr(kwargs.get("output_schema"), "__name__", "")
            usage = getattr(locals().get("result", None), "usage", None)
            if usage is not None:
                record["usage"] = {
                    "prompt_tokens": getattr(usage, "prompt_tokens", None),
                    "completion_tokens": getattr(usage, "completion_tokens", None),
                    "total_tokens": getattr(usage, "total_tokens", None),
                }
                record["model"] = getattr(result, "model", "")
            self.calls.append(record)

    def close(self) -> None:
        close = getattr(self._inner, "close", None)
        if callable(close):
            close()


def load_scenario(path: Path = DEFAULT_SCENARIO) -> dict[str, Any]:
    """Load and sanity-check the synthetic incident scenario."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if data.get("synthetic") is not True:
        raise HarnessBlocked("scenario must be explicitly marked synthetic")
    incident = data.get("incident") or {}
    request = data.get("request") or {}
    if not incident.get("title"):
        raise HarnessBlocked("scenario incident title is missing")
    if not request.get("question"):
        raise HarnessBlocked("scenario investigation question is missing")
    request_model = InvestigationRequest.model_validate(request)
    if request_model.http_status != 503:
        raise HarnessBlocked("scenario must reproduce HTTP 503")
    return {"incident": incident, "request": request_model}


def validate_provider_environment() -> LLMConfig:
    """Return validated provider configuration without making a call."""
    try:
        config = LLMConfig.from_env()
    except ValueError as exc:
        raise HarnessBlocked(f"invalid provider configuration: {exc}") from exc
    if not config.api_key:
        raise HarnessBlocked(f"{config.api_key_hint} is required for the live run")
    if not config.model:
        raise HarnessBlocked("OPSPILOT_LLM_MODEL is required for the live run")
    return config


def _build_database(root: Path) -> Path:
    app_db = root / "phase5a_app.sqlite"
    ApplicationDatabase(app_db).initialize()
    run_migration(app_db)
    provision_tenant(app_db, SYNTHETIC_TENANT_ID, status="active")
    return app_db


def _build_retrieval(
    *,
    app_db: Path,
    chroma_dir: Path,
    knowledge_base: Path,
    tenant: TenantContext,
    registry: TenantRegistry,
    settings: TenantRetrievalSettingsService,
) -> dict[str, Any]:
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
    model = load_embedding_model(
        device="cpu",
        local_files_only=True,
        model_id=MODEL_ID,
        revision=MODEL_REVISION,
    )
    store = ChromaVectorStore(
        persist_directory=chroma_dir,
        collection_name=COLLECTION_NAME,
        expected_dimension=EXPECTED_DIMENSION,
    )
    indexed = index_knowledge_base(
        directory=knowledge_base,
        tenant_id=tenant.tenant_id,
        store=store,
        model=model,
        local_files_only=True,
    )
    # Test-only seam: a temporary, tenant-owned synthetic corpus. The production
    # gate is not modified and every tenant ownership check still runs.
    gate = synthetic_corpus_gate()
    semantic = SemanticSearchEngine(
        store,
        model=model,
        expected_dimension=EXPECTED_DIMENSION,
        local_files_only=True,
        isolation_gate=gate,
        tenant_registry=registry,
        settings_service=settings,
    )
    bm25 = BM25SearchEngine(
        store=store,
        isolation_gate=gate,
        tenant_registry=registry,
        settings_service=settings,
    )
    bm25_size = bm25.build_index(tenant=tenant)
    hybrid = HybridSearchEngine(
        semantic_engine=semantic,
        bm25_engine=bm25,
        isolation_gate=gate,
        tenant_registry=registry,
        settings_service=settings,
    )
    return {
        "model": model,
        "store": store,
        "indexed": indexed,
        "bm25": bm25,
        "bm25_size": bm25_size,
        "hybrid": hybrid,
    }


def _state_for(
    orchestration: InvestigationOrchestrationService,
    tenant: TenantContext,
    thread_id: str,
) -> dict[str, Any]:
    graph = orchestration.graph_manager.get_graph(tenant)
    snapshot = graph.get_state({"configurable": {"thread_id": thread_id}})
    return dict(getattr(snapshot, "values", None) or {})


def _assert(condition: bool, message: str) -> None:
    if not condition:
        raise HarnessAssertionError(message)


def run_live_verification(
    *,
    scenario_path: Path = DEFAULT_SCENARIO,
    knowledge_base: Path = DEFAULT_KNOWLEDGE_BASE,
    workspace: Path | None = None,
    keep: bool = False,
    approve: str = "approved",
) -> dict[str, Any]:
    """Run the complete live investigation and return measured results."""
    scenario = load_scenario(scenario_path)
    provider_config = validate_provider_environment()

    root = (
        Path(workspace)
        if workspace is not None
        else Path(tempfile.mkdtemp(prefix="opspilot-phase5a-"))
    )
    root.mkdir(parents=True, exist_ok=True)
    summary: dict[str, Any] = {"workspace": str(root), "provider": provider_config.provider}
    runtime: dict[str, Any] | None = None
    provider: CountingProvider | None = None
    orchestration: InvestigationOrchestrationService | None = None
    try:
        app_db = _build_database(root)
        tenant = TenantContext(
            tenant_id=SYNTHETIC_TENANT_ID,
            actor_subject=SYNTHETIC_OPERATOR,
        )
        registry = TenantRegistry(db_path=app_db)
        settings = TenantRetrievalSettingsService(db_path=app_db)
        settings.update_settings(tenant, True, SYNTHETIC_OPERATOR, registry=registry)

        runtime = _build_retrieval(
            app_db=app_db,
            chroma_dir=root / "chroma",
            knowledge_base=knowledge_base,
            tenant=tenant,
            registry=registry,
            settings=settings,
        )
        indexed = runtime["indexed"]
        _assert(indexed.documents >= 1, "synthetic knowledge base indexed no documents")
        _assert(indexed.token_chunks > 0, "synthetic knowledge base produced no chunks")
        _assert(runtime["bm25_size"] > 0, "tenant BM25 index is empty")
        summary["indexed"] = {
            "documents": indexed.documents,
            "parent_chunks": getattr(indexed, "parent_chunks", None),
            "token_chunks": indexed.token_chunks,
            "collection_count": getattr(indexed, "collection_count", None),
            "bm25_size": runtime["bm25_size"],
        }

        provider = CountingProvider(create_llm_provider(provider_config))
        incident_service = IncidentService(db_path=str(app_db))
        orchestration = InvestigationOrchestrationService(
            incident_service=incident_service,
            checkpoint_db_path=str(root / "checkpoints.sqlite"),
            in_memory=True,
            llm_provider=provider,
            retrieval_engine=runtime["hybrid"],
            rag_service=RAGService(runtime["hybrid"], provider),
        )

        incident_data = scenario["incident"]
        incident = incident_service.create_incident(
            title=incident_data["title"],
            description=incident_data.get("description"),
            severity=incident_data.get("severity", "high"),
            priority=incident_data.get("priority", "high"),
            environment=incident_data.get("environment"),
            service_name=incident_data.get("service_name"),
            tenant=tenant,
        )

        started = orchestration.start_investigation(
            incident.id,
            InvestigationStartRequest(**scenario["request"].model_dump(exclude_none=True)),
            principal=Principal(SYNTHETIC_OPERATOR),
            tenant=tenant,
        )
        summary["start"] = {
            "workflow_status": started.workflow_status,
            "approval_status": started.approval_status,
            "report_valid": started.report_valid,
            "report_status": started.report_status,
        }
        _assert(
            started.workflow_status == "awaiting_approval",
            "graph did not pause for human review",
        )
        _assert(
            started.approval_status == "pending",
            "pending approval was not created",
        )
        _assert(
            started.report_valid is True,
            f"report was not valid: {started.report_status}",
        )

        investigation = incident_service.get_investigation(started.investigation_id, tenant=tenant)
        thread_id = investigation.thread_id
        _assert(bool(thread_id), "investigation thread id was not persisted")

        state = _state_for(orchestration, tenant, thread_id)
        _assert(
            bool(state.get("planner_used")),
            "the LLM planner fell back; live inference was not used",
        )
        _assert(
            state.get("planner_status") == "used",
            f"planner status was {state.get('planner_status')!r}",
        )
        selected_tools = list(state.get("selected_tools") or [])
        _assert(bool(selected_tools), "the planner selected no diagnostic tools")

        diagnostics = state.get("diagnostic_results") or {}
        _assert(bool(diagnostics), "no diagnostic tool produced a result")

        results = list(state.get("retrieval_results") or [])
        _assert(len(results) > 0, "tenant-scoped retrieval returned no evidence")
        _assert(
            state.get("evidence_status") == "sufficient",
            "retrieval evidence was insufficient",
        )
        tenant_ids = {
            (item.get("metadata") or {}).get("tenant_id") for item in results
        }
        _assert(
            tenant_ids == {tenant.tenant_id},
            "retrieval returned evidence outside the tenant",
        )

        report_wrapper = state.get("investigation_report") or {}
        report = report_wrapper.get("report") or {}
        _assert(
            report_wrapper.get("generation_status") == "success",
            "RAG report generation did not succeed",
        )
        _assert(
            report_wrapper.get("citation_valid") is True,
            "citation validation failed",
        )
        _assert(bool(report.get("summary")), "generated report has no summary")

        pending = orchestration.get_approval_for_investigation(
            started.investigation_id, tenant=tenant
        )
        _assert(
            pending is not None and pending.status == "pending",
            "pending approval is not persisted",
        )

        before_types = [
            event.event_type
            for event in incident_service.list_incident_events(incident.id, tenant=tenant)
        ]
        _assert(
            "investigation_completed" not in before_types,
            "investigation completed before approval",
        )

        decided = orchestration.approve_investigation(
            started.investigation_id,
            approve,
            reason="Synthetic Phase 5A review of the generated evidence.",
            principal=Principal(SYNTHETIC_OPERATOR),
            tenant=tenant,
        )
        summary["resume"] = {
            "workflow_status": decided.workflow_status,
            "approval_status": decided.approval_status,
            "report_valid": decided.report_valid,
            "report_status": decided.report_status,
        }

        final_state = _state_for(orchestration, tenant, thread_id)
        final_investigation = incident_service.get_investigation(
            started.investigation_id, tenant=tenant
        )
        final_incident = incident_service.get_incident(incident.id, tenant=tenant)
        approvals = incident_service.list_approvals(
            investigation_id=started.investigation_id, tenant=tenant
        )
        evidence = incident_service.list_evidence(started.investigation_id, tenant=tenant)
        knowledge_sources = [
            item.source for item in evidence if item.evidence_type == "knowledge_base"
        ]
        _assert(
            len(knowledge_sources) == len(set(knowledge_sources)),
            "evidence was duplicated on resume",
        )

        # Business rule: approval must never auto-resolve the incident.
        _assert(final_incident.status != "resolved", "approval auto-resolved the incident")
        _assert(
            getattr(final_incident, "resolved_at", None) is None,
            "incident has a resolution timestamp",
        )
        _assert(
            final_incident.status == "investigating",
            f"incident status changed to {final_incident.status!r}",
        )

        if approve == "approved":
            _assert(
                decided.workflow_status == "completed",
                "approved investigation did not complete",
            )
            _assert(
                final_state.get("execution_status") == "completed",
                "graph did not reach completed",
            )
            _assert(
                final_investigation.status == "completed",
                "investigation was not persisted as completed",
            )
        else:
            # Rejection is a *finished* workflow in the existing lifecycle: the
            # investigation is finalised, but the graph records ``rejected``
            # rather than ``completed``.
            _assert(
                decided.approval_status == "rejected",
                "rejection decision was not recorded",
            )
            _assert(
                decided.workflow_status in {"completed", "failed"},
                f"unexpected rejection workflow status {decided.workflow_status!r}",
            )
            _assert(
                final_state.get("execution_status") == "rejected",
                "graph did not record rejection",
            )
            _assert(
                final_investigation.status == "completed",
                "rejected investigation was not finalised",
            )

        _assert(final_investigation.report is not None, "report was not persisted")
        _assert(
            final_investigation.report.get("citation_valid") is True,
            "persisted report failed citations",
        )
        _assert(len(approvals) == 1, "approval decision was not stored exactly once")
        _assert(approvals[0].status == approve, "stored approval decision does not match")

        summary.update(
            {
                "incident_id": incident.id,
                "investigation_id": started.investigation_id,
                "thread_id": thread_id,
                "planner": {
                    "used": state.get("planner_used"),
                    "status": state.get("planner_status"),
                    "selected_tools": selected_tools,
                },
                "diagnostics": sorted(diagnostics),
                "retrieval": {
                    "count": len(results),
                    "chunk_ids": [item.get("chunk_id") for item in results],
                    "doc_ids": [item.get("doc_id") for item in results],
                },
                "report": {
                    "generation_status": report_wrapper.get("generation_status"),
                    "citation_valid": report_wrapper.get("citation_valid"),
                    "provider": report_wrapper.get("provider"),
                    "model": report_wrapper.get("model"),
                    "summary": report.get("summary"),
                    "hypotheses": len(report.get("root_cause_hypotheses") or []),
                    "actions": len(report.get("recommended_actions") or []),
                },
                "final": {
                    "investigation_status": final_investigation.status,
                    "workflow_status": decided.workflow_status,
                    "incident_status": final_incident.status,
                    "resolved_at": getattr(final_incident, "resolved_at", None),
                    "approvals": len(approvals),
                    "evidence_items": len(evidence),
                    "knowledge_sources": len(set(knowledge_sources)),
                },
                "provider_calls": list(provider.calls),
                "provider_call_count": len(provider.calls),
            }
        )
        return summary
    finally:
        if orchestration is not None:
            try:
                orchestration.close()
            except Exception:
                pass
        if provider is not None:
            try:
                provider.close()
            except Exception:
                pass
        if runtime is not None:
            try:
                runtime["store"].close()
            except Exception:
                pass
        if not keep:
            shutil.rmtree(root, ignore_errors=True)


def run_check(
    *,
    scenario_path: Path = DEFAULT_SCENARIO,
    knowledge_base: Path = DEFAULT_KNOWLEDGE_BASE,
) -> dict[str, Any]:
    """Offline validation of fixtures and provider configuration (no API call)."""
    scenario = load_scenario(scenario_path)
    config = validate_provider_environment()
    if not Path(knowledge_base).is_dir():
        raise HarnessBlocked(f"knowledge base directory is missing: {knowledge_base}")
    documents = sorted(Path(knowledge_base).glob("*.md"))
    if not documents:
        raise HarnessBlocked("knowledge base contains no Markdown documents")
    return {
        "ok": True,
        "provider": config.provider,
        "model": config.model,
        "timeout": config.timeout,
        "max_output_tokens": config.max_output_tokens,
        "incident_title": scenario["incident"]["title"],
        "knowledge_base_documents": len(documents),
        "knowledge_base_files": [path.name for path in documents],
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", type=Path, default=DEFAULT_SCENARIO)
    parser.add_argument("--knowledge-base", type=Path, default=DEFAULT_KNOWLEDGE_BASE)
    parser.add_argument(
        "--workspace",
        type=Path,
        default=None,
        help="Keep artifacts under this directory",
    )
    parser.add_argument("--keep", action="store_true", help="Keep the temporary workspace")
    parser.add_argument("--decision", choices=("approved", "rejected"), default="approved")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Validate fixtures and configuration without making a provider call",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.check:
            result = run_check(
                scenario_path=args.scenario,
                knowledge_base=args.knowledge_base,
            )
        else:
            print(
                "WARNING: this command makes real external LLM calls and consumes "
                "free-tier provider quota. Synthetic data only.",
                file=sys.stderr,
            )
            result = run_live_verification(
                scenario_path=args.scenario,
                knowledge_base=args.knowledge_base,
                workspace=args.workspace,
                keep=args.keep,
                approve=args.decision,
            )
    except HarnessBlocked as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        return 2
    except HarnessAssertionError as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
