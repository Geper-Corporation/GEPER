// Reports: list, interpretation, sign-off, final report, corrections and history.
// The document shown is parsed from document_canonical, the same text whose hash is signed.
import { esc, fmtDateTime, label, REPORT_STATE_LABELS, isDraftState } from "./util.js";
import { page, table, section, idLink, dl, field, form, notice, badge, pager, draftBanner, empty } from "./ui.js";
import { can } from "./access.js";
import { reportStateBadge } from "./clinic.js";
import { parseCanonical, variantsOf, notAssessedOf, qcOf, modelsOf, runOf, overridesByVariant, evidenceStatus, CLASSIFICATIONS, sameVariantKey } from "./report.js";

// Owner's choice (13 Dec 2026): word the seal for the patient-summary switch being OFF until the first hospital decides.
// Flip to true when the deployment shows sealed summaries to patients.
export const PATIENT_SUMMARY_SHOWN_TO_PATIENTS = false;
export const SIGNOFF_WATERMARK = "Sign-off is pending review before real use. Do not rely on it for patient care yet.";

export function reportsHtml(me, pageData, query) {
  const filters = `<form data-form="report-filter" class="inline-form" novalidate>
    ${field("state", "State", { options: [["", "Any"], ...Object.entries(REPORT_STATE_LABELS)], value: query.state || "" })}
    ${can(me, "report.approve") ? field("awaiting_my_approval", "Show", { options: [["", "All reports"], ["true", "Only those waiting for me"]], value: query.awaiting_my_approval || "" }) : ""}
    <div class="form-actions"><button class="btn" type="submit">Filter</button></div></form>`;
  const list = table(
    [
      { label: "Report", render: (r) => idLink("reports", r.report_id) },
      { label: "State", render: reportStateBadge },
      { label: "Priority", render: (r) => (r.priority === "urgent" ? badge("Urgent", "danger") : "Routine") },
      { label: "Order", render: (r) => idLink("orders", r.order_id) },
      { label: "Patient", render: (r) => (r.patient_id ? idLink("patients", r.patient_id) : "Hidden for your role") },
      { label: "Created", render: (r) => esc(fmtDateTime(r.created_at)) },
    ],
    pageData.items,
    { emptyText: "No reports match." },
  );
  return page("Reports", filters + list + pager(pageData, (o) => `#/reports?${new URLSearchParams({ ...query, offset: String(o) })}`));
}

// ---------- Report header and revision banners ----------

export function revisionBanners(revision, ids = {}) {
  const r = revision && typeof revision === "object" ? revision : {};
  const out = [];
  if (r.retracted) out.push(notice(`This report was retracted on ${fmtDateTime(r.retracted.retracted_at)}. Reason: ${r.retracted.reason || "not recorded"}. Do not act on it.`, "danger"));
  if (r.superseded_by) out.push(`<p class="notice notice-warn">Replaced by a corrected report: ${idLink("reports", r.superseded_by.amendment_report_id)}. The original is kept for the record.</p>`);
  if (r.amends) out.push(`<p class="notice notice-info">Corrected report. It replaces ${idLink("reports", r.amends.original_report_id)}. Reason: ${esc(r.amends.reason || "not recorded")}.</p>`);
  if (r.reanalysis_of) out.push(notice("This report comes from a re-analysis of earlier data.", "info"));
  if (r.reanalysed_since) out.push(notice("The data has been re-analysed since this report was made.", "warn"));
  return out.join("");
}

export const REPORT_TABS = [
  ["review", "Interpretation"],
  ["signoff", "Sign-off"],
  ["final", "Final report"],
  ["history", "History"],
];

export function tabsFor(me) {
  return REPORT_TABS.filter(([id]) => {
    if (id === "review") return can(me, "report.document.read");
    if (id === "signoff") return can(me, "report.approve");
    if (id === "final") return can(me, "report.finalise") || can(me, "report.release") || can(me, "report.read");
    return can(me, "report.read") || can(me, "report.document.read");
  });
}

