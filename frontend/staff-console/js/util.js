// Shared helpers for the GEPER staff console. Pure functions, no DOM.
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

// Dates come back as ISO strings in UTC. Show them in the viewer's own zone,
// with the zone named, so a sign-off time is never ambiguous.
export function fmtDateTime(iso, locale) {
  if (!iso) return "Not recorded";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "Not recorded";
  return d.toLocaleString(locale || undefined, {
    year: "numeric", month: "short", day: "2-digit",
    hour: "2-digit", minute: "2-digit", timeZoneName: "short",
  });
}

export function fmtDate(iso, locale) {
  if (!iso) return "Not recorded";
  const d = new Date(iso.length === 10 ? `${iso}T00:00:00Z` : iso);
  if (Number.isNaN(d.getTime())) return "Not recorded";
  return d.toLocaleDateString(locale || undefined, { year: "numeric", month: "short", day: "2-digit", timeZone: "UTC" });
}

export const REPORT_STATE_LABELS = Object.freeze({
  draft: "Draft",
  under_review: "Awaiting approval",
  returned: "Returned for changes",
  approved: "Approved, not released",
  released: "Released",
});

export const ORDER_STATE_LABELS = Object.freeze({
  draft: "Draft",
  placed: "Placed",
  sample_awaited: "Sample awaited",
  in_progress: "In progress",
  reported: "Reported",
  closed: "Closed",
  cancelled: "Cancelled",
});

export const QC_LABELS = Object.freeze({ pending: "QC pending", passed: "QC passed", failed: "QC failed" });

export const SEX_LABELS = Object.freeze({ M: "Male", F: "Female", O: "Other", U: "Unknown" });

export function label(map, value) {
  if (value === null || value === undefined || value === "") return "Not recorded";
  return Object.prototype.hasOwnProperty.call(map, value) ? map[value] : String(value);
}

// Every report surface that is not yet released carries the draft mark (spec §25.2).
export function isDraftState(state) {
  return state !== "released";
}

// Turn a form-ish object into a query string, skipping empty values.
export function qs(params) {
  const parts = [];
  for (const [k, v] of Object.entries(params || {})) {
    if (v === undefined || v === null || v === "") continue;
    const values = Array.isArray(v) ? v : [v];
    for (const one of values) parts.push(`${encodeURIComponent(k)}=${encodeURIComponent(String(one))}`);
  }
  return parts.length ? `?${parts.join("&")}` : "";
}
