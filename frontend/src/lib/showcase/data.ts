/**
 * Constants and response types for the public `/showcase` route.
 *
 * The showcase page no longer ships synthetic records in the frontend bundle:
 * every demonstration record is fetched at runtime from the independently
 * deployed, read-only showcase API (see `src/lib/showcase/api.ts`). The types
 * below mirror that API's documented response schemas exactly — they are not
 * generated from the authenticated backend OpenAPI document because the
 * showcase service is a separate application.
 */

export const SHOWCASE_GITHUB_URL = "https://github.com/varun539/OpsPilot";

export const SHOWCASE_WARNING = "SHOWCASE ENVIRONMENT — SYNTHETIC DATA — READ ONLY";

export const SHOWCASE_SEVERITIES = [
  "critical",
  "high",
  "medium",
  "low",
  "info",
] as const;

export const SHOWCASE_INCIDENT_STATUSES = [
  "open",
  "investigating",
  "awaiting_approval",
  "resolved",
  "closed",
  "reopened",
] as const;

export interface ShowcaseHealth {
  status: string;
  environment: string;
  synthetic: boolean;
  warning: string;
}

export interface ShowcaseBreakdownItem {
  name: string;
  count: number;
}

/** `GET /api/showcase/dashboard` — the only source of showcase KPI totals. */
export interface ShowcaseDashboardStats {
  total_incidents: number;
  open_incidents: number;
  investigating_incidents: number;
  awaiting_approval_incidents: number;
  resolved_incidents: number;
  total_tickets: number;
  open_tickets: number;
  total_investigations: number;
  pending_approvals: number;
  completed_investigations: number;
  failed_investigations: number;
  incidents_by_severity: ShowcaseBreakdownItem[];
  incidents_by_status: ShowcaseBreakdownItem[];
  investigations_by_workflow_status: ShowcaseBreakdownItem[];
}

/** `GET /api/showcase/incidents` */
export interface ShowcaseIncident {
  id: string;
  incident_number: string;
  title: string;
  description: string | null;
  severity: string;
  priority: string;
  status: string;
  source: string;
  environment: string;
  service_name: string | null;
  created_at: string;
  updated_at: string;
  resolved_at: string | null;
}

/** Evidence nested in `GET /api/showcase/investigations`. */
export interface ShowcaseEvidence {
  id: string;
  investigation_id: string;
  evidence_type: string;
  source: string | null;
  content: unknown;
  metadata: Record<string, unknown>;
  created_at: string;
}

export interface ShowcaseRecommendedAction {
  description: string;
  rationale: string | null;
  risk_level: string | null;
  requires_human_review: boolean | null;
}

export interface ShowcaseInvestigationRecord {
  id: string;
  incident_id: string;
  investigation_number: string;
  status: string;
  summary: string | null;
  suspected_root_cause: string | null;
  report: {
    summary: string | null;
    recommended_actions: ShowcaseRecommendedAction[];
  } | null;
  thread_id: string | null;
  workflow_status: string | null;
  last_error: string | null;
  planner_used: boolean | null;
  planner_status: string | null;
  planner_error: string | null;
  started_at: string | null;
  completed_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface ShowcaseInvestigation {
  investigation: ShowcaseInvestigationRecord;
  incidentNumber: string;
  findings: string[];
  recommendation: string;
  evidence: ShowcaseEvidence[];
}

/** `GET /api/showcase/approvals` */
export interface ShowcaseApproval {
  approval: {
    id: string;
    incident_id: string;
    investigation_id: string;
    approval_type: string;
    status: string;
    requested_at: string;
    decided_at: string | null;
    decided_by: string | null;
    decision_reason: string | null;
    created_at: string;
  };
  incidentNumber: string;
  investigationNumber: string;
  rationale: string;
  recommendedAction: string;
}

/** `GET /api/showcase/tickets` */
export interface ShowcaseTicket {
  id: string;
  ticket_number: string;
  incident_id: string | null;
  title: string;
  description: string | null;
  priority: string;
  status: string;
  assignee: string | null;
  assignedTeam: string | null;
  created_at: string;
  updated_at: string;
  closed_at: string | null;
}

/** `GET /api/showcase/architecture` */
export interface ShowcaseArchitectureItem {
  name: string;
  detail: string;
}

/** Everything the showcase page renders, loaded in one consistent read. */
export interface ShowcaseSnapshot {
  health: ShowcaseHealth;
  dashboard: ShowcaseDashboardStats;
  incidents: ShowcaseIncident[];
  investigations: ShowcaseInvestigation[];
  approvals: ShowcaseApproval[];
  tickets: ShowcaseTicket[];
  architecture: ShowcaseArchitectureItem[];
}