export function reportShell(me, reportId, status, revision, tab, body) {
  const nav = tabsFor(me)
    .map(([id, text]) => `<a href="#/reports/${esc(reportId)}/${id}"${id === tab ? ' aria-current="page"' : ""}>${esc(text)}</a>`)
    .join("");
  const head = status
    ? `<p class="report-state">${reportStateBadge(status)}${status.created_at ? ` <span class="hint">Created ${esc(fmtDateTime(status.created_at))}</span>` : ""}</p>`
    : "";
  const marked = status ? isDraftState(status.state) : true;
  return page(`Report ${String(reportId).slice(0, 8)}`, head + revisionBanners(revision) + `<nav class="tabs" aria-label="Report sections">${nav}</nav>` + body, { draft: marked });
}

// ---------- Document rendering (shared by Interpretation and Sign-off) ----------

function statusChip(s) {
  return `<span class="evidence evidence-${esc(s.tone)}" title="${esc(s.note)}">${esc(s.label)}</span>`;
}

function criteriaList(title, items, emptyText) {
  if (!items.length) return `<div class="criteria"><h4>${esc(title)}</h4><p class="hint">${esc(emptyText)}</p></div>`;
  return `<div class="criteria"><h4>${esc(title)}</h4><ul>${items
    .map((c) => `<li><code>${esc(c.code)}</code>${c.strength ? ` <span class="hint">${esc(String(c.strength).replace(/_/g, " "))}</span>` : ""}${c.category ? ` <span class="hint">(${esc(String(c.category).replace(/_/g, " "))})</span>` : ""}${c.rationale ? `<div class="rationale">${esc(c.rationale)}</div>` : ""}</li>`)
    .join("")}</ul></div>`;
}

