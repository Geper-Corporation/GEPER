// Screens of the GEPER support console, as pure functions returning HTML, plus the queue's
// sorting and filtering. No DOM and no fetch here, so all of it can be tested with node --test.
import {
  esc, fmtDateTime, fmtBytes, label, qs,
  STATUS_LABELS, STATUS_TONES, CATEGORY_LABELS, PRIORITY_LABELS, PRIORITY_TONES, PRIORITY_RANK, STATUSES,
} from "./util.js";
import { page, notice, badge, empty, table, dl, field, form, section } from "./ui.js";

export const PAGE_SIZE = 50;

// ---------- Queue logic ----------

function time(iso) {
  const t = Date.parse(iso || "");
  return Number.isNaN(t) ? Number.POSITIVE_INFINITY : t;
}

// Urgent first, then high, normal, low; within a priority the ticket left longest without an update first.
export function sortTickets(tickets) {
  return [...(tickets || [])].sort((a, b) => {
    const pa = PRIORITY_RANK[a.priority] ?? 9;
    const pb = PRIORITY_RANK[b.priority] ?? 9;
    if (pa !== pb) return pa - pb;
    const ta = time(a.updated_at);
    const tb = time(b.updated_at);
    if (ta !== tb) return ta - tb;
    return String(a.reference || "").localeCompare(String(b.reference || ""));
  });
}

// The same filters the server applies, applied again to what came back.
// assigned: "me" | "unassigned" | "" (anyone).
export function filterTickets(tickets, { status = "", org_id = "", assigned = "", meId = "" } = {}) {
  return (tickets || []).filter((t) => {
    if (status && t.status !== status) return false;
    if (org_id && t.org_id !== org_id) return false;
    if (assigned === "me" && (!meId || t.assigned_operator_id !== meId)) return false;
    if (assigned === "unassigned" && t.assigned_operator_id) return false;
    return true;
  });
}

// The query the queue sends for a set of filters. The list has no total, so ask for one more than a page.
export function queueQuery(filters, meId) {
  const f = filters || {};
  const offset = Math.max(0, parseInt(f.offset, 10) || 0);
  return qs({
    status: STATUSES.includes(f.status) ? f.status : "",
    org_id: f.org_id || "",
    assigned_to: f.assigned === "me" && meId ? meId : "",
    unassigned: f.assigned === "unassigned" ? "true" : "",
    limit: PAGE_SIZE + 1,
    offset: offset || "",
  });
}

// Hospital choices: every organisation seen so far, by name.
export function hospitalOptions(tickets, known = []) {
  const map = new Map();
  for (const [id, name] of known) if (id) map.set(id, name);
  for (const t of tickets || []) if (t.org_id) map.set(t.org_id, t.organisation_name || t.org_id);
  return [...map.entries()].sort((a, b) => String(a[1]).localeCompare(String(b[1])));
}

// ---------- Labels ----------

export const statusLabel = (s) => label(STATUS_LABELS, s);
export const categoryLabel = (c) => label(CATEGORY_LABELS, c);
export const priorityLabel = (p) => label(PRIORITY_LABELS, p);
export const statusBadge = (s) => badge(statusLabel(s), STATUS_TONES[s] || "muted");
export const priorityBadge = (p) => badge(priorityLabel(p), PRIORITY_TONES[p] || "muted");

// ---------- Sign-in ----------

export function signInHtml({ email = "", error = "" } = {}) {
  const inner =
    notice(error, "danger") +
    field("email", "Email", { type: "email", value: email, required: true, autocomplete: "username" }) +
    field("password", "Password", { type: "password", required: true, autocomplete: "current-password" }) +
    field("totp_code", "Authenticator code", { required: true, autocomplete: "one-time-code", inputmode: "numeric", maxlength: "32", hint: "The 6-digit code from your authenticator app, or one of your backup codes." });
  return `<div class="auth-card">${page("Sign in to GEPER support", form("signin", inner, { submit: "Sign in" }), { lede: "For GEPER platform operators only." })}</div>`;
}

// ---------- Queue ----------

