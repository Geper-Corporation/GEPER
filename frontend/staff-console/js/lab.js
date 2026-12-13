// Lab: sample receipt, QC, QC corrections and analysis requests.
import { esc, fmtDateTime, label, QC_LABELS } from "./util.js";
import { page, table, section, idLink, dl, field, form, notice, badge, pager } from "./ui.js";
import { can } from "./access.js";

export const SAMPLE_TYPES = [["blood", "Blood"], ["saliva", "Saliva"], ["tissue", "Tissue"], ["dna", "Extracted DNA"]];

export function labHtml(me, pageData, query) {
  const filters = `<form data-form="sample-filter" class="inline-form" novalidate>
    ${field("qc_status", "QC", { options: [["", "Any"], ["pending", "QC pending"], ["passed", "QC passed"], ["failed", "QC failed"]], value: query.qc_status || "" })}
    <div class="form-actions"><button class="btn" type="submit">Filter</button></div></form>`;
  const list = table(
    [
      { label: "Sample", render: (s) => idLink("lab/samples", s.sample_id) },
      { label: "Order", render: (s) => idLink("orders", s.order_id) },
      { label: "Type", render: (s) => esc(label(Object.fromEntries(SAMPLE_TYPES), s.type)) },
      { label: "Received", render: (s) => esc(fmtDateTime(s.received_at)) },
      { label: "QC", render: (s) => qcBadge(s.qc_status) },
    ],
    pageData.items,
    { emptyText: "No samples match." },
  );
  return page("Lab samples", filters + list + pager(pageData, (o) => `#/lab?${new URLSearchParams({ ...query, offset: String(o) })}`), {
    lede: can(me, "sample.receive") ? "To receive a sample, open its order and choose Receive sample." : "",
  });
}

export function qcBadge(status) {
  const tone = status === "passed" ? "ok" : status === "failed" ? "danger" : "neutral";
  return badge(label(QC_LABELS, status || "pending"), tone);
}

export function receiveHtml(orderId, { error = "" } = {}) {
  return page("Receive a sample", notice(error, "danger") + `<p>For order ${idLink("orders", orderId)}.</p>` +
    form("sample-receive",
      field("sample_type", "Sample type", { options: SAMPLE_TYPES, required: true }) +
      field("condition_on_receipt", "Condition on arrival", { type: "textarea", hint: "For example, haemolysed, leaking or warm." }),
      { submit: "Record receipt", data: { order: orderId }, cancel: `<a class="btn" href="#/orders/${esc(orderId)}">Cancel</a>` }));
}

