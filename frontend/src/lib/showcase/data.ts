/**
 * Synthetic showcase fixtures for the public `/showcase` route.
 *
 * Every record below is entirely fictional demonstration data invented for
 * this page: the services, incidents, investigations, approvals and support
 * tickets do not belong to a real customer or a production system. The shapes
 * deliberately mirror the generated API types (`Incident`, `Investigation`,
 * `Approval`, `Ticket`, `DashboardStats`, `Evidence` in
 * `src/lib/api/types.ts`) so the showcase renders exactly like the real
 * dashboard, but nothing here is fetched from a backend and no record can be
 * created, updated or decided from this page.
 */

import type {
  Approval,
  DashboardStats,
  Evidence,
  Incident,
  Investigation,
  Ticket,
} from "@/lib/api/types";

/** KPI totals the showcase dashboard reports (derived note: see `showcaseStats`). */
export const SHOWCASE_GITHUB_URL = "https://github.com/varun539/OpsPilot";

export const showcaseIncidents: Incident[] = [
  {
    id: "showcase-inc-001",
    incident_number: "INC-DEMO-1042",
    title: "Checkout API elevated p95 latency after cache warm-up",
    description:
      "Synthetic example: p95 latency on the fictional checkout-api service rose above threshold shortly after a cache warm-up job ran.",
    severity: "high",
    priority: "p2",
    status: "investigating",
    source: "showcase fixture",
    environment: "showcase",
    service_name: "checkout-api",
    created_at: "2026-12-09T08:14:00Z",
    updated_at: "2026-12-09T09:02:00Z",
    resolved_at: null,
  },
  {
    id: "showcase-inc-002",
    incident_number: "INC-DEMO-1043",
    title: "Worker queue backlog growing on image-resize jobs",
    description:
      "Synthetic example: the fictional media-worker queue depth increased steadily while workers stayed healthy.",
    severity: "medium",
    priority: "p3",
    status: "awaiting_approval",
    source: "showcase fixture",
    environment: "showcase",
    service_name: "media-worker",
    created_at: "2026-12-09T07:40:00Z",
    updated_at: "2026-12-09T08:55:00Z",
    resolved_at: null,
  },
  {
    id: "showcase-inc-003",
    incident_number: "INC-DEMO-1044",
    title: "Intermittent 502s from the public edge gateway",
    description:
      "Synthetic example: brief 502 responses from the fictional edge-gateway during a configuration reload.",
    severity: "critical",
    priority: "p1",
    status: "open",
    source: "showcase fixture",
    environment: "showcase",
    service_name: "edge-gateway",
    created_at: "2026-12-10T06:05:00Z",
    updated_at: "2026-12-10T06:20:00Z",
    resolved_at: null,
  },
  {
    id: "showcase-inc-004",
    incident_number: "INC-DEMO-1045",
    title: "Search relevance regression for demo catalogue queries",
    description:
      "Synthetic example: fictional catalogue search results drifted after an index rebuild; no errors, only poorer ranking.",
    severity: "low",
    priority: "p4",
    status: "open",
    source: "showcase fixture",
    environment: "showcase",
    service_name: "catalogue-search",
    created_at: "2026-12-10T07:31:00Z",
    updated_at: "2026-12-10T07:45:00Z",
    resolved_at: null,
  },
  {
    id: "showcase-inc-005",
    incident_number: "INC-DEMO-1046",
    title: "Nightly reporting job missed its completion window",
    description:
      "Synthetic example: the fictional reports-job finished 40 minutes late, delaying the morning digest.",
    severity: "medium",
    priority: "p3",
    status: "resolved",
    source: "showcase fixture",
    environment: "showcase",
    service_name: "reports-job",
    created_at: "2026-12-08T22:10:00Z",
    updated_at: "2026-12-09T01:12:00Z",
    resolved_at: "2026-12-09T01:12:00Z",
  },
  {
    id: "showcase-inc-006",
    incident_number: "INC-DEMO-1047",
    title: "Database connection pool saturation on the orders service",
    description:
      "Synthetic example: fictional orders-api exhausted its connection pool under a traffic spike from a sales event.",
    severity: "high",
    priority: "p2",
    status: "resolved",
    source: "showcase fixture",
    environment: "showcase",
    service_name: "orders-api",
    created_at: "2026-12-08T15:26:00Z",
    updated_at: "2026-12-08T17:40:00Z",
    resolved_at: "2026-12-08T17:40:00Z",
  },
  {
    id: "showcase-inc-007",
    incident_number: "INC-DEMO-1048",
    title: "Stale feature flags served to a subset of tenants",
    description:
      "Synthetic example: a fictional flags service served cached flag values for roughly ten minutes.",
    severity: "low",
    priority: "p4",
    status: "closed",
    source: "showcase fixture",
    environment: "showcase",
    service_name: "feature-flags",
    created_at: "2026-12-07T11:03:00Z",
    updated_at: "2026-12-07T12:00:00Z",
    resolved_at: "2026-12-07T11:52:00Z",
  },
  {
    id: "showcase-inc-008",
    incident_number: "INC-DEMO-1049",
    title: "Payment webhook retries exhausting provider budget",
    description:
      "Synthetic example: the fictional payments-webhooks consumer retried a failing endpoint more aggressively than configured.",
    severity: "medium",
    priority: "p3",
    status: "investigating",
    source: "showcase fixture",
    environment: "showcase",
    service_name: "payments-webhooks",
    created_at: "2026-12-10T05:48:00Z",
    updated_at: "2026-12-10T06:37:00Z",
    resolved_at: null,
  },
];

