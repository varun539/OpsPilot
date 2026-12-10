import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import ShowcasePage from "./page";
import { showcaseStats } from "@/lib/showcase/data";

function kpiTextContent(label: string): string {
  const metrics = screen.getByLabelText("Key metrics");
  const labelElement = within(metrics).getByText(label);
  const card = labelElement.closest("div.rounded-lg");
  return card?.textContent ?? "";
}

describe("ShowcasePage", () => {
  it("renders publicly without authentication or API calls", () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch");

    render(<ShowcasePage />);

    expect(screen.getAllByText(/OpsPilot/).length).toBeGreaterThan(0);
    expect(screen.queryByText(/sign in/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/loading/i)).not.toBeInTheDocument();
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it("shows the synthetic read-only warning", () => {
    render(<ShowcasePage />);

    expect(
      screen.getByText("SHOWCASE ENVIRONMENT — SYNTHETIC DATA — READ ONLY"),
    ).toBeInTheDocument();
  });

  it("renders the correct synthetic KPI values", () => {
    render(<ShowcasePage />);

    expect(kpiTextContent("Total incidents")).toContain(
      String(showcaseStats.total_incidents),
    );
    expect(kpiTextContent("Open")).toContain(String(showcaseStats.open_incidents));
    expect(kpiTextContent("Investigating")).toContain(
      String(showcaseStats.investigating_incidents),
    );
    expect(kpiTextContent("Pending approvals")).toContain(
      String(showcaseStats.pending_approvals),
    );
    expect(kpiTextContent("Completed investigations")).toContain(
      String(showcaseStats.completed_investigations),
    );
    expect(kpiTextContent("Open tickets")).toContain(
      String(showcaseStats.open_tickets),
    );

    // Fixture-derived expectations, independent of the implementation.
    expect(showcaseStats.total_incidents).toBe(8);
    expect(showcaseStats.open_incidents).toBe(2);
    expect(showcaseStats.investigating_incidents).toBe(2);
    expect(showcaseStats.pending_approvals).toBe(2);
    expect(showcaseStats.completed_investigations).toBe(1);
    expect(showcaseStats.open_tickets).toBe(3);
  });

  it("renders synthetic incidents, investigations, approvals and tickets", () => {
    render(<ShowcasePage />);

    expect(
      screen.getAllByText("Intermittent 502s from the public edge gateway").length,
    ).toBeGreaterThan(0);
    expect(screen.getAllByText("INC-DEMO-1044").length).toBeGreaterThan(0);
    expect(screen.getByText("INV-DEMO-2101")).toBeInTheDocument();
    expect(screen.getByText("INV-DEMO-2103")).toBeInTheDocument();
    expect(screen.getAllByText("SUP-DEMO-501").length).toBeGreaterThan(0);
    expect(screen.getAllByText("Platform Support").length).toBeGreaterThan(0);
    expect(
      screen.getByText(/Fictional examples only — these are not real approvals/),
    ).toBeInTheDocument();
    expect(screen.getByText(/Hybrid retrieval \(BM25 \+ semantic search\)/)).toBeInTheDocument();
  });

  it("searches fictional incidents locally", async () => {
    const user = userEvent.setup();
    render(<ShowcasePage />);

    const search = screen.getByLabelText("Search fictional incidents");
    await user.type(search, "edge gateway");

    expect(
      screen.getAllByText("Intermittent 502s from the public edge gateway").length,
    ).toBeGreaterThan(0);
    expect(
      screen.queryByText("Checkout API elevated p95 latency after cache warm-up"),
    ).not.toBeInTheDocument();
  });

  it("filters incidents by severity", async () => {
    const user = userEvent.setup();
    render(<ShowcasePage />);

    const severityFilter = screen.getByLabelText("Filter by severity");
    await user.selectOptions(severityFilter, "critical");

    expect(screen.getAllByText("INC-DEMO-1044").length).toBeGreaterThan(0);
    expect(screen.queryByText("INC-DEMO-1042")).not.toBeInTheDocument();
    expect(screen.queryByText("INC-DEMO-1047")).not.toBeInTheDocument();
  });

  it("filters incidents by status", async () => {
    const user = userEvent.setup();
    render(<ShowcasePage />);

    const statusFilter = screen.getByLabelText("Filter by status");
    await user.selectOptions(statusFilter, "resolved");

    expect(screen.getAllByText("INC-DEMO-1047").length).toBeGreaterThan(0);
    expect(screen.getAllByText("INC-DEMO-1046").length).toBeGreaterThan(0);
    expect(screen.queryByText("INC-DEMO-1044")).not.toBeInTheDocument();
  });

  it("shows an empty state when filters match nothing", async () => {
    const user = userEvent.setup();
    render(<ShowcasePage />);

    await user.type(
      screen.getByLabelText("Search fictional incidents"),
      "no-such-fictional-incident",
    );

    expect(screen.getByText("No incidents match these filters")).toBeInTheDocument();
  });

  it("exposes no mutation actions", () => {
    render(<ShowcasePage />);

    const mutationName = /approve|reject|create|delete|new incident|sign in/i;
    expect(screen.queryByRole("button", { name: mutationName })).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: mutationName })).not.toBeInTheDocument();
    // Incident rows must not link into the protected dashboard.
    expect(
      screen.queryByRole("link", { name: /INC-DEMO-1044/ }),
    ).not.toBeInTheDocument();
  });
});
