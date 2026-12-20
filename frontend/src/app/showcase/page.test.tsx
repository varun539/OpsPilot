import { fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import ShowcasePage from "./page";
import { ShowcaseApiError } from "@/lib/showcase/api";
import type { ShowcaseSnapshot } from "@/lib/showcase/data";

const mocks = vi.hoisted(() => ({
  fetchShowcaseSnapshot: vi.fn(),
}));

vi.mock("@/lib/showcase/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/showcase/api")>();
  return { ...actual, fetchShowcaseSnapshot: mocks.fetchShowcaseSnapshot };
});

function makeSnapshot(): ShowcaseSnapshot {
  return {
    health: {
      status: "ok",
      environment: "showcase",
      synthetic: true,
      warning: "SHOWCASE ENVIRONMENT — SYNTHETIC DATA — READ ONLY",
    },
    dashboard: {
      total_incidents: 42,
      open_incidents: 7,
      investigating_incidents: 5,
      awaiting_approval_incidents: 2,
      resolved_incidents: 11,
      total_tickets: 9,
      open_tickets: 4,
      total_investigations: 12,
      pending_approvals: 3,
      completed_investigations: 9,
      failed_investigations: 1,
      incidents_by_severity: [
        { name: "critical", count: 6 },
        { name: "high", count: 4 },
      ],
      incidents_by_status: [
        { name: "open", count: 7 },
        { name: "resolved", count: 11 },
      ],
      investigations_by_workflow_status: [
        { name: "completed", count: 9 },
        { name: "running", count: 3 },
      ],
    },
    incidents: [
      {
        id: "api-inc-001",
        incident_number: "API-INC-9001",
        title: "API incident alpha",
        description: "Fetched from the showcase API.",
        severity: "critical",
        priority: "p1",
        status: "open",
        source: "showcase api",
        environment: "showcase",
        service_name: "api-service",
        created_at: "2026-12-10T06:05:00Z",
        updated_at: "2026-12-10T06:20:00Z",
        resolved_at: null,
      },
      {
        id: "api-inc-002",
        incident_number: "API-INC-9002",
        title: "API incident beta",
        description: "Fetched from the showcase API.",
        severity: "low",
        priority: "p4",
        status: "resolved",
        source: "showcase api",
        environment: "showcase",
        service_name: "worker-service",
        created_at: "2026-12-09T06:05:00Z",
        updated_at: "2026-12-09T07:05:00Z",
        resolved_at: "2026-12-09T07:05:00Z",
      },
      {
        id: "api-inc-003",
        incident_number: "API-INC-9003",
        title: "API incident gamma",
        description: "Fetched from the showcase API.",
        severity: "critical",
        priority: "p1",
        status: "resolved",
        source: "showcase api",
        environment: "showcase",
        service_name: "edge-service",
        created_at: "2026-12-08T06:05:00Z",
        updated_at: "2026-12-08T07:05:00Z",
        resolved_at: "2026-12-08T07:05:00Z",
      },
    ],
    investigations: [
      {
        investigation: {
          id: "api-inv-001",
          incident_id: "api-inc-001",
          investigation_number: "API-INV-7001",
          status: "running",
          summary: "Investigation summary alpha from the API.",
          suspected_root_cause: "Root cause alpha.",
          report: {
            summary: "Report alpha.",
            recommended_actions: [
              {
                description: "Action alpha.",
                rationale: "Rationale alpha.",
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
          started_at: "2026-12-10T06:20:00Z",
          completed_at: null,
          created_at: "2026-12-10T06:20:00Z",
          updated_at: "2026-12-10T06:40:00Z",
        },
        incidentNumber: "API-INC-9001",
        findings: ["Finding alpha from the API."],
        recommendation: "Recommendation alpha from the API.",
        evidence: [
          {
            id: "api-ev-001",
            investigation_id: "api-inv-001",
            evidence_type: "metric_summary",
            source: "synthetic metrics",
            content: "Evidence alpha content",
            metadata: {},
            created_at: "2026-12-10T06:30:00Z",
          },
        ],
      },
    ],
    approvals: [
      {
        approval: {
          id: "api-apr-001",
          incident_id: "api-inc-001",
          investigation_id: "api-inv-001",
          approval_type: "investigation_action",
          status: "pending",
          requested_at: "2026-12-10T06:45:00Z",
          decided_at: null,
          decided_by: null,
          decision_reason: null,
          created_at: "2026-12-10T06:45:00Z",
        },
        incidentNumber: "API-INC-9001",
        investigationNumber: "API-INV-7001",
        rationale: "Approval rationale alpha from the API.",
        recommendedAction: "Approval action alpha from the API.",
      },
    ],
    tickets: [
      {
        id: "api-tkt-001",
        ticket_number: "API-TKT-8001",
        incident_id: "api-inc-001",
        title: "API ticket alpha",
        description: "Fetched from the showcase API.",
        priority: "high",
        status: "in_progress",
        assignee: "API Support Team",
        assignedTeam: "API Support Team",
        created_at: "2026-12-10T06:10:00Z",
        updated_at: "2026-12-10T06:30:00Z",
        closed_at: null,
      },
    ],
    architecture: [
      {
        name: "Showcase FastAPI service",
        detail: "Architecture detail alpha from the API.",
      },
      {
        name: "Read-only API boundary",
        detail: "Architecture detail beta from the API.",
      },
    ],
  };
}

function kpiTextContent(label: string): string {
  const metrics = screen.getByLabelText("Key metrics");
  const labelElement = within(metrics).getByText(label);
  const card = labelElement.closest("div.rounded-lg");
  return card?.textContent ?? "";
}

beforeEach(() => {
  vi.stubEnv("NEXT_PUBLIC_OPSPILOT_SHOWCASE_API_URL", "https://showcase.example.com");
  mocks.fetchShowcaseSnapshot.mockReset();
});

describe("ShowcasePage", () => {
  it("renders a loading state while API responses are retrieved", () => {
    mocks.fetchShowcaseSnapshot.mockReturnValue(new Promise(() => undefined));

    render(<ShowcasePage />);

    expect(screen.getByText("Connecting to the showcase API…")).toBeInTheDocument();
    expect(screen.queryByText("API incident alpha")).not.toBeInTheDocument();
    expect(mocks.fetchShowcaseSnapshot).toHaveBeenCalledTimes(1);
  });

  it("renders KPI values from the showcase API dashboard response", async () => {
    mocks.fetchShowcaseSnapshot.mockResolvedValue(makeSnapshot());

    render(<ShowcasePage />);
    await screen.findAllByText("API incident alpha");

    expect(kpiTextContent("Total incidents")).toContain("42");
    expect(kpiTextContent("Open")).toContain("7");
    expect(kpiTextContent("Investigating")).toContain("5");
    expect(kpiTextContent("Pending approvals")).toContain("3");
    expect(kpiTextContent("Completed investigations")).toContain("9");
    expect(kpiTextContent("Open tickets")).toContain("4");
  });

  it("renders every showcase section from the API response", async () => {
    mocks.fetchShowcaseSnapshot.mockResolvedValue(makeSnapshot());

    render(<ShowcasePage />);
    await screen.findAllByText("API incident alpha");

    expect(screen.getByText("SHOWCASE ENVIRONMENT — SYNTHETIC DATA — READ ONLY")).toBeInTheDocument();
    expect(screen.getAllByText("API incident beta").length).toBeGreaterThan(0);
    expect(screen.getByText("API-INV-7001")).toBeInTheDocument();
    expect(screen.getByText("Finding alpha from the API.")).toBeInTheDocument();
    expect(screen.getByText("Evidence alpha content")).toBeInTheDocument();
    expect(screen.getByText("Approval rationale alpha from the API.")).toBeInTheDocument();
    expect(screen.getAllByText("API-TKT-8001").length).toBeGreaterThan(0);
    expect(screen.getAllByText("API Support Team").length).toBeGreaterThan(0);
    expect(screen.getByText("Showcase FastAPI service")).toBeInTheDocument();
    expect(screen.getByText("Architecture detail alpha from the API.")).toBeInTheDocument();
    expect(screen.getByText("View the source on GitHub")).toBeInTheDocument();
  });

  it("shows a connected indication after successful loading", async () => {
    mocks.fetchShowcaseSnapshot.mockResolvedValue(makeSnapshot());

    render(<ShowcasePage />);
    await screen.findAllByText("API incident alpha");

    expect(screen.getByText("Showcase API connected")).toBeInTheDocument();
    expect(screen.getByText("https://showcase.example.com")).toBeInTheDocument();
  });

  it("shows a friendly error and no demonstration data when the API is unavailable", async () => {
    mocks.fetchShowcaseSnapshot.mockRejectedValue(
      new ShowcaseApiError(
        "The showcase API could not be reached. It may be starting up or temporarily unavailable — check your connection and try again.",
        "network",
      ),
    );

    render(<ShowcasePage />);

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(/could not be reached/i);
    expect(screen.queryByText("API incident alpha")).not.toBeInTheDocument();
    expect(screen.queryByText("Showcase API connected")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /retry/i })).toBeInTheDocument();
  });

  it("retries failed requests and renders data after a successful retry", async () => {
    const user = userEvent.setup();
    mocks.fetchShowcaseSnapshot
      .mockRejectedValueOnce(new ShowcaseApiError("The showcase API could not be reached.", "network"))
      .mockResolvedValueOnce(makeSnapshot());

    render(<ShowcasePage />);

    await screen.findByRole("alert");
    await user.click(screen.getByRole("button", { name: /retry/i }));

    expect(await screen.findAllByText("API incident alpha")).not.toHaveLength(0);
    expect(mocks.fetchShowcaseSnapshot).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("shows a configuration error without retrying when the API URL is missing", async () => {
    mocks.fetchShowcaseSnapshot.mockRejectedValue(
      new ShowcaseApiError(
        "The showcase API URL is not configured. Set NEXT_PUBLIC_OPSPILOT_SHOWCASE_API_URL to the public showcase API origin and rebuild the frontend.",
        "configuration",
      ),
    );

    render(<ShowcasePage />);

    expect(await screen.findByRole("alert")).toHaveTextContent(
      /NEXT_PUBLIC_OPSPILOT_SHOWCASE_API_URL/,
    );
    expect(screen.queryByRole("button", { name: /retry/i })).not.toBeInTheDocument();
    expect(screen.queryByText("API incident alpha")).not.toBeInTheDocument();
  });

  it("searches and filters API incidents locally", async () => {
    const user = userEvent.setup();
    mocks.fetchShowcaseSnapshot.mockResolvedValue(makeSnapshot());

    render(<ShowcasePage />);
    await screen.findAllByText("API incident alpha");

    const search = screen.getByLabelText("Search fictional incidents");
    await user.type(search, "beta");

    expect(screen.getAllByText("API incident beta").length).toBeGreaterThan(0);
    expect(screen.queryByText("API incident alpha")).not.toBeInTheDocument();

    await user.clear(search);
    await user.selectOptions(screen.getByLabelText("Filter by severity"), "critical");

    expect(screen.getAllByText("API incident alpha").length).toBeGreaterThan(0);
    expect(screen.getAllByText("API incident gamma").length).toBeGreaterThan(0);
    expect(screen.queryByText("API incident beta")).not.toBeInTheDocument();

    await user.selectOptions(screen.getByLabelText("Filter by status"), "resolved");

    expect(screen.getAllByText("API incident gamma").length).toBeGreaterThan(0);
    expect(screen.queryByText("API incident alpha")).not.toBeInTheDocument();
  });

  it("shows an empty state when filters match nothing", async () => {
    const user = userEvent.setup();
    mocks.fetchShowcaseSnapshot.mockResolvedValue(makeSnapshot());

    render(<ShowcasePage />);
    await screen.findAllByText("API incident alpha");

    fireEvent.change(
      screen.getByLabelText("Search fictional incidents"),
      { target: { value: "no-such-fictional-incident" } },
    );

    expect(screen.getByText("No incidents match these filters")).toBeInTheDocument();
  });

  it("remains read-only with no mutation actions or authenticated links", async () => {
    mocks.fetchShowcaseSnapshot.mockResolvedValue(makeSnapshot());

    render(<ShowcasePage />);
    await screen.findAllByText("API incident alpha");

    const mutationName = /approve|reject|create|delete|new incident|sign in/i;
    expect(screen.queryByRole("button", { name: mutationName })).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: mutationName })).not.toBeInTheDocument();
    expect(
      screen.queryByRole("link", { name: /API-INC-9001/ }),
    ).not.toBeInTheDocument();
  });
});
