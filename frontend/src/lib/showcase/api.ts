/**
 * Client for the public, read-only OpsPilot showcase API.
 *
 * This module is intentionally separate from `@/lib/api/client`: the showcase
 * service is a standalone deployment that serves synthetic demonstration data,
 * so requests here use `GET` only, never attach OIDC access tokens, cookies or
 * any other credentials, and are not routed through the authenticated
 * production API client.
 */

import {
  SHOWCASE_WARNING,
  type ShowcaseApproval,
  type ShowcaseArchitectureItem,
  type ShowcaseBreakdownItem,
  type ShowcaseDashboardStats,
  type ShowcaseEvidence,
  type ShowcaseHealth,
  type ShowcaseIncident,
  type ShowcaseInvestigation,
  type ShowcaseInvestigationRecord,
  type ShowcaseRecommendedAction,
  type ShowcaseSnapshot,
  type ShowcaseTicket,
} from "./data";

export const SHOWCASE_API_URL_ENV = "NEXT_PUBLIC_OPSPILOT_SHOWCASE_API_URL";

export type ShowcaseApiErrorKind = "configuration" | "network" | "response" | "malformed";

export class ShowcaseApiError extends Error {
  readonly kind: ShowcaseApiErrorKind;

  constructor(message: string, kind: ShowcaseApiErrorKind) {
    super(message);
    this.name = "ShowcaseApiError";
    this.kind = kind;
  }
}

/**
 * The configured showcase API origin, or an empty string when it is missing.
 * Read lazily so Next.js can inline the public build-time variable and tests
 * can stub it without reloading the module. There is deliberately no localhost
 * fallback: a missing value must surface as a visible configuration error.
 */
export function getShowcaseApiUrl(): string {
  return (process.env.NEXT_PUBLIC_OPSPILOT_SHOWCASE_API_URL ?? "")
    .trim()
    .replace(/\/+$/, "");
}

export const SHOWCASE_API_PATHS = {
  health: "/health",
  dashboard: "/api/showcase/dashboard",
  incidents: "/api/showcase/incidents",
  investigations: "/api/showcase/investigations",
  approvals: "/api/showcase/approvals",
  tickets: "/api/showcase/tickets",
  architecture: "/api/showcase/architecture",
} as const;

const CONFIGURATION_MESSAGE = `The showcase API URL is not configured. Set ${SHOWCASE_API_URL_ENV} to the public showcase API origin (for example https://opspilot-13zk.onrender.com) and rebuild the frontend.`;

export function showcaseErrorMessage(error: unknown): string {
  if (error instanceof ShowcaseApiError) return error.message;
  if (error instanceof Error) return error.message;
  return "The showcase data could not be loaded.";
}

export function isShowcaseConfigurationError(error: unknown): boolean {
  return error instanceof ShowcaseApiError && error.kind === "configuration";
}

async function fetchJson(path: string, signal?: AbortSignal): Promise<unknown> {
  const baseUrl = getShowcaseApiUrl();
  if (!baseUrl) {
    throw new ShowcaseApiError(CONFIGURATION_MESSAGE, "configuration");
  }

  let response: Response;
  try {
    response = await fetch(`${baseUrl}${path}`, {
      method: "GET",
      headers: { Accept: "application/json" },
      signal,
      cache: "no-store",
    });
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError") throw error;
    throw new ShowcaseApiError(
      "The showcase API could not be reached. It may be starting up or temporarily unavailable — check your connection and try again.",
      "network",
    );
  }

  if (!response.ok) {
    throw new ShowcaseApiError(
      `The showcase API returned an unexpected response (HTTP ${response.status}) for ${path}.`,
      "response",
    );
  }

  try {
    return await response.json();
  } catch {
    throw new ShowcaseApiError(
      `The showcase API returned invalid JSON for ${path}.`,
      "malformed",
    );
  }
}

