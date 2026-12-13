import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { ExecutionTimeline } from "@/components/investigations/execution-timeline";
import type {
  Approval,
  Investigation,
  InvestigationExecutionEvent,
} from "@/lib/api/types";

const investigation: Investigation = {
  id: "inv-1",
  incident_id: "inc-1",
  investigation_number: "INV-1",
  status: "completed",
  summary: "Pool exhaustion is the leading hypothesis.",
  suspected_root_cause: null,
  report: {
    report: {
      summary: "Pool exhaustion is the leading hypothesis.",
      citation_valid: true,
      supporting_evidence: [
        {
          chunk_id: "chunk-1",
          title: "Connection pool guide",
          reason: "Pool size guidance",
        },
      ],
    },
    generation_status: "success",
    provider: "gemini",
    model: "gemini-test",
    citation_valid: true,
    source_references: [
      { chunk_id: "chunk-1", title: "Connection pool guide" },
      { chunk_id: "chunk-2", title: "Database timeout runbook" },
    ],
  },
  thread_id: "thread-1",
  workflow_status: "completed",
  last_error: null,
  planner_used: true,
  planner_status: "used",
  planner_error: null,
  started_at: "2026-12-12T10:00:00+00:00",
  completed_at: "2026-12-12T10:01:00+00:00",
  created_at: "2026-12-12T10:00:00+00:00",
  updated_at: "2026-12-12T10:01:00+00:00",
};

function event(
  overrides: Partial<InvestigationExecutionEvent> &
    Pick<InvestigationExecutionEvent, "event_type" | "stage" | "status">,
): InvestigationExecutionEvent {
  return {
    id: `${overrides.event_type}-${overrides.status}`,
    investigation_id: "inv-1",
    incident_id: "inc-1",
    sequence: 1,
    occurred_at: "2026-12-12T10:00:00+00:00",
    duration_ms: null,
    summary: null,
    metadata: {},
    evidence_ids: [],
    ...overrides,
  };
}

const approval: Approval = {
  id: "approval-1",
  incident_id: "inc-1",
  investigation_id: "inv-1",
  approval_type: "human_review",
  status: "approved",
  requested_at: "2026-12-12T10:00:30+00:00",
  decided_at: "2026-12-12T10:00:45+00:00",
  decided_by: "alice",
  decision_reason: "reviewed",
  created_at: "2026-12-12T10:00:30+00:00",
};

const events: InvestigationExecutionEvent[] = [
  event({ event_type: "investigation_received", stage: "received", status: "completed" }),
  event({
    event_type: "knowledge_retrieved",
    stage: "retrieval",
    status: "completed",
    duration_ms: 52,
    metadata: {
      retrieved_count: 1,
      documents: [
        {
          position: 1,
          chunk_id: "chunk-1",
          doc_id: "doc-1",
          title: "Connection pool guide",
          final_rank: 1,
          semantic_rank: 1,
          bm25_rank: 2,
          rrf_score: 0.031,
        },
      ],
    },
  }),
  event({
    event_type: "investigation_planned",
    stage: "planning",
    status: "completed",
    duration_ms: 1200,
    metadata: {
      planner_used: true,
      selected_tools: ["log_analyzer", "http_error_classifier"],
      rationale: "Logs and an HTTP status are available.",
      provider: "gemini",
      model: "gemini-test",
      usage: { prompt_tokens: 100, completion_tokens: 20, total_tokens: 120 },
    },
  }),
  event({
    event_type: "diagnostic_tool",
    stage: "diagnostics",
    status: "completed",
    duration_ms: 8,
    metadata: {
      tool: "log_analyzer",
      result_status: "classified",
      finding_count: 3,
    },
  }),
  event({
    event_type: "report_generated",
    stage: "report_generation",
    status: "completed",
    duration_ms: 2400,
    metadata: {
      generation_status: "success",
      provider: "gemini",
      model: "gemini-test",
      citation_valid: true,
      usage: { prompt_tokens: 200, completion_tokens: 50, total_tokens: 250 },
    },
  }),
  event({
    event_type: "report_validated",
    stage: "report_validation",
    status: "completed",
    metadata: { citation_valid: true, report_valid: true },
  }),
  event({
    event_type: "human_review_requested",
    stage: "human_review",
    status: "awaiting_approval",
  }),
  event({
    event_type: "approval_decision",
    stage: "approval",
    status: "completed",
    metadata: { decision: "approved", decided_by: "alice" },
  }),
  event({
    event_type: "workflow_finished",
    stage: "completion",
    status: "completed",
    duration_ms: 4200,
    summary: "Investigation workflow completed after human review.",
  }),
];

