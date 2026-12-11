"use client";

import { useCallback, useEffect, useMemo, useState, type ReactNode } from "react";
import {
  AlertTriangle,
  ArrowUpRight,
  BrainCircuit,
  CheckCircle2,
  ClipboardList,
  ShieldCheck,
} from "lucide-react";

import { BreakdownChart } from "@/components/dashboard/breakdown-chart";
import { KpiCard } from "@/components/dashboard/kpi-card";
import {
  ApprovalStatusBadge,
  Badge,
  IncidentStatusBadge,
  PriorityBadge,
  SeverityBadge,
  TicketStatusBadge,
  WorkflowStatusBadge,
} from "@/components/ui/badge";
import { Card, CardBody, CardHeader, PageHeader } from "@/components/ui/card";
import { EmptyState, ErrorState, Skeleton, Spinner } from "@/components/ui/feedback";
import { Field, Input, Select } from "@/components/ui/field";
import {
  SHOWCASE_GITHUB_URL,
  SHOWCASE_INCIDENT_STATUSES,
  SHOWCASE_SEVERITIES,
  SHOWCASE_WARNING,
  type ShowcaseDashboardStats,
  type ShowcaseIncident,
  type ShowcaseSnapshot,
} from "@/lib/showcase/data";
import {
  fetchShowcaseSnapshot,
  getShowcaseApiUrl,
  isShowcaseConfigurationError,
  showcaseErrorMessage,
} from "@/lib/showcase/api";
import { formatDateTime, titleCase } from "@/lib/format";

const NAV_LINKS = [
  { href: "#overview", label: "Overview" },
  { href: "#incidents", label: "Incidents" },
  { href: "#investigations", label: "Investigations" },
  { href: "#approvals", label: "Approvals" },
  { href: "#tickets", label: "Tickets" },
  { href: "#architecture", label: "Architecture" },
] as const;

type NumericKpiKey =
  | "total_incidents"
  | "open_incidents"
  | "investigating_incidents"
  | "pending_approvals"
  | "completed_investigations"
  | "open_tickets";

const KPIS: Array<{
  label: string;
  key: NumericKpiKey;
  icon: ReactNode;
  tone?: "accent" | "warning" | "success";
}> = [
  {
    label: "Total incidents",
    key: "total_incidents",
    icon: <ClipboardList className="h-4 w-4" />,
  },
  {
    label: "Open",
    key: "open_incidents",
    icon: <AlertTriangle className="h-4 w-4" />,
    tone: "accent",
  },
  {
    label: "Investigating",
    key: "investigating_incidents",
    icon: <BrainCircuit className="h-4 w-4" />,
    tone: "accent",
  },
  {
    label: "Pending approvals",
    key: "pending_approvals",
    icon: <ShieldCheck className="h-4 w-4" />,
    tone: "warning",
  },
  {
    label: "Completed investigations",
    key: "completed_investigations",
    icon: <CheckCircle2 className="h-4 w-4" />,
    tone: "success",
  },
  {
    label: "Open tickets",
    key: "open_tickets",
    icon: <ClipboardList className="h-4 w-4" />,
  },
];

function matchesIncident(
  incident: ShowcaseIncident,
  query: string,
  severity: string,
  status: string,
): boolean {
  if (severity !== "all" && incident.severity !== severity) return false;
  if (status !== "all" && incident.status !== status) return false;
  const needle = query.trim().toLowerCase();
  if (!needle) return true;
  const haystack = [
    incident.incident_number,
    incident.title,
    incident.service_name ?? "",
    incident.severity,
    incident.status,
  ]
    .join(" ")
    .toLowerCase();
  return haystack.includes(needle);
}

function evidenceText(content: unknown): string {
  if (content == null) return "No content recorded for this fictional example.";
  return typeof content === "string" ? content : JSON.stringify(content);
}

