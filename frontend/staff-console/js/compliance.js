// Audit and compliance, retractions and procedure documents.
// Pure `...Html()` renderers plus thin loaders in register(ctx). Hiding an area here is about clarity only:
// the server checks every read and every write again.
// The console RECORDS what people did elsewhere (a regulator filing, a notice sent). It files and sends nothing.
import { esc, fmtDateTime, qs } from "./util.js";
import { page, section, table, dl, field, form, notice, badge, empty, idLink, link } from "./ui.js";
import { can, roleSet } from "./access.js";

// ---------- Allowed values (from clinical/data_access.py) ----------

export const DPR_KINDS = ["grievance", "access", "correction", "erasure", "consent_withdrawal", "nomination", "other", "order_cancellation"];
// order_cancellation is recorded only by the patient's own portal act, never by staff.
export const DPR_STAFF_KINDS = DPR_KINDS.filter((k) => k !== "order_cancellation");
export const DPR_EVENTS = ["acknowledged", "resolved", "rejected"];
export const DPR_KIND_LABELS = Object.freeze({
  grievance: "Grievance", access: "Access to data", correction: "Correction", erasure: "Erasure",
  consent_withdrawal: "Consent withdrawal", nomination: "Nomination", other: "Other", order_cancellation: "Order cancellation",
});
export const BREACH_REGIMES = ["cert_in", "dpdp_board_initial", "dpdp_board_detailed", "dpdp_principal_notice"];
export const REGIME_LABELS = Object.freeze({
  cert_in: "CERT-In report",
  dpdp_board_initial: "Data Protection Board, initial intimation",
  dpdp_board_detailed: "Data Protection Board, detailed report",
  dpdp_principal_notice: "Notice to affected people",
});
export const REGIME_FIELDS = Object.freeze({
  cert_in: ["incident_type", "description", "contact"],
  dpdp_board_initial: ["description", "nature", "extent", "timing", "location", "likely_impact"],
  dpdp_board_detailed: ["updated_description", "events_and_reasons", "mitigation", "findings_on_cause", "remedies_against_recurrence", "report_of_intimations_to_principals"],
  dpdp_principal_notice: ["description", "consequences", "mitigation", "safety_measures", "contact"],
});
export const BREACH_CATEGORIES = [
  "unauthorised_access", "credential_compromise", "data_exfiltration", "malware_or_ransomware", "denial_of_service",
  "web_application_compromise", "insider_misuse", "lost_or_stolen_device", "third_party_or_supplier_incident", "other",
];
export const DELIVERY_OUTCOMES = [["delivered", "Delivered"], ["could_not_deliver", "Could not be delivered"]];
export const REVIEW_OUTCOMES = [["confirmed", "Confirmed"], ["confirmed_with_follow_up", "Confirmed, with follow-up"], ["not_confirmed", "Not confirmed"]];
export const NOTIFICATION_NEXT = Object.freeze({
  owed: ["delivered", "Record that it was delivered"],
  delivered: ["acknowledged", "Record that receipt was acknowledged"],
  acknowledged: ["completed", "Record that it was completed"],
});
export const RETRACTED_KINDS = [["full-pdf", "Full report (PDF)"], ["short-pdf", "Short report (PDF)"], ["results-json", "Results (JSON)"]];
export const DOC_STATUSES = [["", "Any status"], ["draft", "Draft"], ["approved", "Approved"], ["retired", "Retired"]];

const words = (s) => String(s === null || s === undefined ? "" : s).replace(/_/g, " ");
const when = (iso) => esc(fmtDateTime(iso));
const yesNo = [["", "All"], ["true", "Yes"]];

// Codes whose own wording is unclear to a reader. Everything else keeps the server's sentence.
export const CODE = Object.freeze({
  legal_hold_state: "This hold is not in a state for that step. A release is reviewed only after someone asks for it, and by a different Legal and Privacy person.",
  data_principal_request_state: "This request is already closed, or that step was already recorded.",
  final_artifact_store_unavailable: "Report storage is not available right now, so nothing was changed. Try again shortly.",
  final_report_integrity_failure: "The stored report no longer matches its recorded hash. Tell an administrator.",
  embedding_refused: "The server needs an embedding made on GEPER Labs' own servers for each section. This console can't make them, so upload through the knowledge ingest tool.",
  chunks_refused: "A document has between 1 and 200 sections, each with text.",
  chunk_text_refused: "Each section's text must be at most 4000 characters. Split the longest section.",
  language_refused: "The language must be English or Hindi.",
  status_refused: "Pick draft, approved or retired.",
});

// ---------- Small pure helpers ----------

