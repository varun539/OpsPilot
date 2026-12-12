"use client";

import {
  CheckCircle2,
  CircleDashed,
  Clock3,
  Database,
  Wrench,
  XCircle,
} from "lucide-react";

import { ApprovalStatusBadge } from "@/components/ui/badge";
import { Card, CardBody, CardHeader } from "@/components/ui/card";
import { EmptyState } from "@/components/ui/feedback";
import type {
  Approval,
  Evidence,
  Investigation,
  InvestigationExecutionEvent,
} from "@/lib/api/types";
import { formatDateTime, titleCase } from "@/lib/format";

const STAGE_LABELS: Record<string, string> = {
  received: "Investigation received",
  validation: "Request validation",
  classification: "Incident classification",
  retrieval: "Knowledge retrieval",
  planning: "AI investigation planning",
  diagnostics: "Diagnostic tool execution",
  correlation: "Evidence correlation",
  report_generation: "RAG report generation",
  report_validation: "Report and citation validation",
  human_review: "Human review",
  approval: "Approval",
  resume: "Workflow resumption",
  completion: "Workflow completion",
};

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

function asArray(value: unknown): unknown[] {
  return Array.isArray(value) ? value : [];
}

function text(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? value : null;
}

function number(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function formatDuration(value: unknown): string {
  const ms = number(value);
  if (ms === null) return "Not measured";
  if (ms < 1000) return `${ms} ms`;
  return `${(ms / 1000).toFixed(2)} s`;
}

function statusTone(status: string): string {
  if (status === "completed") return "border-[#1c4633] bg-[#0e2419] text-[#bbf7d0]";
  if (status === "awaiting_approval") return "border-[#54411b] bg-[#251f10] text-[#fcd34d]";
  if (status === "resuming" || status === "running") {
    return "border-[#1e3a5f] bg-[#101f30] text-[#93c5fd]";
  }
  if (status === "skipped") return "border-border-strong bg-surface-raised text-muted";
  return "border-[#5f2229] bg-[#2a1114] text-[#fca5a5]";
}

function StatusIcon({ status }: { status: string }) {
  if (status === "completed") return <CheckCircle2 className="h-3.5 w-3.5" aria-hidden="true" />;
  if (status === "awaiting_approval" || status === "resuming" || status === "running") {
    return <Clock3 className="h-3.5 w-3.5" aria-hidden="true" />;
  }
  if (status === "skipped") return <CircleDashed className="h-3.5 w-3.5" aria-hidden="true" />;
  return <XCircle className="h-3.5 w-3.5" aria-hidden="true" />;
}

function StatusBadge({ status }: { status: string }) {
  return (
    <span
      className={`inline-flex items-center gap-1 rounded border px-1.5 py-0.5 text-[10px] font-medium uppercase tracking-wide ${statusTone(status)}`}
    >
      <StatusIcon status={status} />
      {titleCase(status)}
    </span>
  );
}

function Field({ label, value }: { label: string; value: React.ReactNode }) {
  return (
    <div>
      <p className="text-[10px] uppercase tracking-wide text-muted">{label}</p>
      <p className="mt-1 text-xs text-foreground">{value || <span className="text-muted">Unavailable</span>}</p>
    </div>
  );
}

function usageFields(metadata: Record<string, unknown>) {
  const usage = asRecord(metadata.usage);
  return {
    prompt: number(usage.prompt_tokens),
    completion: number(usage.completion_tokens),
    total: number(usage.total_tokens),
  };
}

export function ExecutionTimeline({
  investigation,
  events,
  evidence,
  approval,
}: {
  investigation: Investigation;
  events: InvestigationExecutionEvent[];
  evidence: Evidence[];
  approval: Approval | null;
}) {
  const reportEnvelope = asRecord(investigation.report);
  const report = asRecord(reportEnvelope.report);
  const citationValid =
    typeof report.citation_valid === "boolean"
      ? report.citation_valid
      : typeof reportEnvelope.citation_valid === "boolean"
        ? reportEnvelope.citation_valid
        : null;
  const generationStatus =
    text(report.generation_status) ?? text(reportEnvelope.generation_status);
  const reportSummary =
    text(report.summary) ?? text(reportEnvelope.summary) ?? text(investigation.summary);
  const validationErrors = asArray(
    report.validation_errors ?? reportEnvelope.validation_errors,
  );
  const planningEvent = events.find((event) => event.event_type === "investigation_planned");
  const retrievalEvent = events.find((event) => event.event_type === "knowledge_retrieved");
  const reportEvent = events.find((event) => event.event_type === "report_generated");
  const validationEvent = events.find((event) => event.event_type === "report_validated");
  const completionEvent = events.find((event) => event.event_type === "workflow_finished");
  const decisionEvent = events.find((event) => event.event_type === "approval_decision");
  const planning = asRecord(planningEvent?.metadata);
  const retrieval = asRecord(retrievalEvent?.metadata);
  const reportMeta = asRecord(reportEvent?.metadata);
  const diagnostics = events.filter((event) => event.event_type === "diagnostic_tool");
  const retrievalDocuments = asArray(retrieval.documents).map(asRecord);
  const plannerUsage = usageFields(planning);
  const reportUsage = usageFields(reportMeta);
  const meteredCalls = [plannerUsage, reportUsage].filter(
    (usage) => usage.prompt !== null || usage.completion !== null || usage.total !== null,
  );
  const totalTokens = meteredCalls.reduce((sum, usage) => sum + (usage.total ?? 0), 0);
  const promptTokens = meteredCalls.reduce((sum, usage) => sum + (usage.prompt ?? 0), 0);
  const completionTokens = meteredCalls.reduce((sum, usage) => sum + (usage.completion ?? 0), 0);
  const provider = text(planning.provider) ?? text(reportMeta.provider);
  const model = text(planning.model) ?? text(reportMeta.model);
  const supportingEvidence = asArray(
    report.supporting_evidence ?? reportEnvelope.supporting_evidence,
  );
  const sourceReferences = asArray(
    reportEnvelope.source_references ?? report.source_references,
  ).map(asRecord);
  const workflowStatus = investigation.workflow_status ?? investigation.status;
  const active = ["created", "running", "awaiting_approval", "resuming"].includes(workflowStatus);

  if (events.length === 0) {
    return (
      <Card>
        <CardHeader
          title="Execution timeline"
          description="Persisted events are written by the backend orchestration and graph."
        />
        <EmptyState
          icon={<Clock3 className="h-5 w-5" aria-hidden="true" />}
          title="No execution events recorded"
          description="This investigation predates execution instrumentation, did not reach a persisted stage, or has missing history. Timeline persistence is best-effort. No synthetic stages are shown."
        />
      </Card>
    );
  }

  return (
    <div className="space-y-4" data-testid="execution-timeline">
      <Card>
        <CardHeader
          title="Execution timeline"
          description="Every event below comes from persisted backend data. Timestamps are recorded by the backend; durations are shown only when measured."
          action={active ? <StatusBadge status={workflowStatus} /> : null}
        />
        <CardBody>
          <p
            role="note"
            className="mb-4 rounded border border-border bg-background px-3 py-2 text-[11px] text-muted"
          >
            Timeline history is best-effort. An event persistence failure may leave a gap, and
            timeline storage is not transactionally atomic with checkpoint storage.
          </p>
          <ol className="relative space-y-4 border-l border-border pl-5">
            {events.map((event) => {
              const metadata = asRecord(event.metadata);
              const errorCode = text(metadata.error_code);
              return (
                <li key={event.id} className="relative" data-testid={`timeline-event-${event.event_type}`}>
                  <span className="absolute -left-[27px] top-0.5 flex h-3.5 w-3.5 items-center justify-center rounded-full border border-border bg-background">
                    <span
                      className={`h-1.5 w-1.5 rounded-full ${
                        event.status === "failed"
                          ? "bg-[#fca5a5]"
                          : event.status === "completed"
                            ? "bg-[#86efac]"
                            : "bg-[#fcd34d]"
                      }`}
                    />
                  </span>
                  <div className="flex flex-wrap items-center gap-2">
                    <p className="text-xs font-medium text-foreground">
                      {STAGE_LABELS[event.stage] ?? titleCase(event.stage)}
                    </p>
                    <StatusBadge status={event.status} />
                    <span className="text-[10px] text-muted">{formatDateTime(event.occurred_at)}</span>
                    <span className="text-[10px] text-muted">· {formatDuration(event.duration_ms)}</span>
                  </div>
                  <p className="mt-1 text-xs text-muted">{event.summary ?? "No summary recorded."}</p>
                  {errorCode ? (
                    <p className="mt-1 font-mono text-[10px] text-[#fca5a5]">Error code: {errorCode}</p>
                  ) : null}
                </li>
              );
            })}
          </ol>
        </CardBody>
      </Card>

      <div className="grid gap-4 lg:grid-cols-2">
        <Card>
          <CardHeader
            title="Performance and provider metrics"
            description="Only values returned by the configured provider or measured by the backend are shown."
          />
          <CardBody className="grid grid-cols-2 gap-4">
            <Field label="Provider" value={provider ?? "Not returned"} />
            <Field label="Model" value={model ?? "Not returned"} />
            <Field label="Metered calls" value={String(meteredCalls.length)} />
            <Field label="Execution time" value={formatDuration(completionEvent?.duration_ms)} />
            <Field label="Retrieval time" value={formatDuration(retrievalEvent?.duration_ms)} />
            <Field label="Report generation time" value={formatDuration(reportEvent?.duration_ms)} />
            <Field label="Prompt tokens" value={promptTokens ? String(promptTokens) : "Not returned"} />
            <Field
              label="Completion tokens"
              value={completionTokens ? String(completionTokens) : "Not returned"}
            />
            <Field label="Total tokens" value={totalTokens ? String(totalTokens) : "Not returned"} />
            <Field
              label="Call usage"
              value={
                meteredCalls.length > 0
                  ? `${plannerUsage.total ?? "—"} planner / ${reportUsage.total ?? "—"} report`
                  : "Not returned"
              }
            />
          </CardBody>
        </Card>

        <Card>
          <CardHeader
            title="AI investigation plan"
            description="Structured output returned by the configured planner. This is not hidden chain-of-thought."
          />
          <CardBody className="space-y-3">
            {planningEvent ? (
              <>
                <div className="flex flex-wrap items-center gap-2">
                  <StatusBadge status={planningEvent.status} />
                  <span className="text-[11px] text-muted">
                    {planning.planner_used === true
                      ? "Model-generated plan"
                      : planning.planner_used === false
                        ? "Deterministic fallback"
                        : "Planner use not recorded"}
                  </span>
                </div>
                <div className="flex flex-wrap gap-1.5">
                  {asArray(planning.selected_tools).map((tool) => (
                    <span
                      key={String(tool)}
                      className="rounded border border-border bg-background px-2 py-1 font-mono text-[11px] text-foreground"
                    >
                      {String(tool)}
                    </span>
                  ))}
                  {asArray(planning.selected_tools).length === 0 ? (
                    <span className="text-xs text-muted">No tools were selected.</span>
                  ) : null}
                </div>
                {text(planning.rationale) ? (
                  <p className="text-xs text-muted">{text(planning.rationale)}</p>
                ) : null}
                {asArray(planning.missing_information).length > 0 ? (
                  <div>
                    <p className="text-[10px] uppercase tracking-wide text-muted">Missing information</p>
                    <ul className="mt-1 list-disc space-y-0.5 pl-4 text-xs text-muted">
                      {asArray(planning.missing_information).map((item) => (
                        <li key={String(item)}>{String(item)}</li>
                      ))}
                    </ul>
                  </div>
                ) : null}
              </>
            ) : (
              <p className="text-xs text-muted">No planner execution event was recorded.</p>
            )}
          </CardBody>
        </Card>
      </div>

      <div className="grid gap-4 lg:grid-cols-2">
        <Card>
          <CardHeader
            title="Retrieved evidence"
            description="Tenant-scoped chunks returned by the configured retrieval stack."
          />
          {retrievalEvent ? (
            <CardBody className="space-y-2">
              <div className="flex flex-wrap items-center gap-2 text-[11px] text-muted">
                <Database className="h-3.5 w-3.5" aria-hidden="true" />
                <StatusBadge status={retrievalEvent.status} />
                <span>{String(retrieval.retrieved_count ?? retrievalDocuments.length)} chunk(s)</span>
                <span>· {formatDuration(retrievalEvent.duration_ms)}</span>
              </div>
              {retrievalDocuments.length === 0 ? (
                <p className="text-xs text-muted">No chunks were returned for this investigation.</p>
              ) : (
                <div className="space-y-2">
                  {retrievalDocuments.map((document, index) => (
                    <div
                      key={`${String(document.chunk_id ?? index)}-${index}`}
                      className="rounded border border-border bg-background px-3 py-2 text-xs"
                    >
                      <p className="font-medium text-foreground">
                        {String(document.position ?? index + 1)}.{" "}
                        {text(document.title) ?? text(document.doc_id) ?? "Untitled chunk"}
                      </p>
                      <p className="mt-1 font-mono text-[10px] text-muted">
                        {text(document.chunk_id) ?? "chunk id unavailable"}
                      </p>
                      <p className="mt-1 text-[10px] text-muted">
                        RRF {document.rrf_score === null || document.rrf_score === undefined ? "—" : String(document.rrf_score)}
                        {" · "}semantic rank {document.semantic_rank === null || document.semantic_rank === undefined ? "—" : String(document.semantic_rank)}
                        {" · "}BM25 rank {document.bm25_rank === null || document.bm25_rank === undefined ? "—" : String(document.bm25_rank)}
                      </p>
                    </div>
                  ))}
                </div>
              )}
            </CardBody>
          ) : (
            <CardBody>
              <p className="text-xs text-muted">No retrieval event was recorded.</p>
            </CardBody>
          )}
        </Card>

        <Card>
          <CardHeader
            title="Diagnostic tools"
            description="Actual tool executions. Full structured output is stored in the Evidence tab."
          />
          <CardBody className="space-y-2">
            {diagnostics.length === 0 ? (
              <p className="text-xs text-muted">No diagnostic tool events were recorded.</p>
            ) : (
              diagnostics.map((event) => {
                const metadata = asRecord(event.metadata);
                const tool = text(metadata.tool) ?? event.event_type;
                const matchingEvidence = evidence.filter((item) => item.source === tool);
                return (
                  <div
                    key={event.id}
                    className="flex flex-wrap items-center justify-between gap-2 rounded border border-border bg-background px-3 py-2"
                  >
                    <span className="inline-flex items-center gap-1.5 text-xs text-foreground">
                      <Wrench className="h-3.5 w-3.5 text-muted" aria-hidden="true" />
                      {tool}
                    </span>
                    <span className="flex flex-wrap items-center gap-2 text-[10px] text-muted">
                      <StatusBadge status={event.status} />
                      <span>{formatDuration(event.duration_ms)}</span>
                      <span>
                        {metadata.finding_count === null || metadata.finding_count === undefined
                          ? "Findings unavailable"
                          : `${String(metadata.finding_count)} finding(s)`}
                      </span>
                      <span>
                        Result: {text(metadata.result_status) ?? "not recorded"}
                      </span>
                      <span>{matchingEvidence.length} evidence record(s)</span>
                    </span>
                  </div>
                );
              })
            )}
          </CardBody>
        </Card>
      </div>

      <Card>
        <CardHeader
          title="RAG report and citation validation"
          description="The persisted investigation report and its validation result."
        />
        <CardBody className="grid gap-4 lg:grid-cols-2">
          <div className="space-y-2">
            <div className="flex flex-wrap items-center gap-2">
              {validationEvent ? <StatusBadge status={validationEvent.status} /> : null}
              <span className="text-[11px] text-muted">
                {generationStatus ?? "generation status unavailable"}
              </span>
              <span className="text-[11px] text-muted">
                {citationValid === true
                  ? "Citations validated"
                  : citationValid === false
                    ? "Citation validation failed"
                    : "Citation validity unavailable"}
              </span>
            </div>
            <p className="text-xs text-foreground">
              {reportSummary ?? "No report summary was persisted."}
            </p>
            {validationErrors.length > 0 ? (
              <p className="font-mono text-[10px] text-[#fca5a5]">
                {validationErrors.map(String).join("; ")}
              </p>
            ) : null}
          </div>
          <div className="space-y-3">
            <div>
              <p className="text-[10px] uppercase tracking-wide text-muted">
                Supporting citations ({supportingEvidence.length})
              </p>
              {supportingEvidence.length === 0 ? (
                <p className="mt-1 text-xs text-muted">No validated supporting citations were persisted.</p>
              ) : (
                <ul className="mt-1 space-y-1.5">
                  {supportingEvidence.map((citation, index) => {
                    const item = typeof citation === "string" ? null : asRecord(citation);
                    const chunkId =
                      typeof citation === "string" ? citation : text(item?.chunk_id);
                    return (
                      <li key={`${chunkId ?? "citation"}-${index}`} className="text-xs">
                        <span className="text-foreground">
                          {text(item?.title) ?? text(item?.doc_id) ?? "Supporting citation"}
                        </span>
                        <span className="ml-2 font-mono text-[10px] text-muted">
                          {chunkId ?? "chunk id unavailable"}
                        </span>
                      </li>
                    );
                  })}
                </ul>
              )}
            </div>
            <div>
              <p className="text-[10px] uppercase tracking-wide text-muted">
                Sources and provenance ({sourceReferences.length})
              </p>
              {sourceReferences.length === 0 ? (
                <p className="mt-1 text-xs text-muted">No persisted source references.</p>
              ) : (
                <ul className="mt-1 space-y-1.5">
                  {sourceReferences.map((reference, index) => (
                    <li key={`${String(reference.chunk_id ?? index)}-${index}`} className="text-xs">
                      <span className="text-foreground">
                        {text(reference.title) ?? text(reference.doc_id) ?? "Source"}
                      </span>
                      <span className="ml-2 font-mono text-[10px] text-muted">
                        {text(reference.chunk_id) ?? "chunk id unavailable"}
                      </span>
                    </li>
                  ))}
                </ul>
              )}
            </div>
          </div>
        </CardBody>
      </Card>

      <Card>
        <CardHeader
          title="Human approval and resumption"
          description="The authorized decision, its persisted record, and the checkpoint resume result."
        />
        <CardBody className="grid gap-4 text-xs sm:grid-cols-2 lg:grid-cols-4">
          <Field
            label="Approval status"
            value={approval ? <ApprovalStatusBadge status={approval.status} /> : "Not requested"}
          />
          <Field label="Decided by" value={approval?.decided_by ?? "Not decided"} />
          <Field label="Decided at" value={formatDateTime(approval?.decided_at)} />
          <Field
            label="Decision recorded"
            value={text(asRecord(decisionEvent?.metadata).decision) ?? "Not recorded"}
          />
          <div className="sm:col-span-2 lg:col-span-4">
            <p className="text-[10px] uppercase tracking-wide text-muted">Resume result</p>
            <p className="mt-1 text-xs text-foreground">
              {completionEvent
                ? `${completionEvent.summary ?? "Workflow finished."} (${formatDuration(completionEvent.duration_ms)})`
                : active
                  ? "Workflow is still active or awaiting an authorized decision."
                  : "No workflow completion event was recorded."}
            </p>
            <p className="mt-1 text-[10px] text-muted">
              Approval does not resolve the incident. Incident status is tracked separately.
            </p>
          </div>
        </CardBody>
      </Card>
    </div>
  );
}