function ShowcaseHeader() {
  return (
    <header className="sticky top-0 z-20 border-b border-border bg-background/95 backdrop-blur">
      <div className="mx-auto flex h-14 w-full max-w-7xl flex-wrap items-center gap-x-4 gap-y-2 px-4 py-2 sm:px-6">
        <a href="#overview" className="flex items-center gap-2">
          <span className="flex h-6 w-6 items-center justify-center rounded bg-accent-strong text-[11px] font-bold text-white">
            OP
          </span>
          <span className="text-sm font-semibold tracking-tight text-foreground">
            OpsPilot
          </span>
          <Badge>v1</Badge>
          <span className="rounded border border-[#54411b] bg-[#251f10] px-1.5 py-0.5 text-[11px] font-medium uppercase tracking-wide text-[#fcd34d]">
            Showcase
          </span>
        </a>

        <nav
          aria-label="Showcase sections"
          className="order-3 flex w-full items-center gap-3 overflow-x-auto whitespace-nowrap pb-1 text-xs text-muted md:order-none md:w-auto md:pb-0"
        >
          {NAV_LINKS.map((link) => (
            <a key={link.href} href={link.href} className="hover:text-foreground">
              {link.label}
            </a>
          ))}
        </nav>

        <div className="ml-auto flex items-center gap-2 text-[11px] text-muted">
          <span className="hidden sm:inline">Synthetic demo — no sign-in required</span>
          <a
            href={SHOWCASE_GITHUB_URL}
            target="_blank"
            rel="noreferrer"
            className="inline-flex items-center gap-1 hover:text-foreground"
            aria-label="OpsPilot source code on GitHub (opens in a new tab)"
          >
            GitHub
            <ArrowUpRight className="h-3.5 w-3.5" aria-hidden="true" />
          </a>
        </div>
      </div>
    </header>
  );
}

function WarningBanner() {
  return (
    <div
      role="note"
      className="rounded-md border border-[#54411b] bg-[#251f10] px-4 py-3"
    >
      <p className="text-sm font-semibold tracking-wide text-[#fcd34d]">{SHOWCASE_WARNING}</p>
      <p className="mt-1 text-xs text-[#fdba74]">
        This page shows fictional demonstration data served by a public, read-only
        showcase API. It needs no account, and nothing here can be created, changed,
        approved or rejected. All names, incidents and metrics are fictional examples.
      </p>
    </div>
  );
}

function LoadingPanel() {
  return (
    <section aria-label="Operations overview" className="space-y-5">
      <PageHeader
        title="Showcase operations overview"
        description="A read-only preview of the OpsPilot dashboard experience, loaded from the public showcase API."
      />
      <div
        role="status"
        className="flex items-center gap-2 rounded-md border border-border bg-surface px-4 py-3"
      >
        <Spinner label="Connecting to the showcase API…" />
      </div>
      <section
        aria-label="Key metrics"
        className="grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-6"
      >
        {KPIS.map((kpi) => (
          <KpiCard
            key={kpi.key}
            label={kpi.label}
            value={undefined}
            icon={kpi.icon}
            tone={kpi.tone}
            loading
          />
        ))}
      </section>
      <div className="grid gap-4 lg:grid-cols-3">
        {[0, 1, 2].map((index) => (
          <Card key={index}>
            <CardBody className="space-y-2">
              <Skeleton className="h-4 w-32" />
              <Skeleton className="h-24 w-full" />
            </CardBody>
          </Card>
        ))}
      </div>
    </section>
  );
}

function ConnectedPanel({ origin }: { origin: string }) {
  return (
    <div
      role="status"
      className="flex flex-wrap items-center gap-2 rounded-md border border-[#1c4633] bg-[#0e2419] px-4 py-2.5 text-xs text-[#86efac]"
    >
      <CheckCircle2 className="h-4 w-4" aria-hidden="true" />
      <span className="font-medium">Showcase API connected</span>
      <span className="text-[#a7d8bb]">
        Read-only synthetic data from{" "}
        <span className="font-mono">{origin || "the configured showcase API"}</span>
      </span>
    </div>
  );
}