export function variantCard(v, override) {
  const a = v.acmg;
  const title = `${a.gene ? `${esc(a.gene)} ` : ""}<code>${esc(v.key || "variant without coordinates")}</code>`;
  const engineClass = a.classification ? esc(a.classification) : "Not classified";
  const overrideLine = override
    ? `<p class="override">Doctor's override: <strong>${esc(override.classification || override.new_classification || "")}</strong>${override.carried_over_from_claim_id ? " " + badge("Carried over from the previous report: reconfirm", "warn") : ""}${override.reason ? `<br><span class="hint">Reason: ${esc(override.reason)}</span>` : ""}</p>`
    : "";
  const alleles = v.alleles.length
    ? `<ul class="alleles">${v.alleles.map((x) => `<li>${esc(x.sample)}: ${statusChip(x.status)}${x.status.key === "found" && x.value !== null ? ` ${esc((x.value * 100).toFixed(1))}% (${esc(x.altDepth ?? "?")} of ${esc(x.depth ?? "?")} reads)` : ""}${x.reason ? ` <span class="hint">${esc(x.reason)}</span>` : ""}</li>`).join("")}</ul>`
    : `<p class="hint">Allele fraction: ${statusChip(evidenceStatus(undefined))}</p>`;
  const notEval = a.notEvaluated.length || a.notEvaluatedCount === null ? a.notEvaluated : [];
  return `<article class="variant" aria-label="Variant ${esc(v.key || v.index + 1)}">
    <header><h3>${title}</h3><p class="classification">Engine classification: <strong>${engineClass}</strong>${a.points && a.points.net !== null ? ` <span class="hint">${esc(a.points.net)} points${a.points.band ? `, ${esc(a.points.band)}` : ""}</span>` : ""}</p>${overrideLine}</header>
    ${dl([
      ["Zygosity", esc(v.zygosity)],
      ["Filter", esc(v.filter || "Not recorded")],
      ["Type", esc(v.type || "Not recorded")],
    ])}
    <div class="alleles-wrap"><h4>Allele fraction</h4>${alleles}</div>
    <div class="criteria-grid">
      ${criteriaList("Criteria met", a.triggered, "None met.")}
      ${criteriaList("Criteria checked and not met", a.notTriggered, "None listed.")}
      ${criteriaList("Criteria not evaluated", notEval, a.notEvaluatedCount ? `${a.notEvaluatedCount} not evaluated; the document doesn't list them.` : "None listed.")}
    </div>
    ${a.reviewReasons.length ? `<p class="notice notice-warn">Needs review: ${a.reviewReasons.map(esc).join("; ")}</p>` : ""}
    ${a.summary ? `<p class="summary">${esc(a.summary)}</p>` : ""}
    ${v.errors.length ? notice(`Problems while analysing this variant: ${v.errors.join("; ")}`, "danger") : ""}
  </article>`;
}

export function documentHtml(doc, overrides) {
  const d = parseCanonical(doc && doc.document_canonical);
  if (!d) return notice("The report document could not be read.", "danger");
  const scope = doc.report_scope && typeof doc.report_scope === "object" ? doc.report_scope : {};
  const genes = Array.isArray(scope.genes) ? scope.genes : [];
  const run = runOf(d);
  const qc = qcOf(d);
  const na = notAssessedOf(d);
  const models = modelsOf(d);
  const variants = variantsOf(d);
  const ov = overrides || new Map();
  const findOverride = (v) => {
    for (const [k, c] of ov) if (v.key && sameVariantKey(k, v.key)) return c;
    return null;
  };
  const scopeBlock = section("Ordered panel", `<p>This report is limited to the ordered test${scope.test_name || scope.name ? `, <strong>${esc(scope.test_name || scope.name)}</strong>` : ""}. Variants outside it are not shown.</p>${genes.length ? `<p class="genes">${genes.map((g) => `<code>${esc(g)}</code>`).join(" ")}</p>` : ""}${scope.statement ? `<p class="hint">${esc(scope.statement)}</p>` : ""}`);
  const runBlock = section("Run", dl([
    ["Run complete", run.complete ? "Yes" : badge("No", "warn")],
    ["Run status", esc(run.status || "Not recorded")],
    ["Reference genome", esc(run.assembly || "Not recorded")],
    run.findings ? ["Findings", esc(run.findings.statement || String(run.findings.category || "").replace(/_/g, " "))] : null,
    ["QC overall", esc(qc.overall || "Not recorded")],
  ]) + (qc.metrics.length ? table([
    { label: "QC measure", render: (m) => esc(m.name.replace(/_/g, " ")) },
    { label: "Status", render: (m) => statusChip(m.status) },
    { label: "Value", render: (m) => esc(m.status.key === "found" ? m.value : "") },
    { label: "Note", render: (m) => esc(m.reason || "") },
  ], qc.metrics) : ""));
  const variantBlock = section(`Variants (${variants.length})`, variants.length ? variants.map((v) => variantCard(v, findOverride(v))).join("") : empty("No variants in the ordered panel."));
  const naBlock = na
    ? section("Not assessed", `<p>${esc(na.total)} call${na.total === 1 ? "" : "s"} could not be made by the sequencer. These are not negative results.</p>` + table([
        { label: "Variant", render: (c) => `<code>${esc(c.key || "")}</code>` },
        { label: "Zygosity", render: (c) => esc(c.zygosity) },
        { label: "Filter", render: (c) => esc(c.filter || "") },
        { label: "Why", render: (c) => esc(c.reasons.join(", ").replace(/_/g, " ")) },
      ], na.calls) + (na.truncated ? `<p class="hint">Only the first ${esc(na.calls.length)} are listed.</p>` : ""))
    : "";
  const modelBlock = models.length ? section("Prediction models", table([
    { label: "Model", key: "name" },
    { label: "Status", render: (m) => esc(m.status.replace(/_/g, " ")) },
    { label: "Note", render: (m) => esc(m.reason || "") },
  ], models)) : "";
  return scopeBlock + runBlock + variantBlock + naBlock + modelBlock;
}

// ---------- Interpretation (Interpreter) ----------

export function interpretationHtml(me, doc, { history = null, error = "" } = {}) {
  const ov = overridesByVariant(doc.claims);
  const editable = can(me, "report.document.read") && ["draft", "returned"].includes(doc.state) && roleIs(me, "interpreter");
  const lastReturn = history && Array.isArray(history.returns) && history.returns.length ? history.returns[history.returns.length - 1] : null;
  const returned = doc.state === "returned" && lastReturn
    ? `<div class="notice notice-warn"><p><strong>Returned by the Approver.</strong> ${esc(lastReturn.reason || "")}</p><p>Required corrections: ${esc(lastReturn.required_corrections || "")}</p><p>Record at least one new review before you submit again.</p></div>`
    : "";
  const variants = variantsOf(parseCanonical(doc.document_canonical) || {});
  const variantOptions = variants.filter((v) => v.key).map((v) => [v.key, `${v.acmg.gene ? v.acmg.gene + " " : ""}${v.key} (${v.acmg.classification || "not classified"})`]);
  const forms = editable
    ? section("Your review", `<div class="two-col">
        ${form("concurrence", field("reason", "Why you agree with the engine's classification", { type: "textarea", required: true }), { submit: "Record agreement", data: { id: doc.report_id, interpretation: doc.interpretation_id } })}
        ${variantOptions.length ? form("disagreement",
          field("variant_key", "Variant", { options: variantOptions, required: true }) +
          field("new_classification", "Your classification", { options: CLASSIFICATIONS, required: true }) +
          field("reason", "Reason", { type: "textarea", required: true, hint: "Shown to the Approver, who must resolve it before sign-off." }),
          { submit: "Record override", data: { id: doc.report_id, interpretation: doc.interpretation_id } }) : ""}
      </div>
      <p><button type="button" class="btn btn-primary" data-action="submit-report" data-id="${esc(doc.report_id)}">Submit for sign-off</button></p>`)
    : "";
  return notice(error, "danger") + returned + claimsSection(doc.claims) + forms + documentHtml(doc, ov);
}

function roleIs(me, role) {
  return Boolean(me && Array.isArray(me.roles) && me.roles.some((r) => String(r).toLowerCase() === role));
}

export function claimsSection(claims) {
  const live = (claims || []).filter((c) => !c.tombstoned);
  if (!live.length) return "";
  return section("Reviews recorded", table([
    { label: "Kind", render: (c) => esc(c.claim_type === "disagree" ? "Override" : c.claim_type === "concur" ? "Agreement" : c.claim_type) },
    { label: "Variant", render: (c) => (c.variant_key ? `<code>${esc(c.variant_key)}</code>` : "Whole report") },
    { label: "Classification", render: (c) => esc(c.classification || "") },
    { label: "Reason", key: "reason" },
    { label: "When", render: (c) => esc(fmtDateTime(c.timestamp)) },
  ], live));
}

// ---------- Sign-off (Approver) ----------

// binding: result of verifyBinding(); disagreements: GET /disagreements; identity: GET /auth/me/signing-identity result or {error}
export function signoffHtml(me, doc, { binding, disagreements = [], identity = null, revision = null, error = "" } = {}) {
  const parts = [`<p class="watermark" role="note">${esc(SIGNOFF_WATERMARK)}</p>`, notice(error, "danger")];
  const blockers = [];
  if (identity && identity.error) blockers.push(identity.error);
  if (doc.state !== "under_review") blockers.push(`This report is ${label(REPORT_STATE_LABELS, doc.state).toLowerCase()}, so it can't be signed now.`);
  if (doc.prepared_by_me) {
    blockers.push(revision && revision.amends
      ? "You started this corrected report, so a different Approver must sign it."
      : "You prepared this report or recorded a review on it, so a different Approver must sign it.");
  }
  const open = Array.isArray(disagreements) ? disagreements : [];
  if (open.length) blockers.push(`${open.length} open override${open.length === 1 ? "" : "s"} must be acknowledged and resolved first.`);
  if (!binding) blockers.push("Checking that the document on screen matches what you'd sign.");
  else if (!binding.documentOk || !binding.claimsOk) blockers.push(binding.reason);
  if (blockers.length) parts.push(`<div class="notice notice-warn"><p><strong>Approval is not available yet.</strong></p><ul>${blockers.map((b) => `<li>${esc(b)}</li>`).join("")}</ul></div>`);
  else parts.push(notice("The document on screen matches its signed hash.", "ok"));

  if (open.length) {
    parts.push(section("Open overrides", open.map((d) => disagreementRow(me, doc, d)).join("")));
  }
  const canAct = doc.state === "under_review" && can(me, "report.approve");
  if (canAct) {
    const approve = blockers.length
      ? `<button type="button" class="btn btn-primary" disabled>Approve and sign</button>`
      : `<button type="button" class="btn btn-primary" data-action="approve-report" data-id="${esc(doc.report_id)}">Approve and sign</button>`;
    parts.push(section("Decision", `<p>Signing confirms you read the document below, which is limited to the ordered panel.</p><p>${approve}</p>` +
      `<details><summary>Return it for changes instead</summary>${form("return-report",
        field("reason", "Reason", { type: "textarea", required: true }) + field("required_corrections", "What needs to change", { type: "textarea", required: true }),
        { submit: "Return for changes", danger: true, data: { id: doc.report_id } })}</details>`));
  }
  parts.push(claimsSection(doc.claims));
  parts.push(documentHtml(doc, overridesByVariant(doc.claims)));
  return parts.join("");
}