// The server decides QC-correction decisions; the UI only hides the buttons from the two people it would refuse.
export function sampleHtml(me, { sample, corrections, analyses }, { error = "", editing = "" } = {}) {
  const facts = dl([
    ["Order", idLink("orders", sample.order_id)],
    ["Type", esc(label(Object.fromEntries(SAMPLE_TYPES), sample.type))],
    ["Received", esc(fmtDateTime(sample.received_at))],
    ["Condition on arrival", esc(sample.condition_on_receipt || "Not recorded")],
    ["QC", qcBadge(sample.qc_status)],
    ["QC recorded", esc(sample.qc_recorded_at ? fmtDateTime(sample.qc_recorded_at) : "Not yet")],
    sample.qc_reason ? ["QC reason", esc(sample.qc_reason)] : null,
  ]);
  const blocks = [];
  if (can(me, "sample.qc") && (!sample.qc_status || sample.qc_status === "pending")) {
    blocks.push(section("Record QC", form("sample-qc",
      field("qc_status", "Result", { options: [["passed", "Passed"], ["failed", "Failed"]], required: true }) +
      field("qc_reason", "Reason", { type: "textarea", hint: "Needed when QC fails." }),
      { submit: "Record QC result", data: { id: sample.sample_id } })));
  }
  const pendingCorrection = (corrections || []).find((c) => !c.decision);
  if (can(me, "sample.qc") && sample.qc_status === "failed" && !pendingCorrection) {
    blocks.push(section("Ask for this QC result to be corrected", `<p>A failed QC result can only change through a request that a different Approver decides.</p>` +
      form("qc-correction", field("reason", "Why the result should change", { type: "textarea", required: true }), { submit: "Send the request", data: { id: sample.sample_id } })));
  }
  if (corrections && corrections.length) {
    blocks.push(section("QC correction history", table(
      [
        { label: "Requested", render: (c) => esc(fmtDateTime(c.requested_at || c.created_at)) },
        { label: "Reason", key: "reason" },
        { label: "Decision", render: (c) => esc(c.decision ? `${c.decision}${c.decision_reason ? `: ${c.decision_reason}` : ""}` : "Waiting for an Approver") },
        {
          label: "",
          render: (c) => {
            if (c.decision || !roleHas(me, "approver")) return "";
            // The history doesn't say who asked or who recorded the failure, so the server's two-person refusal is shown if it applies.
            return `<a class="btn btn-small" href="#/lab/samples/${esc(sample.sample_id)}?decide=${esc(c.request_id)}">Decide</a>`;
          },
        },
      ],
      corrections,
    )));
  }
  if (editing && editing.startsWith("decide:")) {
    const id = editing.slice(7);
    blocks.push(section("Decide the QC correction", form("qc-decision",
      field("decision", "Decision", { options: [["approved", "Approve the correction"], ["rejected", "Reject it"]], required: true }) +
      field("reason", "Reason", { type: "textarea", required: true }),
      { submit: "Record the decision", data: { id, sample: sample.sample_id } })));
  }
  if (analyses !== undefined) blocks.push(analysisSection(me, sample, analyses));
  return page(`Sample ${String(sample.sample_id).slice(0, 8)}`, notice(error, "danger") + facts + blocks.join(""));
}

function roleHas(me, role) {
  return Boolean(me && Array.isArray(me.roles) && me.roles.some((r) => String(r).toLowerCase() === role));
}

export const SYNTHETIC_BANNER = "Synthetic data only. Real patient files must not be sent for analysis until the data-protection decision is made.";

export function analysisStatus(a) {
  const s = String(a.status || "");
  const tone = s === "completed" || s === "accepted" ? "ok" : s === "failed" ? "danger" : "neutral";
  let text = badge(s.replace(/_/g, " ") || "unknown", tone);
  if (a.attempts) text += ` <span class="hint">${esc(a.attempts)} of 8 tries${a.next_attempt_at ? `, next ${esc(fmtDateTime(a.next_attempt_at))}` : ""}</span>`;
  if (a.last_error_code) text += ` <span class="hint">Last error: ${esc(a.last_error_code)}</span>`;
  return text;
}

function analysisSection(me, sample, analyses) {
  const list = analyses && analyses.error
    ? notice(analyses.error, "danger")
    : table(
        [
          { label: "Requested", render: (a) => esc(fmtDateTime(a.requested_at)) },
          { label: "Assembly", key: "assembly" },
          { label: "VCF", render: (a) => `<code class="wrap">${esc(a.vcf_path)}</code>` },
          { label: "Status", render: analysisStatus },
          { label: "Interpretation", render: (a) => (a.interpretation_id ? `<code>${esc(String(a.interpretation_id).slice(0, 8))}</code>` : "Not yet") },
        ],
        (analyses && analyses.items) || analyses || [],
        { emptyText: "No analysis requested yet." },
      );
  const canSend = can(me, "analysis.request") && sample.qc_status === "passed";
  const sendForm = canSend
    ? form("analysis-request",
        field("vcf_path", "VCF file path", { required: true, maxlength: 1024 }) +
        field("assembly", "Reference genome", { options: [["GRCh38", "GRCh38"], ["GRCh37", "GRCh37"]], required: true }) +
        field("sample_ref", "Sample name inside the VCF", { required: true, maxlength: 256 }),
        { submit: "Send for analysis", data: { id: sample.sample_id } })
    : can(me, "analysis.request") ? `<p class="hint">Analysis can be requested once QC has passed.</p>` : "";
  return section("Analysis requests", `<p class="synthetic-banner" role="note">${esc(SYNTHETIC_BANNER)}</p>` + list + sendForm);
}