function showcaseEvidence(
  investigationId: string,
  items: Array<Pick<Evidence, "evidence_type" | "source" | "content" | "metadata">>,
): Evidence[] {
  return items.map((item, index) => ({
    id: `${investigationId}-ev-${index + 1}`,
    investigation_id: investigationId,
    evidence_type: item.evidence_type,
    source: item.source ?? null,
    content: item.content ?? null,
    metadata: item.metadata ?? {},
    created_at: "2026-12-09T08:40:00Z",
  }));
}

export interface ShowcaseInvestigation {
  investigation: Investigation;
  incidentNumber: string;
  findings: string[];
  recommendation: string;
  evidence: Evidence[];
}

export const showcaseInvestigations: ShowcaseInvestigation[] = [
  {
    incidentNumber: "INC-DEMO-1042",
    findings: [
      "Latency rose within minutes of the cache warm-up job starting, while error rates stayed flat.",
      "Retrieved runbook excerpts point at unbounded cache-key cardinality as a known cause of eviction storms.",
    ],
    recommendation:
      "Example recommendation: cap warm-up concurrency and add a cardinality guardrail before re-running the job (requires human approval in the real product).",
    evidence: showcaseEvidence("showcase-inv-001", [
      {
        evidence_type: "metric_summary",
        source: "synthetic metrics",
        content: "checkout-api p95 latency: 240ms baseline -> 1.9s during warm-up window.",
      },
      {
        evidence_type: "runbook_excerpt",
        source: "knowledge base (BM25 + semantic)",
        content:
          "Runbook RB-CACHE-07: warm-up jobs must bound key cardinality or evictions cascade into origin latency.",
      },
    ]),
    investigation: {
      id: "showcase-inv-001",
      incident_id: "showcase-inc-001",
      investigation_number: "INV-DEMO-2101",
      status: "running",
      summary:
        "Synthetic investigation: latency correlates with the cache warm-up window; the likely mechanism is eviction pressure from unbounded key cardinality.",
      suspected_root_cause:
        "Cache warm-up generated more distinct keys than the eviction policy could absorb, pushing reads to the origin.",
      report: {
        summary:
          "Latency followed the warm-up job, not a deploy. Retrieved runbook evidence matches the observed pattern.",
        recommended_actions: [
          {
            description:
              "Bound warm-up concurrency and key cardinality, then re-run during off-peak.",
            rationale: "Removes the eviction pressure identified in the timeline.",
            risk_level: "medium",
            requires_human_review: true,
          },
        ],
      },
      thread_id: "showcase-thread-001",
      workflow_status: "running",
      last_error: null,
      planner_used: true,
      planner_status: "planned",
      planner_error: null,
      started_at: "2026-12-09T08:20:00Z",
      completed_at: null,
      created_at: "2026-12-09T08:20:00Z",
      updated_at: "2026-12-09T09:02:00Z",
    },
  },
  {
    incidentNumber: "INC-DEMO-1047",
    findings: [
      "Connection wait time climbed sharply at the start of the fictional sales event; active queries stayed normal.",
      "Evidence from the retrieved incident notes matches a pool-size mismatch after a configuration change.",
    ],
    recommendation:
      "Example recommendation: raise the pool ceiling temporarily and review the recent configuration change (already approved in this fictional example).",
    evidence: showcaseEvidence("showcase-inv-002", [
      {
        evidence_type: "metric_summary",
        source: "synthetic metrics",
        content: "orders-api pool waiters: 0 -> 140 over 6 minutes; p95 latency 5.8s.",
      },
      {
        evidence_type: "incident_note",
        source: "knowledge base (BM25 + semantic)",
        content:
          "Past incident note: pool saturation after config change recovered once the ceiling was raised and the change reviewed.",
      },
    ]),
    investigation: {
      id: "showcase-inv-002",
      incident_id: "showcase-inc-006",
      investigation_number: "INV-DEMO-2102",
      status: "completed",
      summary:
        "Synthetic investigation: pool saturation during a traffic spike; remediation was approved and the incident resolved.",
      suspected_root_cause:
        "Connection pool ceiling was too low for the traffic spike following a configuration change.",
      report: {
        summary:
          "Waiters spiked while active work stayed flat — classic pool ceiling symptom, corroborated by retrieved incident notes.",
        recommended_actions: [
          {
            description: "Raise the pool ceiling and review the configuration change.",
            rationale: "Directly addresses the observed waiter growth.",
            risk_level: "low",
            requires_human_review: true,
          },
        ],
      },
      thread_id: "showcase-thread-002",
      workflow_status: "completed",
      last_error: null,
      planner_used: true,
      planner_status: "planned",
      planner_error: null,
      started_at: "2026-12-08T15:40:00Z",
      completed_at: "2026-12-08T16:05:00Z",
      created_at: "2026-12-08T15:40:00Z",
      updated_at: "2026-12-08T17:40:00Z",
    },
  },
  {
    incidentNumber: "INC-DEMO-1043",
    findings: [
      "Queue depth grows while per-job processing time is unchanged, suggesting intake exceeds worker capacity.",
      "A draft report is ready and waiting for a human decision before any scaling action is taken.",
    ],
    recommendation:
      "Example recommendation: scale media-worker replicas by two for the peak window (pending approval in this fictional example — nothing can be approved here).",
    evidence: showcaseEvidence("showcase-inv-003", [
      {
        evidence_type: "metric_summary",
        source: "synthetic metrics",
        content: "media-worker queue depth: 120 -> 4,800 jobs over 90 minutes; job duration flat.",
      },
      {
        evidence_type: "analysis_note",
        source: "synthetic analysis",
        content:
          "Intake rate exceeds completion rate; adding workers is the lowest-risk lever before throttling intake.",
      },
    ]),
    investigation: {
      id: "showcase-inv-003",
      incident_id: "showcase-inc-002",
      investigation_number: "INV-DEMO-2103",
      status: "awaiting_approval",
      summary:
        "Synthetic investigation: backlog is an intake-versus-capacity imbalance; a scaling recommendation awaits approval.",
      suspected_root_cause:
        "Worker capacity did not scale with a step-change in image-resize intake.",
      report: {
        summary:
          "Per-job duration is unchanged, so the backlog is capacity, not slow workers. Recommendation is staged for human approval.",
        recommended_actions: [
          {
            description: "Scale media-worker replicas by two for the peak window.",
            rationale: "Matches intake growth without changing job behaviour.",
            risk_level: "medium",
            requires_human_review: true,
          },
        ],
      },
      thread_id: "showcase-thread-003",
      workflow_status: "awaiting_approval",
      last_error: null,
      planner_used: false,
      planner_status: "linear",
      planner_error: null,
      started_at: "2026-12-09T07:55:00Z",
      completed_at: null,
      created_at: "2026-12-09T07:55:00Z",
      updated_at: "2026-12-09T08:55:00Z",
    },
  },
  {
    incidentNumber: "INC-DEMO-1049",
    findings: [
      "Retries concentrate on a single fictional provider endpoint that returns intermittent 500s.",
      "Retrieved guidance suggests bounded exponential backoff with jitter for this failure mode.",
    ],
    recommendation:
      "Example recommendation: apply bounded backoff with jitter and alert on retry budget burn (requires human approval in the real product).",
    evidence: showcaseEvidence("showcase-inv-004", [
      {
        evidence_type: "log_excerpt",
        source: "synthetic logs",
        content: "payments-webhooks: retry attempt 9 for event evt_demo_8812 within 40 seconds.",
      },
      {
        evidence_type: "runbook_excerpt",
        source: "knowledge base (BM25 + semantic)",
        content:
          "Runbook RB-WEBHOOK-03: cap retries with exponential backoff and jitter when the receiver is intermittently unavailable.",
      },
    ]),
    investigation: {
      id: "showcase-inv-004",
      incident_id: "showcase-inc-008",
      investigation_number: "INV-DEMO-2104",
      status: "running",
      summary:
        "Synthetic investigation: aggressive retries against an intermittently failing endpoint are burning the retry budget.",
      suspected_root_cause:
        "Retry policy lacks backoff, so a flaky receiver is hammered instead of paced.",
      report: {
        summary:
          "Retries cluster tightly in time against one endpoint; retrieved runbook guidance matches this failure mode.",
        recommended_actions: [
          {
            description: "Apply bounded exponential backoff with jitter to webhook retries.",
            rationale: "Paces retries and protects the provider budget.",
            risk_level: "low",
            requires_human_review: true,
          },
        ],
      },
      thread_id: "showcase-thread-004",
      workflow_status: "running",
      last_error: null,
      planner_used: true,
      planner_status: "planned",
      planner_error: null,
      started_at: "2026-12-10T06:10:00Z",
      completed_at: null,
      created_at: "2026-12-10T06:10:00Z",
      updated_at: "2026-12-10T06:37:00Z",
    },
  },
];