function assignedText(t, meId) {
  if (!t.assigned_operator_id) return "Unassigned";
  if (meId && t.assigned_operator_id === meId) return "You";
  return t.assigned_name || "Another operator";
}

export function queueHtml(me, data, filters = {}, { hospitals = [] } = {}) {
  const meId = me && me.operator_id;
  const raw = (data && Array.isArray(data.tickets) ? data.tickets : []);
  const offset = Math.max(0, parseInt(filters.offset, 10) || 0);
  const hasMore = raw.length > PAGE_SIZE;
  const rows = sortTickets(filterTickets(raw.slice(0, PAGE_SIZE), { ...filters, meId }));

  const statusOpts = [["", "Any status"], ...STATUSES.map((s) => [s, STATUS_LABELS[s]])];
  const orgOpts = [["", "Any hospital"], ...hospitalOptions(raw, hospitals)];
  const assignOpts = [["", "Anyone"], ["me", "Assigned to me"], ["unassigned", "Unassigned"]];
  const filterForm = form("queue-filter",
    field("status", "Status", { options: statusOpts, value: filters.status || "" }) +
    field("org_id", "Hospital", { options: orgOpts, value: filters.org_id || "" }) +
    field("assigned", "Assigned to", { options: assignOpts, value: filters.assigned || "" }),
    { submit: "Show tickets", className: "filters" });

  const cols = [
    { label: "Reference", render: (t) => `<a href="#/tickets/${encodeURIComponent(String(t.ticket_id))}"><code>${esc(t.reference)}</code></a>` },
    { label: "Hospital", render: (t) => esc(t.organisation_name) },
    { label: "Subject", render: (t) => `${esc(t.subject)}${t.has_attachment ? ' <span class="small">(attachment)</span>' : ""}` },
    { label: "Priority", render: (t) => priorityBadge(t.priority) },
    { label: "Status", render: (t) => statusBadge(t.status) },
    { label: "Assigned", render: (t) => esc(assignedText(t, meId)) },
    { label: "Updated", render: (t) => esc(fmtDateTime(t.updated_at)) },
  ];

  const base = { status: filters.status, org_id: filters.org_id, assigned: filters.assigned };
  const hrefFor = (o) => "#/" + qs({ ...base, offset: o || "" });
  const prev = offset > 0 ? `<a class="btn" href="${esc(hrefFor(Math.max(0, offset - PAGE_SIZE)))}">Previous</a>` : "";
  const next = hasMore ? `<a class="btn" href="${esc(hrefFor(offset + PAGE_SIZE))}">Next</a>` : "";
  const pager = prev || next
    ? `<nav class="pager" aria-label="Pages"><span>Tickets ${offset + 1} to ${offset + Math.min(raw.length, PAGE_SIZE)}</span>${prev}${next}</nav>`
    : "";

  const body = filterForm +
    (data && data.error ? notice(data.error, "danger") : "") +
    table(cols, rows, { caption: "Support tickets", emptyText: "No tickets match these filters." }) +
    pager;
  return page("Support tickets", body, { lede: "Tickets raised by hospital administrators. Urgent first, then the longest without an update." });
}

// ---------- Ticket detail ----------

function authorText(m) {
  const name = m.author_name || m.author || "";
  if (m.author_kind === "geper") return name ? `GEPER support (${name})` : "GEPER support";
  return name ? `${name}, hospital administrator` : "Hospital administrator";
}

export function messageHtml(m) {
  const when = `<span class="small">${esc(fmtDateTime(m.created_at))}</span>`;
  if (m.kind === "status_change") {
    return `<li class="msg-event"><p class="msg-head">${when}</p><p class="body-text">${esc(authorText(m))} changed the status from ${esc(statusLabel(m.from_status))} to ${esc(statusLabel(m.to_status))}.</p></li>`;
  }
  return `<li${m.author_kind === "geper" ? ' class="msg-geper"' : ""}><p class="msg-head"><strong>${esc(authorText(m))}</strong>${when}</p><p class="body-text">${esc(m.body)}</p></li>`;
}

