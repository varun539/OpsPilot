"use client";

import { useMemo, useState } from "react";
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
import { EmptyState } from "@/components/ui/feedback";
import { Field, Input, Select } from "@/components/ui/field";
import {
  SHOWCASE_GITHUB_URL,
  SHOWCASE_INCIDENT_STATUSES,
  SHOWCASE_SEVERITIES,
  showcaseApprovals,
  showcaseArchitecture,
  showcaseIncidents,
  showcaseInvestigations,
  showcaseStats,
  showcaseTickets,
} from "@/lib/showcase/data";
import { formatDateTime, titleCase } from "@/lib/format";
import type { Incident } from "@/lib/api/types";

const NAV_LINKS = [
  { href: "#overview", label: "Overview" },
  { href: "#incidents", label: "Incidents" },
  { href: "#investigations", label: "Investigations" },
  { href: "#approvals", label: "Approvals" },
  { href: "#tickets", label: "Tickets" },
  { href: "#architecture", label: "Architecture" },
] as const;

function matchesIncident(
  incident: Incident,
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

/**
 * Public, unauthenticated showcase dashboard.
 *
 * This route intentionally lives outside the `(dashboard)` route group: no
 * `AuthProvider`, no `AppShell`, and no authenticated API calls. Every record
 * comes from the local synthetic fixtures in `@/lib/showcase/data`, and the
 * only interactions are read-only search, filtering and expanding examples.
 */
export default function ShowcasePage() {
  const [query, setQuery] = useState("");
  const [severity, setSeverity] = useState("all");
  const [status, setStatus] = useState("all");

  const filteredIncidents = useMemo(
    () =>
      showcaseIncidents.filter((incident) =>
        matchesIncident(incident, query, severity, status),
      ),
    [query, severity, status],
  );

  return (
    <div className="min-h-screen bg-background">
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
              <a
                key={link.href}
                href={link.href}
                className="hover:text-foreground"
              >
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

      <main className="mx-auto w-full max-w-7xl px-4 py-6 sm:px-6">
        <div className="space-y-5">
          <div
            role="note"
            className="rounded-md border border-[#54411b] bg-[#251f10] px-4 py-3"
          >
            <p className="text-sm font-semibold tracking-wide text-[#fcd34d]">
              SHOWCASE ENVIRONMENT — SYNTHETIC DATA — READ ONLY
            </p>
            <p className="mt-1 text-xs text-[#fdba74]">
              This page is a static demonstration. It is not connected to a live
              backend, it needs no account, and nothing here can be created,
              changed, approved or rejected. All names, incidents and metrics
              are fictional examples.
            </p>
          </div>

          <section id="overview" aria-label="Operations overview" className="scroll-mt-24">
            <PageHeader
              title="Showcase operations overview"
              description="A read-only preview of the OpsPilot dashboard experience, rendered entirely from fictional demonstration data. Search and filters below work locally in your browser."
            />

            <section
              aria-label="Key metrics"
              className="mt-5 grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-6"
            >
              <KpiCard
                label="Total incidents"
                value={showcaseStats.total_incidents}
                icon={<ClipboardList className="h-4 w-4" />}
              />
              <KpiCard
                label="Open"
                value={showcaseStats.open_incidents}
                icon={<AlertTriangle className="h-4 w-4" />}
                tone="accent"
              />
              <KpiCard
                label="Investigating"
                value={showcaseStats.investigating_incidents}
                icon={<BrainCircuit className="h-4 w-4" />}
                tone="accent"
              />
              <KpiCard
                label="Pending approvals"
                value={showcaseStats.pending_approvals}
                icon={<ShieldCheck className="h-4 w-4" />}
                tone="warning"
              />
              <KpiCard
                label="Completed investigations"
                value={showcaseStats.completed_investigations}
                icon={<CheckCircle2 className="h-4 w-4" />}
                tone="success"
              />
              <KpiCard
                label="Open tickets"
                value={showcaseStats.open_tickets}
                icon={<ClipboardList className="h-4 w-4" />}
              />
            </section>

            <div className="mt-4 grid gap-4 lg:grid-cols-3">
              <Card>
                <CardBody>
                  <BreakdownChart
                    title="Incidents by severity"
                    data={showcaseStats.incidents_by_severity}
                  />
                </CardBody>
              </Card>
              <Card>
                <CardBody>
                  <BreakdownChart
                    title="Incidents by status"
                    data={showcaseStats.incidents_by_status}
                  />
                </CardBody>
              </Card>
              <Card>
                <CardBody>
                  <BreakdownChart
                    title="Investigation outcomes"
                    data={showcaseStats.investigations_by_workflow_status}
                    emptyLabel="No investigations have run yet"
                  />
                </CardBody>
              </Card>
            </div>
          </section>

          <section id="incidents" aria-label="Incident overview" className="scroll-mt-24">
            <Card>
              <CardHeader
                title="Incident overview"
                description="Fictional demonstration incidents. Search and filtering run locally — this table is read-only."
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
                Showing {filteredIncidents.length} of {showcaseIncidents.length} fictional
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
                          {incident.incident_number} · {incident.service_name ?? "No service"}{" "}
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
              {showcaseInvestigations.map((item) => (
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

          <section id="approvals" aria-label="Approval workflow examples" className="scroll-mt-24">
            <Card>
              <CardHeader
                title="Approval workflow examples"
                description="Fictional examples only — these are not real approvals, and no decision can be made from this page."
              />
              <ul className="divide-y divide-border">
                {showcaseApprovals.map((item) => (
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

          <section id="tickets" aria-label="Support ticket examples" className="scroll-mt-24">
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
                    {showcaseTickets.map((ticket) => (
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
                        <td className="px-4 py-2.5 text-muted">{ticket.assignedTeam}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              <ul className="divide-y divide-border md:hidden">
                {showcaseTickets.map((ticket) => (
                  <li key={ticket.id} className="px-4 py-3">
                    <div className="flex items-start justify-between gap-2">
                      <span className="text-xs font-medium text-foreground">
                        {ticket.title}
                      </span>
                      <PriorityBadge priority={ticket.priority} />
                    </div>
                    <p className="mt-1 text-[11px] text-muted">
                      {ticket.ticket_number} · {ticket.assignedTeam}
                    </p>
                    <div className="mt-1.5">
                      <TicketStatusBadge status={ticket.status} />
                    </div>
                  </li>
                ))}
              </ul>
            </Card>
          </section>

          <section id="architecture" aria-label="Architecture summary" className="scroll-mt-24">
            <Card>
              <CardHeader
                title="Architecture summary"
                description="How the real OpsPilot system is built — and what this static page does and does not execute."
              />
              <CardBody className="space-y-4">
                <p className="text-xs leading-relaxed text-muted">
                  The real OpsPilot runs a FastAPI backend with LangGraph investigation
                  workflows over SQLite and ChromaDB, using hybrid BM25 + semantic
                  retrieval to ground RAG reports, with human-in-the-loop approvals before
                  any recommended action is applied. This showcase page executes none of
                  that: there is no API call, no AI provider and no retrieval behind it —
                  every record above is a local fictional fixture chosen to mirror the
                  real dashboard shapes.
                </p>
                <ul className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
                  {showcaseArchitecture.map((item) => (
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