export interface ShowcaseApproval {
  approval: Approval;
  incidentNumber: string;
  investigationNumber: string;
  /** Why a human would review this in the real product; never an actionable decision here. */
  rationale: string;
  recommendedAction: string;
}

export const showcaseApprovals: ShowcaseApproval[] = [
  {
    incidentNumber: "INC-DEMO-1043",
    investigationNumber: "INV-DEMO-2103",
    rationale:
      "Example rationale: scaling workers changes running cost, so a human confirms the capacity spend before the workflow resumes.",
    recommendedAction: "Scale media-worker replicas by two for the peak window.",
    approval: {
      id: "showcase-apr-001",
      incident_id: "showcase-inc-002",
      investigation_id: "showcase-inv-003",
      approval_type: "investigation_action",
      status: "pending",
      requested_at: "2026-12-09T08:55:00Z",
      decided_at: null,
      decided_by: null,
      decision_reason: null,
      created_at: "2026-12-09T08:55:00Z",
    },
  },
  {
    incidentNumber: "INC-DEMO-1047",
    investigationNumber: "INV-DEMO-2102",
    rationale:
      "Example rationale: raising a database connection ceiling affects shared capacity, so the change was reviewed before applying it.",
    recommendedAction: "Raise the orders-api connection pool ceiling and review the config change.",
    approval: {
      id: "showcase-apr-002",
      incident_id: "showcase-inc-006",
      investigation_id: "showcase-inv-002",
      approval_type: "investigation_action",
      status: "approved",
      requested_at: "2026-12-08T15:58:00Z",
      decided_at: "2026-12-08T16:05:00Z",
      decided_by: "showcase-operator (fictional)",
      decision_reason: "Example decision: evidence matches the pool-ceiling pattern; approved.",
      created_at: "2026-12-08T15:58:00Z",
    },
  },
  {
    incidentNumber: "INC-DEMO-1042",
    investigationNumber: "INV-DEMO-2101",
    rationale:
      "Example rationale: re-running the warm-up job touches shared cache capacity, so the plan is staged for review rather than auto-applied.",
    recommendedAction: "Bound warm-up concurrency and key cardinality, then re-run off-peak.",
    approval: {
      id: "showcase-apr-003",
      incident_id: "showcase-inc-001",
      investigation_id: "showcase-inv-001",
      approval_type: "investigation_action",
      status: "pending",
      requested_at: "2026-12-09T09:02:00Z",
      decided_at: null,
      decided_by: null,
      decision_reason: null,
      created_at: "2026-12-09T09:02:00Z",
    },
  },
];

