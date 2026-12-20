const dateTimeFormatter = new Intl.DateTimeFormat(undefined, {
  year: "numeric",
  month: "short",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
});

export function formatDateTime(value: string | null | undefined): string {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return dateTimeFormatter.format(date);
}

export function formatTimeOnly(value: string | null | undefined): string {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return new Intl.DateTimeFormat(undefined, {
    hour: "2-digit",
    minute: "2-digit",
  }).format(date);
}

export function shortId(value: string | null | undefined): string {
  if (!value) return "—";
  return value.length > 12 ? `${value.slice(0, 8)}…` : value;
}

export function titleCase(value: string | null | undefined): string {
  if (!value) return "—";
  return value.replace(/_/g, " ").replace(/\b\w/g, (char) => char.toUpperCase());
}

const NEUTRAL_INCIDENT_CATEGORY = "API Availability / HTTP 503";

export function formatIncidentCategory(value: string | null | undefined): string {
  if (!value) return "—";
  if (value === NEUTRAL_INCIDENT_CATEGORY) return NEUTRAL_INCIDENT_CATEGORY;
  if (value === "insufficient_evidence") return "Insufficient evidence";
  return titleCase(value);
}

export function formatComponents(components: string[] | null | undefined): string {
  if (!components?.length) return "—";
  const cleaned = components.map((component) => component.trim()).filter(Boolean);
  return cleaned.length > 0 ? cleaned.join(", ") : "—";
}

export function normalizeSeverity(value: string | null | undefined): string | null {
  if (!value) return null;
  return value.trim().toLowerCase();
}