function malformed(path: string): ShowcaseApiError {
  return new ShowcaseApiError(
    `The showcase API returned data in an unexpected shape for ${path}.`,
    "malformed",
  );
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function hasStrings(record: Record<string, unknown>, fields: string[]): boolean {
  return fields.every((field) => typeof record[field] === "string");
}

function assertRecord(value: unknown, path: string): Record<string, unknown> {
  if (!isRecord(value)) throw malformed(path);
  return value;
}

function assertArray(value: unknown, path: string): unknown[] {
  if (!Array.isArray(value)) throw malformed(path);
  return value;
}

function parseBreakdown(value: unknown, path: string): ShowcaseBreakdownItem[] {
  return assertArray(value, path).map((item) => {
    const record = assertRecord(item, path);
    if (typeof record.name !== "string" || typeof record.count !== "number") {
      throw malformed(path);
    }
    return { name: record.name, count: record.count };
  });
}

export function parseHealth(value: unknown): ShowcaseHealth {
  const path = SHOWCASE_API_PATHS.health;
  const record = assertRecord(value, path);
  if (record.status !== "ok" || typeof record.environment !== "string") {
    throw malformed(path);
  }
  return {
    status: record.status,
    environment: record.environment,
    synthetic: record.synthetic === true,
    warning: typeof record.warning === "string" ? record.warning : SHOWCASE_WARNING,
  };
}

const DASHBOARD_NUMBER_FIELDS: Array<keyof ShowcaseDashboardStats> = [
  "total_incidents",
  "open_incidents",
  "investigating_incidents",
  "awaiting_approval_incidents",
  "resolved_incidents",
  "total_tickets",
  "open_tickets",
  "total_investigations",
  "pending_approvals",
  "completed_investigations",
  "failed_investigations",
];

export function parseDashboard(value: unknown): ShowcaseDashboardStats {
  const path = SHOWCASE_API_PATHS.dashboard;
  const record = assertRecord(value, path);
  for (const field of DASHBOARD_NUMBER_FIELDS) {
    if (typeof record[field] !== "number") throw malformed(path);
  }
  if (
    !Array.isArray(record.incidents_by_severity) ||
    !Array.isArray(record.incidents_by_status) ||
    !Array.isArray(record.investigations_by_workflow_status)
  ) {
    throw malformed(path);
  }
  return {
    total_incidents: record.total_incidents as number,
    open_incidents: record.open_incidents as number,
    investigating_incidents: record.investigating_incidents as number,
    awaiting_approval_incidents: record.awaiting_approval_incidents as number,
    resolved_incidents: record.resolved_incidents as number,
    total_tickets: record.total_tickets as number,
    open_tickets: record.open_tickets as number,
    total_investigations: record.total_investigations as number,
    pending_approvals: record.pending_approvals as number,
    completed_investigations: record.completed_investigations as number,
    failed_investigations: record.failed_investigations as number,
    incidents_by_severity: parseBreakdown(record.incidents_by_severity, path),
    incidents_by_status: parseBreakdown(record.incidents_by_status, path),
    investigations_by_workflow_status: parseBreakdown(
      record.investigations_by_workflow_status,
      path,
    ),
  };
}

export function parseIncidents(value: unknown): ShowcaseIncident[] {
  const path = SHOWCASE_API_PATHS.incidents;
  return assertArray(value, path).map((item) => {
    const record = assertRecord(item, path);
    if (
      !hasStrings(record, [
        "id",
        "incident_number",
        "title",
        "severity",
        "priority",
        "status",
        "created_at",
        "updated_at",
      ])
    ) {
      throw malformed(path);
    }
    return record as unknown as ShowcaseIncident;
  });
}

function parseRecommendedActions(value: unknown, path: string): ShowcaseRecommendedAction[] {
  return assertArray(value, path).map((action) => {
    const record = assertRecord(action, path);
    if (typeof record.description !== "string") throw malformed(path);
    return {
      description: record.description,
      rationale: typeof record.rationale === "string" ? record.rationale : null,
      risk_level: typeof record.risk_level === "string" ? record.risk_level : null,
      requires_human_review:
        typeof record.requires_human_review === "boolean" ? record.requires_human_review : null,
    };
  });
}

function parseEvidence(value: unknown, path: string): ShowcaseEvidence[] {
  return assertArray(value, path).map((item) => {
    const record = assertRecord(item, path);
    if (!hasStrings(record, ["id", "investigation_id", "evidence_type", "created_at"])) {
      throw malformed(path);
    }
    return {
      id: record.id as string,
      investigation_id: record.investigation_id as string,
      evidence_type: record.evidence_type as string,
      source: typeof record.source === "string" ? record.source : null,
      content: record.content ?? null,
      metadata: isRecord(record.metadata) ? record.metadata : {},
      created_at: record.created_at as string,
    };
  });
}

function parseInvestigationRecord(value: unknown, path: string): ShowcaseInvestigationRecord {
  const record = assertRecord(value, path);
  if (
    !hasStrings(record, [
      "id",
      "incident_id",
      "investigation_number",
      "status",
      "created_at",
      "updated_at",
    ])
  ) {
    throw malformed(path);
  }
  const report = record.report == null ? null : assertRecord(record.report, path);
  return {
    id: record.id as string,
    incident_id: record.incident_id as string,
    investigation_number: record.investigation_number as string,
    status: record.status as string,
    summary: typeof record.summary === "string" ? record.summary : null,
    suspected_root_cause:
      typeof record.suspected_root_cause === "string" ? record.suspected_root_cause : null,
    report: report
      ? {
          summary: typeof report.summary === "string" ? report.summary : null,
          recommended_actions: parseRecommendedActions(report.recommended_actions ?? [], path),
        }
      : null,
    thread_id: typeof record.thread_id === "string" ? record.thread_id : null,
    workflow_status: typeof record.workflow_status === "string" ? record.workflow_status : null,
    last_error: typeof record.last_error === "string" ? record.last_error : null,
    planner_used: typeof record.planner_used === "boolean" ? record.planner_used : null,
    planner_status: typeof record.planner_status === "string" ? record.planner_status : null,
    planner_error: typeof record.planner_error === "string" ? record.planner_error : null,
    started_at: typeof record.started_at === "string" ? record.started_at : null,
    completed_at: typeof record.completed_at === "string" ? record.completed_at : null,
    created_at: record.created_at as string,
    updated_at: record.updated_at as string,
  };
}

export function parseInvestigations(value: unknown): ShowcaseInvestigation[] {
  const path = SHOWCASE_API_PATHS.investigations;
  return assertArray(value, path).map((item) => {
    const record = assertRecord(item, path);
    if (!hasStrings(record, ["incidentNumber", "recommendation"])) throw malformed(path);
    const findings = assertArray(record.findings, path);
    if (findings.some((finding) => typeof finding !== "string")) throw malformed(path);
    return {
      investigation: parseInvestigationRecord(record.investigation, path),
      incidentNumber: record.incidentNumber as string,
      findings: findings as string[],
      recommendation: record.recommendation as string,
      evidence: parseEvidence(record.evidence, path),
    };
  });
}

export function parseApprovals(value: unknown): ShowcaseApproval[] {
  const path = SHOWCASE_API_PATHS.approvals;
  return assertArray(value, path).map((item) => {
    const record = assertRecord(item, path);
    if (!hasStrings(record, ["incidentNumber", "investigationNumber", "rationale", "recommendedAction"])) {
      throw malformed(path);
    }
    const approval = assertRecord(record.approval, path);
    if (!hasStrings(approval, ["id", "incident_id", "approval_type", "status", "requested_at", "created_at"])) {
      throw malformed(path);
    }
    return {
      approval: {
        id: approval.id as string,
        incident_id: approval.incident_id as string,
        investigation_id:
          typeof approval.investigation_id === "string" ? approval.investigation_id : "",
        approval_type: approval.approval_type as string,
        status: approval.status as string,
        requested_at: approval.requested_at as string,
        decided_at: typeof approval.decided_at === "string" ? approval.decided_at : null,
        decided_by: typeof approval.decided_by === "string" ? approval.decided_by : null,
        decision_reason:
          typeof approval.decision_reason === "string" ? approval.decision_reason : null,
        created_at: approval.created_at as string,
      },
      incidentNumber: record.incidentNumber as string,
      investigationNumber: record.investigationNumber as string,
      rationale: record.rationale as string,
      recommendedAction: record.recommendedAction as string,
    };
  });
}

export function parseTickets(value: unknown): ShowcaseTicket[] {
  const path = SHOWCASE_API_PATHS.tickets;
  return assertArray(value, path).map((item) => {
    const record = assertRecord(item, path);
    if (
      !hasStrings(record, [
        "id",
        "ticket_number",
        "title",
        "priority",
        "status",
        "created_at",
        "updated_at",
      ])
    ) {
      throw malformed(path);
    }
    return {
      id: record.id as string,
      ticket_number: record.ticket_number as string,
      incident_id: typeof record.incident_id === "string" ? record.incident_id : null,
      title: record.title as string,
      description: typeof record.description === "string" ? record.description : null,
      priority: record.priority as string,
      status: record.status as string,
      assignee: typeof record.assignee === "string" ? record.assignee : null,
      assignedTeam: typeof record.assignedTeam === "string" ? record.assignedTeam : null,
      created_at: record.created_at as string,
      updated_at: record.updated_at as string,
      closed_at: typeof record.closed_at === "string" ? record.closed_at : null,
    };
  });
}

export function parseArchitecture(value: unknown): ShowcaseArchitectureItem[] {
  const path = SHOWCASE_API_PATHS.architecture;
  return assertArray(value, path).map((item) => {
    const record = assertRecord(item, path);
    if (!hasStrings(record, ["name", "detail"])) throw malformed(path);
    return { name: record.name as string, detail: record.detail as string };
  });
}

/**
 * Load every read-only showcase resource. All requests are plain unauthenticated
 * `GET`s; failures reject with a `ShowcaseApiError` rather than falling back to
 * bundled fixture data, so the page never mistakes an offline API for a live one.
 */
export async function fetchShowcaseSnapshot(signal?: AbortSignal): Promise<ShowcaseSnapshot> {
  const [health, dashboard, incidents, investigations, approvals, tickets, architecture] =
    await Promise.all([
      fetchJson(SHOWCASE_API_PATHS.health, signal).then(parseHealth),
      fetchJson(SHOWCASE_API_PATHS.dashboard, signal).then(parseDashboard),
      fetchJson(SHOWCASE_API_PATHS.incidents, signal).then(parseIncidents),
      fetchJson(SHOWCASE_API_PATHS.investigations, signal).then(parseInvestigations),
      fetchJson(SHOWCASE_API_PATHS.approvals, signal).then(parseApprovals),
      fetchJson(SHOWCASE_API_PATHS.tickets, signal).then(parseTickets),
      fetchJson(SHOWCASE_API_PATHS.architecture, signal).then(parseArchitecture),
    ]);

  return { health, dashboard, incidents, investigations, approvals, tickets, architecture };
}