export interface ShowcaseTicket extends Ticket {
  /** Display team; the API `assignee` field carries the same fictional label. */
  assignedTeam: string;
}

export const showcaseTickets: ShowcaseTicket[] = [
  {
    id: "showcase-tkt-001",
    ticket_number: "SUP-DEMO-501",
    incident_id: "showcase-inc-001",
    title: "Customer reports slow fictional checkout pages",
    description: "Synthetic example ticket linked to INC-DEMO-1042.",
    priority: "high",
    status: "in_progress",
    assignee: "Platform Support",
    assignedTeam: "Platform Support",
    created_at: "2026-12-09T08:30:00Z",
    updated_at: "2026-12-09T09:10:00Z",
    closed_at: null,
  },
  {
    id: "showcase-tkt-002",
    ticket_number: "SUP-DEMO-502",
    incident_id: "showcase-inc-003",
    title: "Intermittent errors seen by demo storefront users",
    description: "Synthetic example ticket linked to INC-DEMO-1044.",
    priority: "critical",
    status: "open",
    assignee: "Network Operations",
    assignedTeam: "Network Operations",
    created_at: "2026-12-10T06:12:00Z",
    updated_at: "2026-12-10T06:12:00Z",
    closed_at: null,
  },
  {
    id: "showcase-tkt-003",
    ticket_number: "SUP-DEMO-503",
    incident_id: "showcase-inc-002",
    title: "Demo merchant uploads delayed in media pipeline",
    description: "Synthetic example ticket linked to INC-DEMO-1043.",
    priority: "medium",
    status: "open",
    assignee: "Platform Support",
    assignedTeam: "Platform Support",
    created_at: "2026-12-09T08:05:00Z",
    updated_at: "2026-12-09T08:05:00Z",
    closed_at: null,
  },
  {
    id: "showcase-tkt-004",
    ticket_number: "SUP-DEMO-504",
    incident_id: "showcase-inc-006",
    title: "Orders dashboard slowly refreshing during sales event",
    description: "Synthetic example ticket linked to INC-DEMO-1047; resolved with the incident.",
    priority: "medium",
    status: "resolved",
    assignee: "Database Team",
    assignedTeam: "Database Team",
    created_at: "2026-12-08T15:45:00Z",
    updated_at: "2026-12-08T17:30:00Z",
    closed_at: null,
  },
  {
    id: "showcase-tkt-005",
    ticket_number: "SUP-DEMO-505",
    incident_id: "showcase-inc-007",
    title: "Demo tenant sees stale feature flags",
    description: "Synthetic example ticket linked to INC-DEMO-1048.",
    priority: "low",
    status: "closed",
    assignee: "Core Services",
    assignedTeam: "Core Services",
    created_at: "2026-12-07T11:20:00Z",
    updated_at: "2026-12-07T12:05:00Z",
    closed_at: "2026-12-07T12:05:00Z",
  },
];