function disagreementRow(me, doc, d) {
  const mine = me && d.raised_by === me.user_id;
  const action = mine
    ? `<p class="hint">You raised this override, so a different Approver must resolve it.</p>`
    : !d.acknowledged
      ? form("acknowledge", field("note", "Note", { type: "textarea", required: true }), { submit: "Acknowledge", data: { id: d.claim_id, report: doc.report_id } })
      : form("resolve",
          field("outcome", "Outcome", { options: [["upheld", "Uphold the override"], ["rejected", "Reject it (keep the engine's classification)"], ["withdrawn", "Withdrawn by its author"]], required: true }) +
          field("note", "Note", { type: "textarea", required: true }),
          { submit: "Resolve", data: { id: d.claim_id, report: doc.report_id } });
  return `<div class="disagreement"><p><code>${esc(d.variant_key || "")}</code> to <strong>${esc(d.classification || "")}</strong>, raised ${esc(fmtDateTime(d.raised_at))}${d.carried_over_from_claim_id ? " " + badge("Carried over from the previous report: reconfirm", "warn") : ""} ${d.acknowledged ? badge("Acknowledged", "neutral") : ""}</p>${action}</div>`;
}

// ---------- Final report, release and corrections ----------

export function finalHtml(me, status, { renderer = null, summary = null, record = null, error = "" } = {}) {
  const parts = [notice(error, "danger")];
  const approved = status && status.state === "approved";
  const released = status && status.state === "released";
  if (!approved && !released) {
    parts.push(empty("The final report is made after sign-off."));
    return parts.join("");
  }
  if (summary && !summary.error) {
    const sealed = summary.sealed === true;
    const seal = sealed
      ? `<p>${badge("Sealed", "ok")} ${summary.sealed_at ? esc(fmtDateTime(summary.sealed_at)) : ""}</p>`
      : can(me, "patient_summary.seal") && approved
        ? `<p><button type="button" class="btn" data-action="seal-summary" data-id="${esc(status.report_id)}">${PATIENT_SUMMARY_SHOWN_TO_PATIENTS ? "Seal the summary for the patient" : "Seal the summary (kept on record)"}</button></p>`
        : "";
    parts.push(section("Patient summary", `<p class="hint">${PATIENT_SUMMARY_SHOWN_TO_PATIENTS ? "Once sealed, the patient sees this summary in the portal after release." : "Patients don't see summaries at this hospital yet. Sealing keeps the summary on record."}</p>` +
      `<pre class="summary-body">${esc(typeof summary.body === "string" ? summary.body : JSON.stringify(summary.body, null, 2))}</pre>` + seal));
  }
  if (record && !record.error && record.report_id) {
    const dl1 = (kind, name) => `<a class="btn" href="/review/reports/${encodeURIComponent(status.report_id)}/final-report/${kind}" download>${esc(name)}</a>`;
    parts.push(section("Signed files", dl([
      ["Generated", esc(fmtDateTime(record.rendered_at))],
      ["Renderer", esc(record.renderer_version || "Not recorded")],
      ["Full report SHA-256", `<code class="wrap">${esc(record.full_pdf_sha256 || "")}</code>`],
    ]) + `<p>${dl1("full-pdf", "Full report (PDF)")} ${dl1("short-pdf", "Short report (PDF)")} ${dl1("results-json", "Results (JSON)")}</p>` +
      `<p class="hint">Where an override changed a classification, the PDFs leave out the engine's summary rows and print both classes.</p>`));
  } else if (approved && can(me, "report.finalise")) {
    const ready = renderer && renderer.available === true;
    parts.push(section("Signed files", ready
      ? `<p><button type="button" class="btn btn-primary" data-action="finalise-report" data-id="${esc(status.report_id)}">Generate the signed report</button></p>`
      : notice("The report renderer isn't available right now, so the signed report can't be generated.", "warn")));
  }
  if (approved && can(me, "report.release") && record && record.report_id) {
    parts.push(section("Release", `<p>Release sends the report to the patient portal. It can't be undone; a later change needs a corrected report.</p><p><button type="button" class="btn btn-primary" data-action="release-report" data-id="${esc(status.report_id)}">Release the report</button></p>`));
  }
  if ((approved || released) && can(me, "report.amend") && !status.is_retracted) {
    parts.push(section("Correct this report", `<p>A corrected report is a new report that goes through review and sign-off again. The original is kept and marked as replaced, and the ordering doctor is told. Upheld overrides are carried over for a different Approver to reconfirm.</p>` +
      `<details><summary>Start a corrected report</summary>${form("amend-report", field("reason", "What is being corrected and why", { type: "textarea", required: true }), { submit: "Start a corrected report", data: { id: status.report_id } })}</details>`));
  }
  return parts.join("");
}

export function historyHtml(history) {
  if (!history || history.error) return notice(history && history.error ? history.error : "No history.", history && history.error ? "danger" : "info");
  const events = [];
  for (const c of history.claims || []) events.push({ at: c.recorded_at, what: `${c.action || "Review"}${c.reason ? `: ${c.reason}` : ""}`, who: c.actor_id });
  for (const r of history.resolutions || []) events.push({ at: r.recorded_at, what: `Override ${r.outcome || r.action || "acknowledged"}${r.note ? `: ${r.note}` : ""}`, who: r.actor_id });
  for (const r of history.returns || []) events.push({ at: r.returned_at, what: `Returned: ${r.reason || ""}. Required: ${r.required_corrections || ""}`, who: r.returned_by });
  events.sort((a, b) => String(b.at).localeCompare(String(a.at)));
  return section("Review history", table([
    { label: "When", render: (e) => esc(fmtDateTime(e.at)) },
    { label: "What", render: (e) => esc(e.what) },
    { label: "Who", render: (e) => `<code>${esc(String(e.who || "").slice(0, 8))}</code>` },
  ], events, { emptyText: "Nothing recorded yet." }));
}
