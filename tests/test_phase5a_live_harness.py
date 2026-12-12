"""Offline tests for the Phase 5A live-verification harness.

None of these tests contacts a provider or loads the embedding model. They
validate the synthetic fixtures, the configuration guards, the isolation-gate
invariants and the metric wrapper. The live run itself is opt-in and lives in
``scripts/phase5a_live_verification.py``.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import phase5a_live_verification as harness  # noqa: E402

from backend.app.ingestion import ingest_knowledge_base  # noqa: E402
from backend.app.investigation_tools.config_validator import (  # noqa: E402
    validate_configuration,
)
from backend.app.retrieval_scope import (  # noqa: E402
    PRODUCTION_ISOLATION_GATE,
    synthetic_corpus_gate,
)


def test_scenario_is_synthetic_and_reproduces_503() -> None:
    scenario = harness.load_scenario()
    assert scenario["incident"]["title"].startswith("DataAgent-X")
    assert scenario["request"].http_status == 503
    assert "connection" in scenario["request"].database_error.lower()
    assert scenario["request"].logs
    assert scenario["request"].configuration


def test_synthetic_configuration_conflicts_with_rules() -> None:
    scenario = harness.load_scenario()
    result = validate_configuration(
        scenario["request"].configuration,
        rules=scenario["request"].configuration_rules,
    )
    patterns = set(result.detected_patterns)
    for finding in result.findings:
        patterns.update(finding.detected_patterns)
    assert "config_value_out_of_range" in patterns
    assert result.findings


def test_synthetic_knowledge_base_parses() -> None:
    documents = ingest_knowledge_base(harness.DEFAULT_KNOWLEDGE_BASE)
    assert len(documents) == 4
    assert {document.doc_id for document in documents} == {
        "KB-101",
        "KB-102",
        "KB-103",
        "KB-104",
    }
    assert all(document.content for document in documents)


def test_check_mode_validates_without_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPSPILOT_LLM_PROVIDER", "gemini")
    monkeypatch.setenv("OPSPILOT_LLM_MODEL", "gemini-test-model")
    monkeypatch.setenv("OPSPILOT_LLM_API_KEY", "synthetic-not-a-real-key")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    result = harness.run_check()
    assert result["ok"] is True
    assert result["model"] == "gemini-test-model"
    assert result["knowledge_base_documents"] == 4


def test_live_run_blocks_without_provider_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPSPILOT_LLM_PROVIDER", "gemini")
    monkeypatch.setenv("OPSPILOT_LLM_MODEL", "gemini-test-model")
    for name in (
        "OPSPILOT_LLM_API_KEY",
        "GEMINI_API_KEY",
        "GROQ_API_KEY",
        "OPENROUTER_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(harness.HarnessBlocked):
        harness.run_live_verification()


def test_production_gate_remains_closed() -> None:
    # The harness must never widen the production boundary.
    assert PRODUCTION_ISOLATION_GATE.enabled is False
    assert synthetic_corpus_gate().enabled is True


def test_counting_provider_records_metrics_without_network() -> None:
    class Inner:
        provider_name = "fake"
        model = "fake-model"
        config = SimpleNamespace(timeout=1.0)

        def generate_structured(self, **kwargs: object) -> object:
            return SimpleNamespace(
                output=object(),
                usage=SimpleNamespace(
                    prompt_tokens=3,
                    completion_tokens=2,
                    total_tokens=5,
                ),
                model="fake-model",
            )

    wrapper = harness.CountingProvider(Inner())
    wrapper.generate_structured(
        system_instructions="s",
        user_input="u",
        output_schema=type("Schema", (), {}),
    )
    assert wrapper.provider_name == "fake"
    assert len(wrapper.calls) == 1
    assert wrapper.calls[0]["ok"] is True
    assert wrapper.calls[0]["usage"]["total_tokens"] == 5
    assert "latency_ms" in wrapper.calls[0]


def test_system_prompt_states_the_citation_contract() -> None:
    from backend.app.rag.prompts import SYSTEM_PROMPT

    assert "exact chunk ID" in SYSTEM_PROMPT
    assert "supporting_evidence" in SYSTEM_PROMPT
    assert "supporting_chunk_ids" in SYSTEM_PROMPT