describe("ExecutionTimeline", () => {
  it("renders persisted stages, real planner output, retrieval, metrics, and citations", () => {
    render(
      <ExecutionTimeline
        investigation={investigation}
        events={events}
        evidence={[
          {
            id: "ev-1",
            investigation_id: "inv-1",
            evidence_type: "diagnostic",
            source: "log_analyzer",
            content: { status: "completed" },
            metadata: {},
            created_at: "2026-12-12T10:00:00+00:00",
          },
        ]}
        approval={approval}
      />,
    );

    expect(screen.getByTestId("execution-timeline")).toBeInTheDocument();
    expect(screen.getByText("Knowledge retrieval")).toBeInTheDocument();
    expect(screen.getAllByText("Connection pool guide").length).toBeGreaterThan(0);
    expect(screen.getAllByText("log_analyzer").length).toBeGreaterThan(0);
    expect(screen.getByText("http_error_classifier")).toBeInTheDocument();
    expect(screen.getByText("370")).toBeInTheDocument();
    expect(screen.getByText("4.20 s")).toBeInTheDocument();
    expect(screen.getByText(/Supporting citations \(1\)/)).toBeInTheDocument();
    expect(screen.getByText(/Sources and provenance \(2\)/)).toBeInTheDocument();
    expect(screen.getByText(/Result: classified/)).toBeInTheDocument();
    expect(screen.getByText(/Timeline history is best-effort/)).toBeInTheDocument();
    expect(screen.getByText("alice")).toBeInTheDocument();
    expect(screen.getByText(/Approval does not resolve the incident/)).toBeInTheDocument();
  });

  it("shows an honest empty state instead of fabricated events", () => {
    render(
      <ExecutionTimeline
        investigation={investigation}
        events={[]}
        evidence={[]}
        approval={null}
      />,
    );
    expect(screen.getByText("No execution events recorded")).toBeInTheDocument();
    expect(screen.getByText(/Timeline persistence is best-effort/)).toBeInTheDocument();
    expect(screen.queryByText("Knowledge retrieval")).not.toBeInTheDocument();
  });

  it("renders failed stages and missing measurements as unavailable", () => {
    render(
      <ExecutionTimeline
        investigation={{ ...investigation, workflow_status: "failed", status: "failed" }}
        events={[
          event({
            event_type: "knowledge_retrieved",
            stage: "retrieval",
            status: "failed",
            summary: "Tenant-scoped knowledge retrieval failed.",
            metadata: { error_code: "retrieval_failed" },
          }),
        ]}
        evidence={[]}
        approval={null}
      />,
    );
    expect(screen.getAllByText("Failed").length).toBeGreaterThan(0);
    expect(screen.getByText(/Error code: retrieval_failed/)).toBeInTheDocument();
    expect(screen.getAllByText("Not measured").length).toBeGreaterThan(0);
    expect(screen.getAllByText("Not returned").length).toBeGreaterThan(0);
  });

  it("shows the awaiting-approval state without claiming completion", () => {
    render(
      <ExecutionTimeline
        investigation={{ ...investigation, workflow_status: "awaiting_approval" }}
        events={[
          event({
            event_type: "human_review_requested",
            stage: "human_review",
            status: "awaiting_approval",
          }),
        ]}
        evidence={[]}
        approval={{ ...approval, status: "pending", decided_at: null, decided_by: null }}
      />,
    );
    expect(screen.getAllByText("Awaiting Approval").length).toBeGreaterThan(0);
    expect(screen.getByText(/still active or awaiting an authorized decision/)).toBeInTheDocument();
    expect(screen.queryByText(/workflow completed/i)).not.toBeInTheDocument();
  });
});
