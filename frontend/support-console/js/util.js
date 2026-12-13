// Shared helpers for the GEPER support console. Pure functions, no DOM.
// Every string that came from the API goes through esc() before it is put in HTML.

export function esc(value) {
  if (value === null || value === undefined) return "";
  return String(value)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

// Dates come back as ISO strings in UTC. Show them in the viewer's zone, with the zone named.
export function fmtDateTime(iso, locale) {
  if (!iso) return "Not recorded";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "Not recorded";
  return d.toLocaleString(locale || undefined, {
    year: "numeric", month: "short", day: "2-digit",
    hour: "2-digit", minute: "2-digit", timeZoneName: "short",
  });
}

export const STATUS_LABELS = Object.freeze({
  open: "Open",
  in_progress: "In progress",
  waiting_on_hospital: "Waiting on the hospital",
  resolved: "Resolved",
  closed: "Closed",
});

export const STATUS_TONES = Object.freeze({
  open: "warn",
  in_progress: "neutral",
  waiting_on_hospital: "muted",
  resolved: "ok",
  closed: "muted",
});

export const CATEGORY_LABELS = Object.freeze({
  sign_in_or_access: "Sign-in or access",
  reports: "Reports",
  lab_or_samples: "Lab or samples",
  analysis: "Analysis",
  integration: "Integration",
  performance: "Performance",
  other: "Other",
});

export const PRIORITY_LABELS = Object.freeze({ low: "Low", normal: "Normal", high: "High", urgent: "Urgent" });
export const PRIORITY_TONES = Object.freeze({ low: "muted", normal: "neutral", high: "warn", urgent: "danger" });
export const PRIORITY_RANK = Object.freeze({ urgent: 0, high: 1, normal: 2, low: 3 });

export const STATUSES = Object.freeze(Object.keys(STATUS_LABELS));

export function label(map, value) {
  if (value === null || value === undefined || value === "") return "Not recorded";
  return Object.prototype.hasOwnProperty.call(map, value) ? map[value] : String(value);
}

// Turn an object into a query string, skipping empty values.
export function qs(params) {
  const parts = [];
  for (const [k, v] of Object.entries(params || {})) {
    if (v === undefined || v === null || v === "") continue;
    parts.push(`${encodeURIComponent(k)}=${encodeURIComponent(String(v))}`);
  }
  return parts.length ? `?${parts.join("&")}` : "";
}

export function fmtBytes(n) {
  const b = Number(n);
  if (!Number.isFinite(b) || b < 0) return "";
  if (b < 1024) return `${b} bytes`;
  if (b < 1024 * 1024) return `${(b / 1024).toFixed(1)} KB`;
  return `${(b / (1024 * 1024)).toFixed(1)} MB`;
}