/**
 * Showcase KPIs, computed with the same rules as the backend dashboard stats
 * (open tickets = open + in_progress + blocked) so the numbers are internally
 * consistent with the fixtures above. For these fixtures: 8 total incidents,
 * 2 open, 2 investigating, 1 awaiting approval, 2 completed investigations,
 * 2 pending approvals, 3 open tickets.
 */
export const showcaseStats: DashboardStats = {
  total_incidents: showcaseIncidents.length,
  open_incidents: showcaseIncidents.filter((incident) => incident.status === "open").length,
  investigating_incidents: showcaseIncidents.filter(
    (incident) => incident.status === "investigating",
  ).length,
  awaiting_approval_incidents: showcaseIncidents.filter(
    (incident) => incident.status === "awaiting_approval",
  ).length,
  resolved_incidents: showcaseIncidents.filter(
    (incident) => incident.status === "resolved",
  ).length,
  total_tickets: showcaseTickets.length,
  open_tickets: showcaseTickets.filter((ticket) =>
    ["open", "in_progress", "blocked"].includes(ticket.status),
  ).length,
  total_investigations: showcaseInvestigations.length,
  pending_approvals: showcaseApprovals.filter((item) => item.approval.status === "pending")
    .length,
  completed_investigations: showcaseInvestigations.filter(
    (item) => item.investigation.workflow_status === "completed",
  ).length,
  failed_investigations: showcaseInvestigations.filter((item) =>
    ["failed", "resume_failed"].includes(item.investigation.workflow_status ?? ""),
  ).length,
  incidents_by_severity: breakdown(showcaseIncidents, (incident) => incident.severity),
  incidents_by_status: breakdown(showcaseIncidents, (incident) => incident.status),
  investigations_by_workflow_status: breakdown(
    showcaseInvestigations.map((item) => item.investigation),
    (investigation) => investigation.workflow_status ?? "unknown",
  ),
};