export function attachmentHtml(t) {
  const a = t && t.attachment;
  if (!a) return empty("No attachment.");
  const href = `/platform/support/tickets/${encodeURIComponent(String(t.ticket_id))}/attachment`;
  const size = fmtBytes(a.size_bytes);
  return `<p><a href="${esc(href)}" download>${esc(a.file_name || "Attachment")}</a> <span class="small">${esc(a.content_type)}${size ? `, ${esc(size)}` : ""}</span></p>`;
}

export function ticketHtml(me, t, { assignees = [], error = "" } = {}) {
  const meId = me && me.operator_id;
  const id = String(t.ticket_id);
  const closed = t.status === "closed";
  const messages = Array.isArray(t.messages) ? t.messages : [];

  const facts = dl([
    ["Reference", `<code>${esc(t.reference)}</code>`],
    ["Hospital", esc(t.organisation_name)],
    ["Category", esc(categoryLabel(t.category))],
    ["Priority", priorityBadge(t.priority)],
    ["Status", statusBadge(t.status)],
    ["Raised by", esc(t.created_by_name || "Not recorded")],
    ["Raised", esc(fmtDateTime(t.created_at))],
    ["Last update", esc(fmtDateTime(t.updated_at))],
    ["Assigned to", esc(t.assigned_operator_id ? (t.assigned_operator_id === meId ? "You" : t.assigned_name || "Another operator") : "Nobody")],
  ]);

  const thread = messages.length ? `<ol class="thread">${messages.map(messageHtml).join("")}</ol>` : empty("No replies yet.");

  const reply = closed
    ? notice("This ticket is closed. Change its status to reopen it before you reply.", "info")
    : form("reply",
      notice("Your reply goes to the hospital administrator who raised this ticket. Never ask for patient names, MRNs, dates of birth or report contents.", "warn") +
      field("body", "Reply", { type: "textarea", required: true, maxlength: "10000" }),
      { submit: "Send reply", data: { id } });

  const assigneeOpts = [["", "Nobody"], ...assignees.map((a) => [String(a.operator_id), a.display_name])];
  if (t.assigned_operator_id && !assignees.some((a) => String(a.operator_id) === String(t.assigned_operator_id))) {
    assigneeOpts.push([String(t.assigned_operator_id), t.assigned_name || "Current assignee"]);
  }
  const mine = meId && t.assigned_operator_id === meId;
  const assignExtra =
    (meId && !mine ? `<button type="button" class="btn" data-action="assign-me" data-id="${esc(id)}">Assign to me</button>` : "") +
    (t.assigned_operator_id ? `<button type="button" class="btn" data-action="unassign" data-id="${esc(id)}">Unassign</button>` : "");
  const assign = form("assign",
    field("assignee_id", "Assign to", { options: assigneeOpts, value: t.assigned_operator_id || "" }),
    { submit: "Save assignment", data: { id }, extra: assignExtra });

  const statusForm = form("status",
    field("status", "Status", { options: STATUSES.map((s) => [s, STATUS_LABELS[s]]), value: t.status }),
    { submit: "Change status", data: { id } });

  const main =
    section("Description", `<p class="body-text">${esc(t.description)}</p>`) +
    section("Attachment", attachmentHtml(t)) +
    section("Thread", thread) +
    section("Reply to the hospital", reply);
  const side = section("Details", facts) + section("Assignment", assign) + section("Status", statusForm);

  const back = `<a class="btn" href="#/">Back to tickets</a>`;
  return page(t.subject || "Support ticket", notice(error, "danger") + `<div class="two-col"><div>${main}</div><div>${side}</div></div>`,
    { lede: `${t.reference || ""} from ${t.organisation_name || "a hospital"}`, actions: back });
}

export function notFoundHtml(text = "That page was not found.") {
  return page("Not found", `<p>${esc(text)}</p><p><a href="#/">Back to tickets</a></p>`);
}

export function errorHtml(text) {
  return page("Something went wrong", notice(text, "danger") + `<p><a href="#/">Back to tickets</a></p>`);
}