/**
 * Public, unauthenticated showcase dashboard.
 *
 * This route intentionally lives outside the `(dashboard)` route group: no
 * `AuthProvider`, no `AppShell`, and no authenticated API calls. Every record
 * is retrieved from the public, read-only showcase API via
 * `@/lib/showcase/api`, which sends plain unauthenticated `GET` requests. The
 * only interactions are read-only search, filtering and expanding examples.
 */
export default function ShowcasePage() {
  const [query, setQuery] = useState("");
  const [severity, setSeverity] = useState("all");
  const [status, setStatus] = useState("all");
  const [snapshot, setSnapshot] = useState<ShowcaseSnapshot | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [configError, setConfigError] = useState(false);
  const [loading, setLoading] = useState(true);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    let active = true;
    // eslint-disable-next-line react-hooks/set-state-in-effect
    setLoading(true);
    setError(null);
    fetchShowcaseSnapshot(controller.signal)
      .then((data) => {
        if (!active) return;
        setSnapshot(data);
        setConfigError(false);
      })
      .catch((fetchError: unknown) => {
        if (!active || controller.signal.aborted) return;
        setSnapshot(null);
        setConfigError(isShowcaseConfigurationError(fetchError));
        setError(showcaseErrorMessage(fetchError));
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
      controller.abort();
    };
  }, [attempt]);

  const retry = useCallback(() => setAttempt((value) => value + 1), []);

  const filteredIncidents = useMemo(
    () =>
      (snapshot?.incidents ?? []).filter((incident) =>
        matchesIncident(incident, query, severity, status),
      ),
    [snapshot, query, severity, status],
  );

  const stats: ShowcaseDashboardStats | undefined = snapshot?.dashboard;

  return (
    <div className="min-h-screen bg-background">
      <ShowcaseHeader />

      <main className="mx-auto w-full max-w-7xl px-4 py-6 sm:px-6">
        <div className="space-y-5">
          <WarningBanner />

          {loading ? (
            <LoadingPanel />
          ) : error || !snapshot ? (
            <section aria-label="Showcase API error" className="space-y-5">
              <PageHeader
                title="Showcase operations overview"
                description="The public showcase dashboard could not load its demonstration data."
              />
              <Card>
                <ErrorState
                  message={
                    error ??
                    "The showcase API response was unavailable. No local demonstration data is shown in its place."
                  }
                  onRetry={configError ? undefined : retry}
                />
              </Card>
            </section>
          ) : (
            <>
              <ConnectedPanel origin={getShowcaseApiUrl()} />

              <section
                id="overview"
                aria-label="Operations overview"
                className="scroll-mt-24"
              >
                <PageHeader
                  title="Showcase operations overview"
                  description="A read-only preview of the OpsPilot dashboard experience, loaded live from the public showcase API with fictional demonstration data. Search and filters below work locally in your browser."
                />

                <section
                  aria-label="Key metrics"
                  className="mt-5 grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-6"
                >
                  {KPIS.map((kpi) => (
                    <KpiCard
                      key={kpi.key}
                      label={kpi.label}
                      value={stats?.[kpi.key]}
                      icon={kpi.icon}
                      tone={kpi.tone}
                    />
                  ))}
                </section>

                <div className="mt-4 grid gap-4 lg:grid-cols-3">
                  <Card>
                    <CardBody>
                      <BreakdownChart
                        title="Incidents by severity"
                        data={stats?.incidents_by_severity ?? []}
                      />
                    </CardBody>
                  </Card>
                  <Card>
                    <CardBody>
                      <BreakdownChart
                        title="Incidents by status"
                        data={stats?.incidents_by_status ?? []}
                      />
                    </CardBody>
                  </Card>
                  <Card>
                    <CardBody>
                      <BreakdownChart
                        title="Investigation outcomes"
                        data={stats?.investigations_by_workflow_status ?? []}
                        emptyLabel="No investigations have run yet"
                      />
                    </CardBody>
                  </Card>
                </div>
              </section>

              <section
                id="incidents"
                aria-label="Incident overview"
                className="scroll-mt-24"
              >
                <Card>
                  <CardHeader
                    title="Incident overview"
                    description="Fictional demonstration incidents served by the showcase API. Search and filtering run locally — this table is read-only."
                  />
                  <div className="grid gap-3 border-b border-border px-4 py-3 sm:grid-cols-3">
                    <Field label="Search fictional incidents" htmlFor="showcase-incident-search">
                      <Input
                        id="showcase-incident-search"
                        type="search"
                        value={query}
                        onChange={(event) => setQuery(event.target.value)}
                        placeholder="Search by number, title, service…"
                      />
                    </Field>
                    <Field label="Filter by severity" htmlFor="showcase-severity-filter">
                      <Select
                        id="showcase-severity-filter"
                        value={severity}
                        onChange={(event) => setSeverity(event.target.value)}
                      >
                        <option value="all">All severities</option>
                        {SHOWCASE_SEVERITIES.map((value) => (
                          <option key={value} value={value}>
                            {titleCase(value)}
                          </option>
                        ))}
                      </Select>
                    </Field>
                    <Field label="Filter by status" htmlFor="showcase-status-filter">
                      <Select
                        id="showcase-status-filter"
                        value={status}
                        onChange={(event) => setStatus(event.target.value)}
                      >
                        <option value="all">All statuses</option>
                        {SHOWCASE_INCIDENT_STATUSES.map((value) => (
                          <option key={value} value={value}>
                            {titleCase(value)}
                          </option>
                        ))}
                      </Select>
                    </Field>
                  </div>
                  <p aria-live="polite" className="px-4 pt-3 text-[11px] text-muted">
                    Showing {filteredIncidents.length} of {snapshot.incidents.length} fictional
                    incidents
                  </p>

                  {filteredIncidents.length === 0 ? (
                    <EmptyState
                      title="No incidents match these filters"
                      description="Adjust the search, severity, or status filters to see more fictional incidents."
                    />
                  ) : (
                    <>
                      <div className="hidden overflow-x-auto md:block">
                        <table className="w-full text-left text-xs">
                          <thead className="border-b border-border text-[11px] uppercase tracking-wide text-muted">
                            <tr>
                              <th scope="col" className="px-4 py-2 font-medium">
                                Incident
                              </th>
                              <th scope="col" className="px-4 py-2 font-medium">
                                Service
                              </th>
                              <th scope="col" className="px-4 py-2 font-medium">
                                Severity
                              </th>
                              <th scope="col" className="px-4 py-2 font-medium">
                                Status
                              </th>
                              <th scope="col" className="px-4 py-2 font-medium">
                                Created
                              </th>
                            </tr>
                          </thead>
                          <tbody className="divide-y divide-border">
                            {filteredIncidents.map((incident) => (
                              <tr key={incident.id} className="hover:bg-surface-raised/50">
                                <td className="max-w-[22rem] px-4 py-2.5">
                                  <span className="block font-medium text-foreground">
                                    {incident.title}
                                  </span>
                                  <span className="text-[11px] text-muted">
                                    {incident.incident_number}
                                  </span>
                                </td>
                                <td className="max-w-[10rem] truncate px-4 py-2.5 text-muted">
                                  {incident.service_name ?? "—"}
                                </td>
                                <td className="px-4 py-2.5">
                                  <SeverityBadge severity={incident.severity} />
                                </td>
                                <td className="px-4 py-2.5">
                                  <IncidentStatusBadge status={incident.status} />
                                </td>
                                <td className="whitespace-nowrap px-4 py-2.5 text-muted">
                                  {formatDateTime(incident.created_at)}
                                </td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>

                      <ul className="divide-y divide-border md:hidden">
                        {filteredIncidents.map((incident) => (
                          <li key={incident.id} className="px-4 py-3">
                            <div className="flex items-start justify-between gap-2">
                              <span className="text-xs font-medium text-foreground">
                                {incident.title}
                              </span>
                              <SeverityBadge severity={incident.severity} />
                            </div>
                            <p className="mt-1 text-[11px] text-muted">
                              {incident.incident_number} ·{" "}
                              {incident.service_name ?? "No service"}{" "}
                              · {formatDateTime(incident.created_at)}
                            </p>
                            <div className="mt-1.5">
                              <IncidentStatusBadge status={incident.status} />
                            </div>
                          </li>
                        ))}
                      </ul>
                    </>
                  )}
                </Card>
              </section>

              <section
                id="investigations"
                aria-label="Investigation examples"
                className="scroll-mt-24"
              >
                <div className="grid gap-4 xl:grid-cols-2">
                  {snapshot.investigations.map((item) => (
                    <Card key={item.investigation.id}>
                      <CardHeader
                        title={item.investigation.investigation_number}
                        description={`${item.incidentNumber} · Started ${formatDateTime(item.investigation.started_at)}`}
                        action={
                          <WorkflowStatusBadge
                            status={
                              item.investigation.workflow_status ?? item.investigation.status
                            }
                          />
                        }
                      />
                      <CardBody className="space-y-3">
                        <p className="text-xs leading-relaxed text-foreground">
                          {item.investigation.summary ?? "No summary recorded."}
                        </p>
                        <div>
                          <h3 className="text-[11px] font-semibold uppercase tracking-wide text-muted">
                            Findings
                          </h3>
                          <ul className="mt-1.5 list-disc space-y-1 pl-4 text-xs leading-relaxed text-muted">
                            {item.findings.map((finding) => (
                              <li key={finding}>{finding}</li>
                            ))}
                          </ul>
                        </div>
                        <div>
                          <h3 className="text-[11px] font-semibold uppercase tracking-wide text-muted">
                            Recommendation
                          </h3>
                          <p className="mt-1 text-xs leading-relaxed text-muted">
                            {item.recommendation}
                          </p>
                        </div>
                        <details className="rounded border border-border bg-background/40 px-3 py-2">
                          <summary className="cursor-pointer text-xs font-medium text-accent">
                            View sample evidence ({item.evidence.length} fictional examples)
                          </summary>
                          <ul className="mt-2 space-y-2">
                            {item.evidence.map((evidence) => (
                              <li key={evidence.id} className="text-xs">
                                <span className="font-medium text-foreground">
                                  {evidence.evidence_type}
                                </span>
                                {evidence.source ? (
                                  <span className="text-muted"> · {evidence.source}</span>
                                ) : null}
                                <span className="mt-0.5 block text-muted">
                                  {evidenceText(evidence.content)}
                                </span>
                              </li>
                            ))}
                          </ul>
                        </details>
                      </CardBody>
                    </Card>
                  ))}
                </div>
              </section>

              <section
                id="approvals"
                aria-label="Approval workflow examples"
                className="scroll-mt-24"
              >
                <Card>
                  <CardHeader
                    title="Approval workflow examples"
                    description="Fictional examples only — these are not real approvals, and no decision can be made from this page."
                  />
                  <ul className="divide-y divide-border">
                    {snapshot.approvals.map((item) => (
                      <li key={item.approval.id} className="space-y-1.5 px-4 py-3">
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="text-xs font-medium text-foreground">
                            {item.incidentNumber} · {item.investigationNumber}
                          </span>
                          <ApprovalStatusBadge status={item.approval.status} />
                          <span className="text-[11px] text-muted">
                            Requested {formatDateTime(item.approval.requested_at)}
                          </span>
                        </div>
                        <p className="text-xs text-foreground">{item.recommendedAction}</p>
                        <p className="text-xs leading-relaxed text-muted">{item.rationale}</p>
                        {item.approval.decision_reason ? (
                          <p className="text-[11px] text-muted">
                            {item.approval.decision_reason}
                          </p>
                        ) : (
                          <p className="text-[11px] text-muted">
                            Example only: in the real product a human would approve or reject
                            here before the workflow resumes. That action is disabled in the
                            showcase.
                          </p>
                        )}
                      </li>
                    ))}
                  </ul>
                </Card>
              </section>

              <section
                id="tickets"
                aria-label="Support ticket examples"
                className="scroll-mt-24"
              >
                <Card>
                  <CardHeader
                    title="Support tickets"
                    description="Fictional demonstration tickets linked to the sample incidents above."
                  />
                  <div className="hidden overflow-x-auto md:block">
                    <table className="w-full text-left text-xs">
                      <thead className="border-b border-border text-[11px] uppercase tracking-wide text-muted">
                        <tr>
                          <th scope="col" className="px-4 py-2 font-medium">
                            Ticket
                          </th>
                          <th scope="col" className="px-4 py-2 font-medium">
                            Priority
                          </th>
                          <th scope="col" className="px-4 py-2 font-medium">
                            Status
                          </th>
                          <th scope="col" className="px-4 py-2 font-medium">
                            Assigned team
                          </th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-border">
                        {snapshot.tickets.map((ticket) => (
                          <tr key={ticket.id} className="hover:bg-surface-raised/50">
                            <td className="max-w-[22rem] px-4 py-2.5">
                              <span className="block font-medium text-foreground">
                                {ticket.title}
                              </span>
                              <span className="text-[11px] text-muted">
                                {ticket.ticket_number}
                              </span>
                            </td>
                            <td className="px-4 py-2.5">
                              <PriorityBadge priority={ticket.priority} />
                            </td>
                            <td className="px-4 py-2.5">
                              <TicketStatusBadge status={ticket.status} />
                            </td>
                            <td className="px-4 py-2.5 text-muted">
                              {ticket.assignedTeam ?? "—"}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                  <ul className="divide-y divide-border md:hidden">
                    {snapshot.tickets.map((ticket) => (
                      <li key={ticket.id} className="px-4 py-3">
                        <div className="flex items-start justify-between gap-2">
                          <span className="text-xs font-medium text-foreground">
                            {ticket.title}
                          </span>
                          <PriorityBadge priority={ticket.priority} />
                        </div>
                        <p className="mt-1 text-[11px] text-muted">
                          {ticket.ticket_number} · {ticket.assignedTeam ?? "—"}
                        </p>
                        <div className="mt-1.5">
                          <TicketStatusBadge status={ticket.status} />
                        </div>
                      </li>
                    ))}
                  </ul>
                </Card>
              </section>

              <section
                id="architecture"
                aria-label="Architecture summary"
                className="scroll-mt-24"
              >
                <Card>
                  <CardHeader
                    title="Architecture summary"
                    description="How the real OpsPilot system is built — and what this public showcase does and does not execute."
                  />
                  <CardBody className="space-y-4">
                    <p className="text-xs leading-relaxed text-muted">
                      The real OpsPilot runs a FastAPI backend with LangGraph investigation
                      workflows over SQLite and ChromaDB, using hybrid BM25 + semantic
                      retrieval to ground RAG reports, with human-in-the-loop approvals before
                      any recommended action is applied. This showcase page executes none of
                      those workflows: it only reads synthetic records from a standalone,
                      read-only showcase API — no AI provider, no retrieval and no write
                      actions are involved.
                    </p>
                    <ul className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
                      {snapshot.architecture.map((item) => (
                        <li
                          key={item.name}
                          className="rounded border border-border bg-background/40 px-3 py-2.5"
                        >
                          <p className="text-xs font-semibold text-foreground">{item.name}</p>
                          <p className="mt-1 text-[11px] leading-relaxed text-muted">
                            {item.detail}
                          </p>
                        </li>
                      ))}
                    </ul>
                  </CardBody>
                </Card>
              </section>
            </>
          )}

          <footer className="flex flex-wrap items-center justify-between gap-2 pb-2 text-[11px] text-muted">
            <p>
              OpsPilot showcase — incident operations with AI investigations that require
              human approval. Demonstration data only.
            </p>
            <a
              href={SHOWCASE_GITHUB_URL}
              target="_blank"
              rel="noreferrer"
              className="inline-flex items-center gap-1 hover:text-foreground"
            >
              View the source on GitHub
              <ArrowUpRight className="h-3.5 w-3.5" aria-hidden="true" />
            </a>
          </footer>
        </div>
      </main>
    </div>
  );
}