function breakdown<T>(items: T[], key: (item: T) => string): DashboardStats["incidents_by_severity"] {
  const counts = new Map<string, number>();
  for (const item of items) {
    const name = key(item);
    counts.set(name, (counts.get(name) ?? 0) + 1);
  }
  return [...counts.entries()]
    .map(([name, count]) => ({ name, count }))
    .sort((a, b) => b.count - a.count);
}

/** Architecture facts describing the real OpsPilot system (not executed here). */
export const showcaseArchitecture = [
  {
    name: "FastAPI",
    detail:
      "The real product serves incidents, investigations, approvals and tickets from a FastAPI backend with tenant-scoped service logic.",
  },
  {
    name: "LangGraph",
    detail:
      "Investigation workflows in the real product run as LangGraph state machines that can pause for human approval and resume afterwards.",
  },
  {
    name: "SQLite",
    detail:
      "Operational records (incidents, investigations, approvals, tickets) are stored in SQLite in the current deployment shape.",
  },
  {
    name: "ChromaDB",
    detail:
      "Runbooks and past incident notes are indexed in ChromaDB for retrieval-augmented investigation evidence.",
  },
  {
    name: "Hybrid retrieval (BM25 + semantic search)",
    detail:
      "The real retrieval layer fuses lexical BM25 matches with semantic vector search so evidence covers both exact and conceptual matches.",
  },
  {
    name: "RAG",
    detail:
      "Retrieved evidence grounds the investigation report in the real product; reports cite their supporting sources.",
  },
  {
    name: "Human-in-the-loop approvals",
    detail:
      "Recommended actions wait for a human decision in the real product — the workflow does not apply changes on its own.",
  },
  {
    name: "Next.js frontend",
    detail:
      "This dashboard is the Next.js frontend. The showcase route reuses its components but renders only local fictional fixtures.",
  },
] as const;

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
