import { beforeEach, describe, expect, it, vi } from "vitest";

import {
  ShowcaseApiError,
  fetchShowcaseSnapshot,
  getShowcaseApiUrl,
} from "@/lib/showcase/api";

const BASE = "https://showcase.example.com";

const PAYLOADS: Record<string, unknown> = {
  "/health": {
    status: "ok",
    environment: "showcase",
    synthetic: true,
    warning: "SHOWCASE ENVIRONMENT — SYNTHETIC DATA — READ ONLY",
  },
  "/api/showcase/dashboard": {
    total_incidents: 8,
    open_incidents: 2,
    investigating_incidents: 2,
    awaiting_approval_incidents: 1,
    resolved_incidents: 2,
    total_tickets: 5,
    open_tickets: 3,
    total_investigations: 4,
    pending_approvals: 2,
    completed_investigations: 1,
    failed_investigations: 0,
    incidents_by_severity: [{ name: "medium", count: 3 }],
    incidents_by_status: [{ name: "open", count: 2 }],
    investigations_by_workflow_status: [{ name: "running", count: 2 }],
  },
  "/api/showcase/incidents": [
    {
      id: "showcase-inc-001",
      incident_number: "INC-DEMO-1042",
      title: "Synthetic incident",
      description: "Synthetic description",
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
  ],
  "/api/showcase/investigations": [
    {
      investigation: {
        id: "showcase-inv-001",
        incident_id: "showcase-inc-001",
        investigation_number: "INV-DEMO-2101",
        status: "running",
        summary: "Synthetic summary",
        suspected_root_cause: "Synthetic cause",
        report: {
          summary: "Synthetic report",
          recommended_actions: [
            {
              description: "Synthetic action",
              rationale: "Synthetic rationale",
              risk_level: "low",
              requires_human_review: true,
            },
          ],
        },
        thread_id: "thread-001",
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
      incidentNumber: "INC-DEMO-1042",
      findings: ["Synthetic finding"],
      recommendation: "Synthetic recommendation",
      evidence: [
        {
          id: "showcase-inv-001-ev-1",
          investigation_id: "showcase-inv-001",
          evidence_type: "metric_summary",
          source: "synthetic metrics",
          content: "Synthetic evidence",
          metadata: {},
          created_at: "2026-12-09T08:40:00Z",
        },
      ],
    },
  ],
  "/api/showcase/approvals": [
    {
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
      incidentNumber: "INC-DEMO-1043",
      investigationNumber: "INV-DEMO-2103",
      rationale: "Synthetic rationale",
      recommendedAction: "Synthetic action",
    },
  ],
  "/api/showcase/tickets": [
    {
      id: "showcase-tkt-001",
      ticket_number: "SUP-DEMO-501",
      incident_id: "showcase-inc-001",
      title: "Synthetic ticket",
      description: "Synthetic description",
      priority: "high",
      status: "in_progress",
      assignee: "Platform Support",
      assignedTeam: "Platform Support",
      created_at: "2026-12-09T08:30:00Z",
      updated_at: "2026-12-09T09:10:00Z",
      closed_at: null,
    },
  ],
  "/api/showcase/architecture": [{ name: "FastAPI", detail: "Synthetic detail" }],
};

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function installFetch(overrides: Record<string, Response> = {}) {
  const mock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
    const { pathname } = new URL(String(input));
    const response = overrides[pathname] ?? jsonResponse(PAYLOADS[pathname]);
    void init;
    return Promise.resolve(response);
  });
  vi.stubGlobal("fetch", mock);
  return mock;
}

beforeEach(() => {
  vi.stubEnv("NEXT_PUBLIC_OPSPILOT_SHOWCASE_API_URL", BASE);
});

describe("showcase API client", () => {
  it("loads every showcase endpoint with unauthenticated GET requests", async () => {
    const fetchMock = installFetch();

    const snapshot = await fetchShowcaseSnapshot();

    const requestedPaths = fetchMock.mock.calls.map(
      ([input]) => new URL(String(input)).pathname,
    );
    expect(requestedPaths).toEqual([
      "/health",
      "/api/showcase/dashboard",
      "/api/showcase/incidents",
      "/api/showcase/investigations",
      "/api/showcase/approvals",
      "/api/showcase/tickets",
      "/api/showcase/architecture",
    ]);

    for (const [input, init] of fetchMock.mock.calls) {
      expect(String(input).startsWith(BASE)).toBe(true);
      expect(init).toMatchObject({ method: "GET", headers: { Accept: "application/json" } });
      expect(init?.headers).not.toHaveProperty("Authorization");
      expect(init).not.toHaveProperty("credentials");
      expect(init?.body).toBeUndefined();
    }

    expect(snapshot.health.status).toBe("ok");
    expect(snapshot.dashboard.total_incidents).toBe(8);
    expect(snapshot.incidents[0].incident_number).toBe("INC-DEMO-1042");
    expect(snapshot.investigations[0].evidence).toHaveLength(1);
    expect(snapshot.approvals[0].approval.status).toBe("pending");
    expect(snapshot.tickets[0].assignedTeam).toBe("Platform Support");
    expect(snapshot.architecture[0].name).toBe("FastAPI");
  });

  it("rejects with a configuration error and sends no request when the URL is missing", async () => {
    vi.stubEnv("NEXT_PUBLIC_OPSPILOT_SHOWCASE_API_URL", "");
    const fetchMock = installFetch();

    await expect(fetchShowcaseSnapshot()).rejects.toMatchObject({
      name: "ShowcaseApiError",
      kind: "configuration",
      message: expect.stringContaining("NEXT_PUBLIC_OPSPILOT_SHOWCASE_API_URL"),
    });
    expect(fetchMock).not.toHaveBeenCalled();
    expect(getShowcaseApiUrl()).toBe("");
  });

  it("strips trailing slashes from the configured origin", async () => {
    vi.stubEnv("NEXT_PUBLIC_OPSPILOT_SHOWCASE_API_URL", `${BASE}//`);
    const fetchMock = installFetch();

    await fetchShowcaseSnapshot();

    expect(getShowcaseApiUrl()).toBe(BASE);
    expect(fetchMock.mock.calls[0][0]).toBe(`${BASE}/health`);
  });

  it("rejects a non-success response instead of returning partial data", async () => {
    installFetch({
      "/api/showcase/dashboard": jsonResponse({ detail: "unavailable" }, 503),
    });

    await expect(fetchShowcaseSnapshot()).rejects.toMatchObject({
      name: "ShowcaseApiError",
      kind: "response",
      message: expect.stringContaining("HTTP 503"),
    });
  });

  it("rejects malformed payloads safely", async () => {
    installFetch({ "/api/showcase/incidents": jsonResponse([{ id: "missing-fields" }]) });

    await expect(fetchShowcaseSnapshot()).rejects.toMatchObject({
      name: "ShowcaseApiError",
      kind: "malformed",
    });
  });

  it("rejects invalid JSON safely", async () => {
    installFetch({
      "/api/showcase/architecture": new Response("not-json", {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    });

    await expect(fetchShowcaseSnapshot()).rejects.toBeInstanceOf(ShowcaseApiError);
    await expect(fetchShowcaseSnapshot()).rejects.toMatchObject({ kind: "malformed" });
  });
});