export function newKey() {
  const c = globalThis.crypto;
  if (c && typeof c.randomUUID === "function") return c.randomUUID();
  return `k-${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

export function hidden(name, value) {
  return `<input type="hidden" name="${esc(name)}" value="${esc(value)}">`;
}

// A datetime-local value is the viewer's wall clock; the API wants a time with its zone.
export function toAwareIso(local) {
  if (!local) return null;
  const d = new Date(local);
  if (Number.isNaN(d.getTime())) return undefined;
  return d.toISOString();
}

export function compactJson(value) {
  if (value === undefined || value === null) return "";
  try { return JSON.stringify(value); } catch { return String(value); }
}

// Paste text, split it into sections at blank lines. A line "## Heading" names the sections after it.
export function splitChunks(text) {
  const blocks = String(text || "").replace(/\r\n?/g, "\n").split(/\n\s*\n/).map((b) => b.trim()).filter(Boolean);
  const chunks = [];
  let heading = null;
  for (const b of blocks) {
    const lines = b.split("\n");
    const m = /^##\s+(.+)$/.exec(lines[0].trim());
    if (m) {
      heading = m[1].trim();
      lines.shift();
    }
    const body = lines.join("\n").trim();
    if (!body) continue;
    chunks.push({ heading, text: body });
  }
  return chunks;
}

// "field: text" one per line, for a regulator report's content.
export function parseContent(text) {
  const out = {};
  for (const raw of String(text || "").split(/\r?\n/)) {
    const line = raw.trim();
    if (!line) continue;
    const i = line.indexOf(":");
    if (i < 1) throw new Error(`Write each line as field: text. This line has no field name: ${line.slice(0, 40)}`);
    const k = line.slice(0, i).trim();
    const v = line.slice(i + 1).trim();
    out[k] = out[k] ? `${out[k]}\n${v}` : v;
  }
  return out;
}

// "patient id, confirmed" one per line.
export function parseAffected(text) {
  const out = [];
  for (const raw of String(text || "").split(/\r?\n/)) {
    const line = raw.trim();
    if (!line) continue;
    const [pid, basis = "confirmed"] = line.split(/[\s,]+/);
    if (!["confirmed", "possible"].includes(basis)) throw new Error(`Each line is a patient id and confirmed or possible. Check: ${line.slice(0, 60)}`);
    out.push({ patient_id: pid, basis });
  }
  return out;
}

export function splitList(text) {
  return String(text || "").split(/[\n,]+/).map((s) => s.trim()).filter(Boolean);
}

// ---------- Who sees what ----------

export const AUDIT_AREAS = Object.freeze([
  { id: "log", label: "Audit log", roles: ["auditor"], text: "Every recorded action in your hospital, filtered and paged." },
  { id: "holds", label: "Legal holds", roles: ["legal_and_privacy"], text: "Holds that keep a report's signed files from being deleted." },
  { id: "requests", label: "Data principal requests", roles: ["legal_and_privacy", "administrator"], text: "Requests from patients about their data, with due dates." },
  { id: "breaches", label: "Breach incidents", roles: ["legal_and_privacy"], text: "Incidents, their reporting clocks and what has been recorded." },
  { id: "reconciliation", label: "Final report reconciliation", roles: ["auditor", "administrator"], text: "A read-back check of stored signed reports, and audit copies of retracted ones." },
]);

export function auditAreas(me) {
  const roles = roleSet(me);
  return AUDIT_AREAS.filter((a) => a.roles.some((r) => roles.has(r)));
}

const hasRole = (me, r) => roleSet(me).has(r);
const isLegal = (me) => hasRole(me, "legal_and_privacy");
const isApprover = (me) => can(me, "report.approve") || hasRole(me, "approver");

// ---------- Audit and compliance: landing ----------

export function auditHtml(me) {
  const areas = auditAreas(me);
  const body = areas.length
    ? `<ul class="results">${areas.map((a) => `<li><h3>${link(`#/audit/${a.id}`, a.label)}</h3><p>${esc(a.text)}</p></li>`).join("")}</ul>`
    : empty("Your role has no audit or compliance areas.");
  return page("Audit and compliance", body, { lede: "The server checks your role again for every read and every change." });
}

// ---------- Audit log ----------

export const AUDIT_DEFAULT_LIMIT = 100;

export function auditLogHtml(rows, query = {}, { error = "" } = {}) {
  const q = query || {};
  const filter = `<form data-form="audit-log-filter" class="inline-form" novalidate>${
    field("action", "Action", { value: q.action, hint: "For example login_succeeded." }) +
    field("user_id", "User id", { value: q.user_id }) +
    field("since", "From", { value: q.since, hint: "Date and time with zone, for example 2026-12-01T09:00:00+05:30." }) +
    field("until", "Until", { value: q.until }) +
    field("order", "Order", { options: [["asc", "Oldest first"], ["desc", "Newest first"]], value: q.order || "asc" }) +
    field("limit", "Rows", { value: q.limit || AUDIT_DEFAULT_LIMIT, inputmode: "numeric", hint: "1 to 1000." })
  }<div class="form-actions"><button class="btn" type="submit">Show entries</button></div></form>`;
  const list = Array.isArray(rows) ? rows : [];
  const tbl = table([
    { label: "When", render: (r) => when(r.timestamp) },
    { label: "Action", render: (r) => `<code>${esc(r.action)}</code>` },
    { label: "User", render: (r) => (r.user_id ? `<code>${esc(r.user_id)}</code>` : "System") },
    { label: "Address", render: (r) => esc(r.ip_address || "") },
    { label: "Details", render: (r) => (r.details === null || r.details === undefined ? "" : `<details><summary>Show</summary><pre class="mono">${esc(compactJson(r.details))}</pre></details>`) },
  ], list, { emptyText: "No entries match." });
  const limit = Number(q.limit) || AUDIT_DEFAULT_LIMIT;
  let next = "";
  if (list.length && list.length >= limit) {
    const last = list[list.length - 1];
    const nq = { ...q, after_log_id: last.log_id, after_timestamp: last.timestamp };
    next = `<nav class="pager" aria-label="Pages"><a class="btn" href="${esc(`#/audit/log${qs(nq)}`)}">Next page</a></nav>`;
  }
  return page("Audit log", notice(error, "danger") + filter + tbl + next, { lede: "Entries are shown as recorded. Reading the log is not itself recorded." });
}

// ---------- Legal holds ----------

const HOLD_STATUS = { in_force: ["In force", "warn"], release_requested: ["Release requested", "warn"], lifted: ["Lifted", "neutral"] };

export function holdsHtml(me, holds, query = {}, { error = "" } = {}) {
  const q = query || {};
  const filter = `<form data-form="audit-holds-filter" class="inline-form" novalidate>${
    field("report_id", "Report id", { value: q.report_id }) +
    field("in_force_only", "Only holds in force", { options: yesNo, value: q.in_force_only || "" })
  }<div class="form-actions"><button class="btn" type="submit">Show holds</button></div></form>`;
  const legal = isLegal(me);
  const list = Array.isArray(holds) ? holds : [];
  const items = list.length ? list.map((h) => holdHtml(h, legal)).join("") : empty("No legal holds.");
  const place = legal ? section("Place a hold", form("audit-hold-place",
    field("report_id", "Report id", { required: true }) +
    field("reason", "Reason", { type: "textarea", required: true }) +
    field("scope", "Scope", { required: true, hint: "What the hold covers, for example the signed files of this report." }) +
    field("reference", "Reference", { hint: "A matter or case number." }),
    { submit: "Place the hold" })) : "";
  return page("Legal holds", notice(error, "danger") + filter + items + place, { lede: "A report under a hold keeps its signed files until the hold is lifted." });
}

export const HOLD_RELEASE_NOTE = "A different Legal and Privacy person from the one who asked must review this release. You can't review your own request.";

export function holdHtml(h, legal) {
  const [label, tone] = HOLD_STATUS[h.status] || [words(h.status), "neutral"];
  const events = table([
    { label: "When", render: (e) => when(e.recorded_at) },
    { label: "Step", render: (e) => esc(words(e.event)) },
    { label: "By", render: (e) => `<code>${esc(e.actor_id)}</code>` },
    { label: "Reason", render: (e) => esc(e.reason || "") },
    { label: "Scope", render: (e) => esc(e.scope || "") },
    { label: "Reference", render: (e) => esc(e.reference || "") },
  ], h.events || [], { emptyText: "No events." });
  let act = "";
  if (legal && h.status === "in_force") {
    act = form("audit-hold-release-request", field("reason", "Why release it", { type: "textarea", required: true }),
      { submit: "Ask to release the hold", data: { id: h.hold_id } });
  } else if (legal && h.status === "release_requested") {
    act = `<p class="hint">${esc(HOLD_RELEASE_NOTE)}</p>` +
      form("audit-hold-release-review",
        field("authorise", "Decision", { options: [["true", "Authorise the release"], ["false", "Decline the release"]], required: true }) +
        field("reason", "Reason", { type: "textarea", required: true }),
        { submit: "Record the review", data: { id: h.hold_id } });
  }
  return section(`Hold ${String(h.hold_id || "").slice(0, 8)}`, dl([["Report", idLink("reports", h.report_id)], ["Status", badge(label, tone)]]) + events + act);
}

// ---------- Data principal requests ----------

const DPR_STATUS_TONE = { submitted: "warn", acknowledged: "warn", resolved: "ok", rejected: "neutral" };

export function requestsHtml(me, rows, periods, query = {}, { error = "", periodsError = "" } = {}) {
  const q = query || {};
  const legal = isLegal(me);
  const admin = hasRole(me, "administrator");
  const filter = `<form data-form="audit-requests-filter" class="inline-form" novalidate>${
    field("open_only", "Only open", { options: yesNo, value: q.open_only || "" }) +
    field("overdue_only", "Only overdue", { options: yesNo, value: q.overdue_only || "" }) +
    field("patient_id", "Patient id", { value: q.patient_id })
  }<div class="form-actions"><button class="btn" type="submit">Show requests</button></div></form>`;
  const list = Array.isArray(rows) ? rows : [];
  const items = list.length ? list.map((r) => requestHtml(r, legal)).join("") : empty("No requests match.");
  const inbox = `<p>${link("#/audit/requests/inbox", "Open the inbox of patient cancel requests")}</p>`;
  const create = legal || admin ? section("Record a request received off the portal", form("audit-request-create",
    field("patient_id", "Patient id", { required: true }) +
    field("kind", "Kind", { options: DPR_STAFF_KINDS.map((k) => [k, DPR_KIND_LABELS[k]]), required: true }) +
    field("details", "What the patient asked", { type: "textarea", required: true, maxlength: 4000, hint: "The due date runs from now, so record it the day it arrives." }),
    { submit: "Record the request" })) : "";
  const per = section("Response periods", periodsError ? notice(periodsError, "danger") : periodsHtml(me, periods));
  return page("Data principal requests", notice(error, "danger") + filter + inbox + items + create + per);
}

function requestHtml(r, legal) {
  const facts = dl([
    ["Patient", idLink("patients", r.patient_id)],
    ["Kind", esc(DPR_KIND_LABELS[r.kind] || words(r.kind))],
    ["Status", badge(words(r.status), DPR_STATUS_TONE[r.status] || "neutral") + (r.overdue ? ` ${badge("Overdue", "danger")}` : "")],
    ["Received", `${when(r.submitted_at)} (${esc(words(r.channel))})`],
    ["Due by", when(r.due_by)],
    r.order_id ? ["Order", idLink("orders", r.order_id)] : null,
    ["Details", esc(r.details || "")],
  ]);
  const events = (r.events || []).length ? table([
    { label: "When", render: (e) => when(e.recorded_at) },
    { label: "Step", render: (e) => esc(words(e.event)) },
    { label: "By", render: (e) => `<code>${esc(e.actor_id)}</code>` },
    { label: "Note", render: (e) => esc(e.note || "") },
  ], r.events) : "";
  const open = ["submitted", "acknowledged"].includes(r.status);
  const opts = DPR_EVENTS.filter((e) => !(e === "acknowledged" && r.status === "acknowledged")).map((e) => [e, e[0].toUpperCase() + e.slice(1)]);
  const act = legal && open ? form("audit-request-event",
    field("event", "Step", { options: opts, required: true }) + field("note", "Note", { type: "textarea", required: true, hint: "What was done and how the patient was told." }),
    { submit: "Record that this happened", data: { id: r.request_id } }) : "";
  return section(`Request ${String(r.request_id || "").slice(0, 8)}`, facts + events + act);
}

export function periodsHtml(me, periods) {
  const list = Array.isArray(periods) ? periods : [];
  const tbl = table([
    { label: "Kind", render: (p) => esc(DPR_KIND_LABELS[p.kind] || words(p.kind)) },
    { label: "Days", key: "due_days" },
    { label: "Set by", render: (p) => (p.source === "organisation" ? "Your hospital" : "Default, not a statutory period") },
    { label: "Legal ceiling", render: (p) => esc(p.statutory_ceiling_days ? `${p.statutory_ceiling_days} days` : "None") },
    { label: "Basis", render: (p) => esc(p.basis_note || "") },
  ], list, { emptyText: "No periods." });
  const edit = isLegal(me) || hasRole(me, "administrator") ? form("audit-period-set",
    field("kind", "Kind", { options: DPR_KINDS.map((k) => [k, DPR_KIND_LABELS[k]]), required: true }) +
    field("due_days", "Days to respond", { required: true, inputmode: "numeric", hint: "A grievance can't exceed 90 days." }) +
    field("basis_note", "Who decided, and on what basis", { type: "textarea", required: true }),
    { submit: "Save a new period" }) : "";
  return tbl + edit;
}

export function inboxHtml(data, kind, { error = "" } = {}) {
  const d = data || {};
  const c = d.counts || {};
  const pick = `<form data-form="audit-inbox-filter" class="inline-form" novalidate>${field("kind", "Kind", { options: DPR_KINDS.map((k) => [k, DPR_KIND_LABELS[k]]), value: kind })}<div class="form-actions"><button class="btn" type="submit">Show</button></div></form>`;
  const counts = dl([["Open", esc(c.open ?? 0)], ["Not yet acknowledged", esc(c.awaiting_acknowledgement ?? 0)], ["Overdue", esc(c.overdue ?? 0)], ["Due soon", esc(c.due_soon ?? 0)]]);
  const tbl = table([
    { label: "Patient", render: (r) => idLink("patients", r.patient_id) },
    { label: "Order", render: (r) => (r.order_id ? idLink("orders", r.order_id) : "None") },
    { label: "Status", render: (r) => esc(words(r.status)) },
    { label: "Due by", render: (r) => when(r.due_by) },
    { label: "Needs", render: (r) => (r.needs || []).map((n) => badge(words(n), n === "overdue" ? "danger" : "warn")).join(" ") },
  ], d.items || [], { emptyText: "Nothing is waiting." });
  return page("Request inbox", notice(error, "danger") + pick + counts + tbl + `<p>${link("#/audit/requests", "Back to all requests")}</p>`,
    { lede: "Open requests of one kind. This sends nothing; act on each request through its own steps." });
}

// ---------- Breach incidents ----------

const OBLIGATION_TONE = { not_prepared: "warn", prepared: "warn", approved: "warn", rejected: "neutral", submitted: "ok", acknowledged: "ok" };
const regimeLabel = (r) => esc(REGIME_LABELS[r] || words(r));

export function breachesHtml(me, incidents, dueSoon, { error = "", dueError = "" } = {}) {
  const list = Array.isArray(incidents) ? incidents : [];
  const due = dueSoon && Array.isArray(dueSoon.items) ? dueSoon.items : [];
  const dueTbl = dueError ? notice(dueError, "danger") : table([
    { label: "Incident", render: (i) => idLink("audit/breaches", i.incident_id) },
    { label: "Obligation", render: (i) => regimeLabel(i.regime) },
    { label: "State", render: (i) => esc(words(i.state)) },
    { label: "Due", render: (i) => when(i.due_at) },
    { label: "Level", render: (i) => badge(i.level === "overdue" ? "Overdue" : "Due soon", i.level === "overdue" ? "danger" : "warn") },
  ], due, { emptyText: "Nothing is overdue or due soon." });
  const tbl = table([
    { label: "Incident", render: (i) => idLink("audit/breaches", i.incident_id) },
    { label: "Title", render: (i) => esc(i.title) },
    { label: "Type", render: (i) => esc(i.incident_type) },
    { label: "Aware since", render: (i) => when(i.aware_at) },
  ], list, { emptyText: "No incidents recorded." });
  const actions = isLegal(me) || hasRole(me, "administrator") ? `<a class="btn btn-primary" href="#/audit/breaches/new">Record a new incident</a>` : "";
  return page("Breach incidents", notice(error, "danger") + section("Overdue or due soon", dueTbl) + section("Incidents", tbl),
    { lede: "This console records what people did. It files nothing with a regulator and sends nothing to patients.", actions });
}

export function breachNewHtml({ key = newKey(), values = {} } = {}) {
  const v = values || {};
  const inner = hidden("idempotency_key", key) +
    field("title", "Title", { value: v.title, required: true, maxlength: 200 }) +
    field("summary", "Summary", { type: "textarea", value: v.summary, required: true, maxlength: 4000 }) +
    field("incident_type", "Type of incident", { value: v.incident_type, required: true, maxlength: 200 }) +
    field("aware_at", "When the hospital became aware", { type: "datetime-local", value: v.aware_at, required: true, hint: "In your own time zone. This starts the reporting clocks." }) +
    field("occurred_at", "When it happened", { type: "datetime-local", value: v.occurred_at }) +
    field("detected_at", "When it was detected", { type: "datetime-local", value: v.detected_at }) +
    field("incident_category", "Category", { options: [["", "Not chosen"], ...BREACH_CATEGORIES.map((c) => [c, words(c)])], value: v.incident_category, hint: "A placeholder list, not yet confirmed by counsel." }) +
    field("affected_systems", "Affected systems", { type: "textarea", value: v.affected_systems, hint: "One per line, or separated by commas." }) +
    field("reporter_user_id", "Reported by (user id)", { value: v.reporter_user_id });
  return page("Record a breach incident", notice("Recording this starts the reporting clocks. It reports nothing to anyone.", "info") +
    form("audit-breach-create", inner, { submit: "Record the incident", cancel: `<a class="btn" href="#/audit/breaches">Cancel</a>` }));
}

export function breachHtml(me, inc, { worklist = null, keys = {} } = {}) {
  const i = inc || {};
  const id = i.incident_id;
  const k = { evidence: keys.evidence || newKey(), report: keys.report || newKey() };
  const facts = dl([
    ["Title", esc(i.title)],
    ["Summary", esc(i.summary)],
    ["Type", esc(i.incident_type)],
    ["Category", esc(i.incident_category ? words(i.incident_category) : "Not chosen")],
    ["Aware since", when(i.aware_at)],
    ["Happened", when(i.occurred_at)],
    ["Detected", when(i.detected_at)],
    ["Affected systems", esc((i.affected_systems || []).join(", ") || "None recorded")],
    ["Recorded by", `<code>${esc(i.declared_by)}</code> on ${when(i.declared_at)}`],
  ]);
  const obligations = section("Obligations", table([
    { label: "Obligation", render: (o) => regimeLabel(o.regime) },
    { label: "Due", render: (o) => (o.due_at ? when(o.due_at) : esc(o.due_basis || "No fixed time")) },
    { label: "State", render: (o) => badge(words(o.state), OBLIGATION_TONE[o.state] || "neutral") + (o.overdue ? ` ${badge("Overdue", "danger")}` : "") + (o.submitted_late ? ` ${badge("Submitted late", "warn")}` : "") },
    { label: "In force", render: (o) => (o.in_force ? "Yes" : "Not yet") },
  ], i.obligations || [], { emptyText: "No obligations." }));
  const reports = section("Prepared reports", ((i.reports || []).length ? (i.reports || []).map((r) => breachReportHtml(me, r)).join("") : empty("No report prepared yet.")) +
    `<h3>Prepare a report</h3>` + form("audit-breach-report",
      hidden("idempotency_key", k.report) +
      field("regime", "Report", { options: BREACH_REGIMES.map((r) => [r, REGIME_LABELS[r]]), required: true }) +
      field("content", "Content", { type: "textarea", rows: 8, required: true, hint: `One field per line, written as field: text. Required fields. ${BREACH_REGIMES.map((r) => `${REGIME_LABELS[r]}: ${REGIME_FIELDS[r].join(", ")}`).join(". ")}.` }),
      { submit: "Prepare the report for approval", data: { id } }));
  const evidence = section("Evidence", table([
    { label: "Recorded", render: (e) => when(e.recorded_at) },
    { label: "What it is", render: (e) => esc(e.description) },
    { label: "SHA-256", render: (e) => `<code class="mono">${esc(e.sha256)}</code>` },
    { label: "Where it is kept", render: (e) => esc(e.location_ref) },
  ], i.evidence || [], { emptyText: "No evidence recorded." }) +
    form("audit-breach-evidence",
      hidden("idempotency_key", k.evidence) +
      field("description", "What it is", { required: true, maxlength: 1000 }) +
      field("sha256", "SHA-256 of the file", { required: true, maxlength: 64, hint: "64 lower-case hexadecimal characters. The file itself is never stored here." }) +
      field("location_ref", "Where the file is kept", { required: true, maxlength: 500 }),
      { submit: "Record the evidence", data: { id } }));
  const a = i.affected || {};
  const wl = Array.isArray(worklist) ? worklist : [];
  const affected = section("Affected people", dl([["Confirmed", esc(a.confirmed ?? 0)], ["Possible", esc(a.possible ?? 0)], ["Recorded as notified", esc(a.notified ?? 0)]]) +
    form("audit-breach-affected",
      field("patients", "Patients", { type: "textarea", rows: 5, required: true, hint: "One per line: patient id, then confirmed or possible." }),
      { submit: "Record the affected patients", data: { id } }) +
    `<h3>Still to be notified</h3>` +
    (worklist && worklist.error ? notice(worklist.error, "danger") : table([
      { label: "Patient", render: (p) => idLink("patients", p.patient_id) },
      { label: "Basis", render: (p) => esc(p.basis) },
    ], wl, { emptyText: "No one is waiting for a notice." })) +
    form("audit-breach-delivery",
      field("patient_id", "Patient id", { required: true }) +
      field("outcome", "Outcome", { options: DELIVERY_OUTCOMES, required: true }) +
      field("channel", "How it was sent", { required: true, maxlength: 100, hint: "For example letter, phone or email." }) +
      field("note", "Note", { type: "textarea", maxlength: 1000 }),
      { submit: "Record that the notice was attempted", data: { id } }));
  const bundle = `<p>${link(`#/audit/breaches/${encodeURIComponent(id || "")}/bundle`, "Open the evidence bundle")}</p>`;
  return page("Breach incident", notice("Approving a report allows someone to file it elsewhere. Filing and notices happen outside this system; record them here afterwards.", "info") +
    facts + bundle + obligations + reports + evidence + affected);
}

export function breachReportHtml(me, r) {
  const head = dl([
    ["Report", regimeLabel(r.regime)],
    ["State", badge(words(r.state), OBLIGATION_TONE[r.state] || "neutral") + (r.overdue ? ` ${badge("Overdue", "danger")}` : "")],
    ["Due", r.due_at ? when(r.due_at) : esc(r.due_basis || "No fixed time")],
    ["Prepared", `<code>${esc(r.prepared_by)}</code> on ${when(r.prepared_at)}`],
    ["Content hash", `<code class="mono">${esc(r.content_sha256)}</code>`],
  ]);
  const data = { id: r.report_id };
  let act = "";
  if (r.state === "prepared") {
    act = `<p class="hint">A different person from the one who prepared it decides it.</p>` + form("audit-breach-decision",
      field("decision", "Decision", { options: [["approved", "Approve"], ["rejected", "Reject"]], required: true }) + field("note", "Note", { type: "textarea", required: true }),
      { submit: "Record the decision", data });
  } else if (r.state === "approved") {
    act = form("audit-breach-submission",
      field("happened_at", "When it was submitted", { type: "datetime-local", required: true }) +
      field("reference", "Reference given") + field("note", "Note", { type: "textarea", required: true, hint: "Who submitted it, and where." }),
      { submit: "Record that it was submitted", data });
  } else if (r.state === "submitted") {
    act = form("audit-breach-acknowledgement",
      field("happened_at", "When it was acknowledged", { type: "datetime-local", required: true }) +
      field("reference", "Acknowledgement reference", { required: true }) + field("note", "Note", { type: "textarea", required: true }),
      { submit: "Record that it was acknowledged", data });
  }
  return `<div class="panel">${head}${act}</div>`;
}

export function bundleHtml(id, bundle) {
  const b = bundle || {};
  const text = JSON.stringify(b, null, 2);
  const href = `data:application/json;charset=utf-8,${encodeURIComponent(text)}`;
  const facts = dl([
    ["Incident", idLink("audit/breaches", id)],
    ["Generated", when(b.generated_at)],
    ["Bundle version", esc(b.bundle_version)],
    ["Categories", esc(b.category_list_status || "")],
  ]);
  return page("Evidence bundle", facts +
    `<p><a class="btn" href="${esc(href)}" download="breach-${esc(String(id || "").slice(0, 8))}-bundle.json">Download the bundle</a></p>` +
    `<details><summary>Show the bundle</summary><pre class="mono">${esc(text)}</pre></details>`,
    { lede: "Everything recorded about this incident. Unsigned. Counts of people, never names." });
}

// ---------- Reconciliation and retracted report copies ----------

export function retractedLinks(reportId) {
  const id = encodeURIComponent(String(reportId || ""));
  return `<ul>${RETRACTED_KINDS.map(([k, l]) => `<li><a href="${esc(`/review/reports/${id}/retracted-final-report/${k}`)}" download>${esc(l)}</a></li>`).join("")}</ul>`;
}

export function reconciliationHtml(findings, { error = "", retractedId = "" } = {}) {
  const f = findings || {};
  const simple = (title, rows) => section(title, table([
    { label: "Report", render: (r) => idLink("reports", r.report_id) },
    { label: "File", render: (r) => esc(r.kind) },
  ], rows || [], { emptyText: "None." }));
  const body = error ? notice(error, "danger") : dl([["Objects checked", esc(f.checked ?? 0)]]) +
    simple("Missing from storage", f.missing) +
    simple("Stored bytes do not match their hash", f.corrupt) +
    simple("Could not be read", f.unavailable) +
    section("Hold flag differs between database and storage", table([
      { label: "Report", render: (r) => idLink("reports", r.report_id) },
      { label: "File", render: (r) => esc(r.kind) },
      { label: "Database", render: (r) => (r.database_hold ? "Held" : "Not held") },
      { label: "Storage", render: (r) => (r.store_hold ? "Held" : "Not held") },
    ], f.hold_mismatch || [], { emptyText: "None." })) +
    section("Kept for less time than needed", table([
      { label: "Report", render: (r) => idLink("reports", r.report_id) },
      { label: "File", render: (r) => esc(r.kind) },
      { label: "Kept until", render: (r) => when(r.retain_until) },
      { label: "Needed until", render: (r) => when(r.needed) },
    ], f.retention_short || [], { emptyText: "None." })) +
    section("In storage with no record", table([
      { label: "Key", render: (r) => `<code>${esc(r.key)}</code>` },
      { label: "Version", render: (r) => `<code>${esc(r.version_id)}</code>` },
    ], f.orphans || [], { emptyText: "None." }));
  const copies = section("Audit copies of a retracted report", form("audit-retracted",
    field("report_id", "Report id", { value: retractedId, required: true }), { submit: "Show the copies" }) +
    (retractedId ? `<p class="hint">Each copy is a record that says it is withdrawn, with the original file inside, encoded. Every read is recorded.</p>${retractedLinks(retractedId)}` : ""));
  return page("Final report reconciliation", body + copies, { lede: "Read-only. Every stored signed report is read back and hashed again." });
}

// ---------- Retractions ----------

export function retractionsHtml(me, reviews, notifications, { reviewsError = "", notificationsError = "" } = {}) {
  const revs = reviews && Array.isArray(reviews.reviews) ? reviews.reviews : Array.isArray(reviews) ? reviews : [];
  const nots = notifications && Array.isArray(notifications.notifications) ? notifications.notifications : Array.isArray(notifications) ? notifications : [];
  const retract = isApprover(me) ? section("Retract a released report", notice("Retracting withdraws a released report from everyone who can read it. It cannot be undone, and every place the report went is then owed a notice.", "warn") +
    form("retraction-create",
      field("report_id", "Report id", { required: true }) +
      field("reason", "Reason", { type: "textarea", required: true }) +
      field("replacement_report_id", "Replacement report id", { hint: "If a corrected report replaces it." }),
      { submit: "Retract the report", danger: true })) : "";
  const revTbl = section("Open retraction reviews", reviewsError ? notice(reviewsError, "danger") : table([
    { label: "Retraction", render: (r) => `<a href="${esc(`#/retractions/${encodeURIComponent(r.retraction_id)}${qs({ report: r.report_id })}`)}"><code>${esc(String(r.retraction_id).slice(0, 8))}</code></a>` },
    { label: "Report", render: (r) => idLink("reports", r.report_id) },
    { label: "Retracted", render: (r) => when(r.retracted_at) },
    { label: "Status", render: (r) => esc(words(r.status)) },
    { label: "Reviewer", render: (r) => (r.assigned_reviewer_id ? `<code>${esc(r.assigned_reviewer_id)}</code>` : "Not assigned") },
  ], revs, { emptyText: "No open retraction reviews." }));
  const notTbl = section("Notifications owed", notificationsError ? notice(notificationsError, "danger") :
    (nots.length ? nots.map((n) => notificationHtml(me, n)).join("") : empty("No open notifications.")));
  return page("Retractions", retract + revTbl + notTbl, { lede: "Telling the people who received a retracted report happens outside this system. Record each step here." });
}

export function notificationHtml(me, n) {
  const facts = dl([
    ["Report", idLink("reports", n.report_id)],
    ["Who is owed a notice", esc(n.consumer)],
    ["Reason", esc(n.reason)],
    ["Owed since", when(n.owed_since) + (n.overdue ? ` ${badge("Overdue", "danger")}` : "")],
    ["Delivered", when(n.delivered_at)],
    ["Acknowledged", when(n.acknowledged_at)],
    ["State", esc(words(n.state))],
  ]);
  const next = NOTIFICATION_NEXT[n.state];
  const act = next && isApprover(me) ? form("retraction-notification-event",
    hidden("event", next[0]) +
    field("note", "Note", { type: "textarea", required: next[0] !== "completed", hint: "How, and to whom, the retraction was told." }),
    { submit: next[1], data: { id: n.notification_id } }) : "";
  return `<div class="panel">${facts}${act}</div>`;
}

export function retractionHtml(me, retractionId, history, { reportId = "" } = {}) {
  const h = history || {};
  const facts = dl([
    ["Retraction", `<code>${esc(retractionId)}</code>`],
    reportId ? ["Report", idLink("reports", reportId)] : null,
    ["Review status", esc(words(h.status))],
  ]);
  const events = section("Review history", table([
    { label: "When", render: (e) => when(e.recorded_at) },
    { label: "Step", render: (e) => esc(words(e.event)) },
    { label: "By", render: (e) => `<code>${esc(e.actor_id)}</code>` },
    { label: "Reviewer", render: (e) => (e.assignee_id ? `<code>${esc(e.assignee_id)}</code>` : "") },
    { label: "Outcome", render: (e) => esc(words(e.outcome || "")) },
    { label: "Note", render: (e) => esc(e.note || "") },
  ], h.events || [], { emptyText: "No steps yet." }));
  const done = h.status === "completed";
  const approver = isApprover(me) || hasRole(me, "administrator");
  const assign = !done && approver ? section("Assign the reviewer", form("retraction-assign",
    field("assignee_id", "Reviewer's user id", { required: true, hint: "An enabled Approver." }) + field("note", "Note", { type: "textarea" }),
    { submit: "Assign the reviewer", data: { id: retractionId, report: reportId } })) : "";
  const complete = !done && isApprover(me) ? section("Complete the review", `<p class="hint">Only the assigned reviewer can complete it.</p>` + form("retraction-complete",
    field("outcome", "Outcome", { options: REVIEW_OUTCOMES, required: true }) + field("note", "Note", { type: "textarea", required: true }),
    { submit: "Record the outcome", data: { id: retractionId, report: reportId } })) : "";
  const copies = reportId && (hasRole(me, "auditor") || hasRole(me, "administrator")) ? section("Audit copies", retractedLinks(reportId)) : "";
  return page("Retraction review", facts + events + assign + complete + copies);
}

// ---------- Procedure documents ----------

export const CHUNK_TEXT_MAX = 4000;
export const CHUNK_MAX = 200;
export const DOC_APPROVE_NOTE = "A different person, an Approver, approves a draft before staff can find it in search. Retiring removes it from search; nothing is deleted.";

export function documentsHtml(me, docs, query = {}, { error = "", draft = null } = {}) {
  const q = query || {};
  const list = docs && Array.isArray(docs.documents) ? docs.documents : [];
  const filter = `<form data-form="doc-filter" class="inline-form" novalidate>${field("status", "Status", { options: DOC_STATUSES, value: q.status || "" })}<div class="form-actions"><button class="btn" type="submit">Show documents</button></div></form>`;
  const approver = isApprover(me);
  const admin = hasRole(me, "administrator");
  const tbl = table([
    { label: "Title", render: (d) => esc(d.title) },
    { label: "Version", render: (d) => esc(d.version_label) },
    { label: "Source", render: (d) => esc(d.source_label) },
    { label: "Language", render: (d) => esc(d.language) },
    { label: "Sections", key: "chunk_count" },
    { label: "Status", render: (d) => badge(words(d.status), d.status === "approved" ? "ok" : d.status === "draft" ? "warn" : "neutral") },
    { label: "Uploaded", render: (d) => when(d.uploaded_at) },
    { label: "Actions", render: (d) => [
      d.status === "draft" && approver ? `<button type="button" class="btn btn-small" data-action="doc-approve" data-id="${esc(d.document_id)}">Approve the document</button>` : "",
      d.status !== "retired" && admin ? `<button type="button" class="btn btn-small btn-danger" data-action="doc-retire" data-id="${esc(d.document_id)}">Retire the document</button>` : "",
    ].join(" ") },
  ], list, { emptyText: "No documents." });
  const note = `<p class="hint">${esc(DOC_APPROVE_NOTE)}</p>`;
  const upload = admin ? section("Upload a document", uploadHtml(draft)) : "";
  return page("Procedure documents", notice(error, "danger") + filter + note + tbl + upload);
}

export function uploadHtml(draft = null) {
  const d = draft || {};
  const warn = notice("Procedure text only. Never paste patient data.", "warn");
  const check = form("doc-check",
    field("title", "Title", { value: d.title, required: true, maxlength: 300 }) +
    field("source_label", "Source", { value: d.source_label, required: true, maxlength: 200, hint: "Where the text comes from, for example the lab manual." }) +
    field("version_label", "Version", { value: d.version_label, required: true, maxlength: 100 }) +
    field("language", "Language", { options: [["en", "English"], ["hi", "Hindi"]], value: d.language || "en", required: true }) +
    field("text", "Text", { type: "textarea", rows: 12, value: d.text, required: true, hint: "Sections are split at blank lines. A line starting with ## names the sections after it." }),
    { submit: "Check the sections" });
  if (!d.chunks) return warn + check;
  const n = d.chunks.length;
  const long = d.chunks.filter((c) => c.text.length > CHUNK_TEXT_MAX).length;
  const problems = [
    n === 0 ? "There is no text to send." : "",
    n > CHUNK_MAX ? `That is more than ${CHUNK_MAX} sections.` : "",
    long ? `${long} section${long === 1 ? " is" : "s are"} longer than ${CHUNK_TEXT_MAX} characters.` : "",
  ].filter(Boolean).join(" ");
  const preview = `<p><strong>${esc(n)} section${n === 1 ? "" : "s"} will be sent.</strong></p><ol class="results">${d.chunks.slice(0, 50).map((c) => `<li>${c.heading ? `<h3>${esc(c.heading)}</h3>` : ""}<p>${esc(c.text.length > 300 ? `${c.text.slice(0, 300)}...` : c.text)}</p><p class="hint">${esc(c.text.length)} characters</p></li>`).join("")}</ol>${n > 50 ? `<p class="hint">Showing the first 50.</p>` : ""}`;
  const send = problems ? notice(problems, "danger") : form("doc-upload", "", { submit: `Upload ${n} section${n === 1 ? "" : "s"} as a draft` });
  return warn + check + preview + send;
}

// ---------- Loaders and handlers ----------

export function register(ctx) {
  const { api, state, mount, flash, go, render, soft, need, ApiError } = ctx;
  const enc = encodeURIComponent;

  const call = async (p) => {
    try { return await p; } catch (e) {
      if (e instanceof ApiError && e.code && CODE[e.code]) throw new ApiError(e.status, e.code, CODE[e.code], e.body);
      throw e;
    }
  };
  const bad = (text) => new ApiError(400, "invalid", text);
  const aware = (v, key, required) => {
    const out = toAwareIso(v[key]);
    if (out === undefined || (required && !out)) throw bad("Enter a valid date and time.");
    return out;
  };
  const keyed = (v) => ({ headers: { "Idempotency-Key": v.idempotency_key || newKey() } });
  const errOf = (r) => (r && r.error ? r.error : "");
  const ok = (r) => (r && !r.error ? r : null);

  const screens = {
    async audit(parts, query) {
      const me = state.me;
      const area = parts[1];
      if (!area) return mount(auditHtml(me));
      if (area === "log") {
        const q = { ...query };
        const rows = await soft(api.get("/admin/audit" + qs({ ...q, limit: q.limit || AUDIT_DEFAULT_LIMIT })));
        return mount(auditLogHtml(Array.isArray(rows) ? rows : [], q, { error: errOf(rows) }));
      }
      if (area === "holds") {
        const holds = await soft(api.get("/review/legal-holds" + qs({ report_id: query.report_id, in_force_only: query.in_force_only })));
        return mount(holdsHtml(me, Array.isArray(holds) ? holds : [], query, { error: errOf(holds) }));
      }
      if (area === "requests" && parts[2] === "inbox") {
        const kind = query.kind || "order_cancellation";
        const data = await soft(api.get("/review/data-principal-requests/inbox" + qs({ kind })));
        return mount(inboxHtml(ok(data), kind, { error: errOf(data) }));
      }
      if (area === "requests") {
        const [rows, periods] = await Promise.all([
          soft(api.get("/review/data-principal-requests" + qs({ open_only: query.open_only, overdue_only: query.overdue_only, patient_id: query.patient_id }))),
          soft(api.get("/review/data-principal-request-periods")),
        ]);
        return mount(requestsHtml(me, Array.isArray(rows) ? rows : [], Array.isArray(periods) ? periods : [], query, { error: errOf(rows), periodsError: errOf(periods) }));
      }
      if (area === "breaches") {
        if (parts[2] === "new") return mount(breachNewHtml({ key: newKey() }));
        if (parts[2] && parts[3] === "bundle") return mount(bundleHtml(parts[2], await call(api.get(`/review/breach-incidents/${enc(parts[2])}/evidence-bundle`))));
        if (parts[2]) {
          const id = enc(parts[2]);
          const [inc, worklist] = await Promise.all([
            call(api.get(`/review/breach-incidents/${id}`)),
            soft(api.get(`/review/breach-incidents/${id}/notice-worklist`)),
          ]);
          return mount(breachHtml(me, inc, { worklist }));
        }
        const [incidents, due] = await Promise.all([
          soft(api.get("/review/breach-incidents")),
          soft(api.get("/review/breach-incidents/due-soon" + qs({ within_hours: query.within_hours }))),
        ]);
        return mount(breachesHtml(me, Array.isArray(incidents) ? incidents : [], ok(due), { error: errOf(incidents), dueError: errOf(due) }));
      }
      if (area === "reconciliation") {
        const f = await soft(call(api.get("/review/final-artifacts/reconciliation")));
        return mount(reconciliationHtml(ok(f), { error: errOf(f), retractedId: query.report_id || "" }));
      }
      return mount(page("Not found", empty("There is no such audit area.") + `<p>${link("#/audit", "Back to audit and compliance")}</p>`));
    },

    async retractions(parts, query) {
      const me = state.me;
      if (parts[1]) {
        const history = await call(api.get(`/review/retractions/${enc(parts[1])}/review-history`));
        return mount(retractionHtml(me, parts[1], history, { reportId: query.report || "" }));
      }
      const [reviews, notes] = await Promise.all([
        soft(api.get("/review/retraction-reviews" + qs({ state: "open" }))),
        soft(api.get("/review/retraction-notifications" + qs({ state: "open" }))),
      ]);
      mount(retractionsHtml(me, ok(reviews), ok(notes), { reviewsError: errOf(reviews), notificationsError: errOf(notes) }));
    },

    async documents(parts, query) {
      const docs = await soft(api.get("/knowledge/documents" + qs({ status: query.status })));
      mount(documentsHtml(state.me, ok(docs), query, { error: errOf(docs), draft: state.docDraft || null }));
    },
  };

  const handlers = {
    "audit-log-filter"(v) { go("#/audit/log" + qs(v)); },
    "audit-holds-filter"(v) { go("#/audit/holds" + qs(v)); },
    "audit-requests-filter"(v) { go("#/audit/requests" + qs(v)); },
    "audit-inbox-filter"(v) { go("#/audit/requests/inbox" + qs(v)); },
    "audit-retracted"(v) { need(v, ["report_id"]); go("#/audit/reconciliation" + qs({ report_id: v.report_id })); },

    async "audit-hold-place"(v) {
      need(v, ["report_id", "reason", "scope"]);
      const body = { reason: v.reason, scope: v.scope };
      if (v.reference) body.reference = v.reference;
      await call(api.post(`/review/reports/${enc(v.report_id)}/legal-holds`, body));
      flash("Legal hold placed.");
      go("#/audit/holds" + qs({ report_id: v.report_id }));
    },
    async "audit-hold-release-request"(v, d) {
      need(v, ["reason"]);
      await call(api.post(`/review/legal-holds/${enc(d.id)}/release-request`, { reason: v.reason }));
      flash("Release requested. A different Legal and Privacy person must review it.");
      render();
    },
    async "audit-hold-release-review"(v, d) {
      need(v, ["authorise", "reason"]);
      const authorise = v.authorise === "true";
      await call(api.post(`/review/legal-holds/${enc(d.id)}/release-review`, { authorise, reason: v.reason }));
      flash(authorise ? "Release authorised. The hold is lifted." : "Release declined. The hold stays in force.");
      render();
    },

    async "audit-request-create"(v) {
      need(v, ["patient_id", "kind", "details"]);
      await call(api.post("/review/data-principal-requests", { patient_id: v.patient_id, kind: v.kind, details: v.details }));
      flash("Request recorded. Its due date runs from now.");
      go("#/audit/requests" + qs({ patient_id: v.patient_id }));
    },
    async "audit-request-event"(v, d) {
      need(v, ["event", "note"]);
      await call(api.post(`/review/data-principal-requests/${enc(d.id)}/events`, { event: v.event, note: v.note }));
      flash("Step recorded.");
      render();
    },
    async "audit-period-set"(v) {
      need(v, ["kind", "due_days", "basis_note"]);
      const days = Number(v.due_days);
      if (!Number.isInteger(days) || days < 1) throw bad("Enter the number of days as a whole number.");
      await call(api.put("/review/data-principal-request-periods", { kind: v.kind, due_days: days, basis_note: v.basis_note }));
      flash("New response period saved. Requests already recorded keep their due date.");
      render();
    },

    async "audit-breach-create"(v) {
      need(v, ["title", "summary", "incident_type", "aware_at"]);
      const body = { title: v.title, summary: v.summary, incident_type: v.incident_type, aware_at: aware(v, "aware_at", true) };
      const occurred = aware(v, "occurred_at", false);
      const detected = aware(v, "detected_at", false);
      if (occurred) body.occurred_at = occurred;
      if (detected) body.detected_at = detected;
      if (v.incident_category) body.incident_category = v.incident_category;
      const systems = splitList(v.affected_systems);
      if (systems.length) body.affected_systems = systems;
      if (v.reporter_user_id) body.reporter_user_id = v.reporter_user_id;
      const made = await call(api.post("/review/breach-incidents", body, keyed(v)));
      flash("Incident recorded. Its reporting clocks have started.");
      go(`#/audit/breaches/${enc(made.incident_id)}`);
    },
    async "audit-breach-evidence"(v, d) {
      need(v, ["description", "sha256", "location_ref"]);
      await call(api.post(`/review/breach-incidents/${enc(d.id)}/evidence`, { description: v.description, sha256: v.sha256.toLowerCase(), location_ref: v.location_ref }, keyed(v)));
      flash("Evidence recorded.");
      render();
    },
    async "audit-breach-affected"(v, d) {
      need(v, ["patients"]);
      let patients;
      try { patients = parseAffected(v.patients); } catch (e) { throw bad(e.message); }
      if (!patients.length) throw bad("List at least one patient.");
      await call(api.post(`/review/breach-incidents/${enc(d.id)}/affected`, { patients }));
      flash("Affected patients recorded.");
      render();
    },
    async "audit-breach-delivery"(v, d) {
      need(v, ["patient_id", "outcome", "channel"]);
      const body = { patient_id: v.patient_id, outcome: v.outcome, channel: v.channel };
      if (v.note) body.note = v.note;
      await call(api.post(`/review/breach-incidents/${enc(d.id)}/notice-deliveries`, body));
      flash("Notice outcome recorded.");
      render();
    },
    async "audit-breach-report"(v, d) {
      need(v, ["regime", "content"]);
      let content;
      try { content = parseContent(v.content); } catch (e) { throw bad(e.message); }
      await call(api.post(`/review/breach-incidents/${enc(d.id)}/reports`, { regime: v.regime, content }, keyed(v)));
      flash("Report prepared. A different person decides it.");
      render();
    },
    async "audit-breach-decision"(v, d) {
      need(v, ["decision", "note"]);
      await call(api.post(`/review/breach-reports/${enc(d.id)}/decision`, { decision: v.decision, note: v.note }));
      flash(v.decision === "approved" ? "Approved. Filing it happens outside this system; record it here once it is done." : "Rejected.");
      render();
    },
    async "audit-breach-submission"(v, d) {
      need(v, ["happened_at", "note"]);
      const body = { happened_at: aware(v, "happened_at", true), note: v.note };
      if (v.reference) body.reference = v.reference;
      await call(api.post(`/review/breach-reports/${enc(d.id)}/submission`, body));
      flash("Recorded that it was submitted.");
      render();
    },
    async "audit-breach-acknowledgement"(v, d) {
      need(v, ["happened_at", "reference", "note"]);
      await call(api.post(`/review/breach-reports/${enc(d.id)}/acknowledgement`, { happened_at: aware(v, "happened_at", true), reference: v.reference, note: v.note }));
      flash("Recorded that it was acknowledged.");
      render();
    },

    async "retraction-create"(v) {
      need(v, ["report_id", "reason"]);
      if (typeof globalThis.confirm === "function" && !globalThis.confirm("Retract this released report? It is withdrawn for everyone, it cannot be undone, and every place it went is owed a notice.")) return;
      const body = { reason: v.reason };
      if (v.replacement_report_id) body.replacement_report_id = v.replacement_report_id;
      const made = await call(api.post(`/admin/reports/${enc(v.report_id)}/retraction`, body));
      flash("Report retracted. Its clinical review and notifications are now open.");
      go(`#/retractions/${enc(made.retraction_id)}${qs({ report: v.report_id })}`);
    },
    async "retraction-assign"(v, d) {
      need(v, ["assignee_id"]);
      const body = { assignee_id: v.assignee_id };
      if (v.note) body.note = v.note;
      await call(api.post(`/review/retractions/${enc(d.id)}/review-assignment`, body));
      flash("Reviewer assigned.");
      render();
    },
    async "retraction-complete"(v, d) {
      need(v, ["outcome", "note"]);
      await call(api.post(`/review/retractions/${enc(d.id)}/review-completion`, { outcome: v.outcome, note: v.note }));
      flash("Review outcome recorded.");
      render();
    },
    async "retraction-notification-event"(v, d) {
      need(v, ["event"]);
      if (v.event !== "completed") need(v, ["note"]);
      const body = { event: v.event };
      if (v.note) body.note = v.note;
      await call(api.post(`/review/retraction-notifications/${enc(d.id)}/events`, body));
      flash("Step recorded.");
      render();
    },

    "doc-filter"(v) { go("#/documents" + qs(v)); },
    "doc-check"(v) {
      need(v, ["title", "source_label", "version_label", "language", "text"]);
      state.docDraft = { ...v, chunks: splitChunks(v.text) };
      render();
    },
    async "doc-upload"() {
      const d = state.docDraft;
      if (!d || !d.chunks || !d.chunks.length) throw bad("Check the sections first.");
      // Embeddings are made on GEPER's own servers; the console has none to send, and the server says so when it needs them.
      const chunks = d.chunks.map((c) => ({ heading: c.heading, text: c.text, embedding: null }));
      const made = await call(api.post("/knowledge/documents", { title: d.title, source_label: d.source_label, version_label: d.version_label, language: d.language, chunks }));
      state.docDraft = null;
      flash(`Uploaded as a draft with ${made && made.chunk_count != null ? made.chunk_count : chunks.length} sections. An Approver approves it before staff can find it.`);
      go("#/documents" + qs({ status: "draft" }));
    },
  };

  const actions = {
    async "doc-approve"(d) {
      await call(api.post(`/knowledge/documents/${enc(d.id)}/approve`));
      flash("Document approved. Staff can now find it in search.");
      render();
    },
    async "doc-retire"(d) {
      if (typeof globalThis.confirm === "function" && !globalThis.confirm("Retire this document? It leaves search for everyone. Nothing is deleted.")) return;
      await call(api.post(`/knowledge/documents/${enc(d.id)}/retire`));
      flash("Document retired.");
      render();
    },
  };

  return { screens, handlers, actions };
}
