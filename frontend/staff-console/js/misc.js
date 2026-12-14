// Exceptions, knowledge search, corrected-report notices and the person's own account.
import { esc, fmtDateTime } from "./util.js";
import { page, table, section, idLink, dl, field, form, notice, badge, empty } from "./ui.js";
import { can } from "./access.js";
import { exceptionsTable, correctedTable } from "./clinic.js";

export const EXCEPTION_OWNERS = [["orderer", "Orderer"], ["lab_operator", "Lab"]];

export function exceptionsHtml(items, owner, { error = "" } = {}) {
  const pick = `<form data-form="exception-filter" class="inline-form" novalidate>${field("owner", "Owned by", { options: EXCEPTION_OWNERS, value: owner })}<div class="form-actions"><button class="btn" type="submit">Show</button></div></form>`;
  return page("Exceptions", notice(error, "danger") + pick + exceptionsTable(items), { lede: "Checks that failed and need someone to retry or accept them." });
}

export function exceptionHtml(me, ex, { error = "" } = {}) {
  const facts = dl([
    ["Order", idLink("orders", ex.order_id)],
    ["Category", esc(String(ex.category || "").replace(/_/g, " "))],
    ["What happened", esc(ex.error_message || ex.reason_code)],
    ["Status", badge(ex.status, ex.status === "open" ? "warn" : "neutral")],
    ["Since", esc(fmtDateTime(ex.created_at))],
    ex.last_resolved_at ? ["Last action", esc(`${ex.resolution_action || ""} on ${fmtDateTime(ex.last_resolved_at)}${ex.resolution_note ? `: ${ex.resolution_note}` : ""}`)] : null,
  ]);
  const resolvable = ["open", "escalated"].includes(ex.status);
  const act = resolvable
    ? section("Act on it", form("exception-resolve",
        field("resolution_action", "Action", { options: [["retry_check", "Retry the check"], ["accept_failure", "Accept the failure"]], required: true }) +
        field("resolution_note", "Note", { type: "textarea", required: true, hint: "Your name is recorded with this automatically." }),
        { submit: "Record the action", data: { id: ex.id, order: ex.order_id } }))
    : "";
  const events = section("Events", table([
    { label: "When", render: (e) => esc(fmtDateTime(e.timestamp)) },
    { label: "Action", render: (e) => esc(String(e.action || "").replace(/_/g, " ")) },
    { label: "Note", render: (e) => esc(e.action_note || "") },
  ], ex.events || [], { emptyText: "No events yet." }));
  return page("Exception", notice(error, "danger") + facts + act + events);
}

export function knowledgeHtml(me, { query = "", results = null, error = "" } = {}) {
  const box = form("knowledge-search", field("search_text", "Search the hospital's approved procedures", { value: query, required: true, maxlength: 500, hint: "2 to 500 characters. Procedure documents only; no patient data." }), { submit: "Search" });
  let body = "";
  if (error) body = notice(error, "danger");
  else if (results) {
    body = results.length
      ? `<ol class="results">${results.map((r) => `<li><h3>${esc(r.title)} <span class="hint">${esc(r.version_label || "")}</span></h3>${r.heading ? `<p class="hint">${esc(r.heading)}</p>` : ""}<p>${esc(r.text)}</p></li>`).join("")}</ol>`
      : empty("No approved document matches that search.");
  }
  const soma = can(me, "knowledge.search") ? `<p>For a conversation or voice, <a href="/soma" target="_blank" rel="noopener">open the Soma assistant</a> in a new tab. It uses the same sign-in.</p>` : "";
  return page("Knowledge", box + body + soma);
}

export function correctedHtml(pageData) {
  return page("Corrected reports", correctedTable(pageData.items || []), { lede: "Reports on your orders that a corrected report has replaced." });
}

export function accountHtml(me, { identity = null, error = "", ok = "" } = {}) {
  const ident = identity && !identity.error
    ? dl([["Printed name", esc(identity.full_name)], ["Registration number", esc(identity.registration_number)], ["Hospital", esc(identity.hospital)]])
    : notice(identity && identity.error ? identity.error : "Your signing details are not set. An administrator sets them.", "warn");
  const showIdent = can(me, "report.approve") ? section("Signing details", `<p class="hint">These print on reports you sign.</p>${ident}`) : "";
  return page("Your account", notice(ok, "ok") + notice(error, "danger") +
    dl([["Roles", esc((me.roles || []).join(", ") || "None")]]) + showIdent +
    section("Change password", form("own-password",
      field("current_password", "Current password", { type: "password", required: true, autocomplete: "current-password" }) +
      field("new_password", "New password", { type: "password", required: true, autocomplete: "new-password" }) +
      field("confirm_password", "New password again", { type: "password", required: true, autocomplete: "new-password" }),
      { submit: "Change password" })));
}
