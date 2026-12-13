// Worklist, patients and orders. Pure renderers: app.js fetches and passes data in.
import { esc, fmtDate, fmtDateTime, label, ORDER_STATE_LABELS, REPORT_STATE_LABELS, SEX_LABELS, QC_LABELS } from "./util.js";
import { page, table, badge, section, idLink, dl, field, form, notice, empty, pager, link } from "./ui.js";
import { can } from "./access.js";

export function reportStateBadge(row) {
  const parts = [badge(label(REPORT_STATE_LABELS, row.state), row.state === "released" ? "ok" : row.state === "returned" ? "warn" : "neutral")];
  if (row.is_retracted) parts.push(badge("Retracted", "danger"));
  if (row.has_open_disagreement) parts.push(badge("Blocked: open disagreement", "warn"));
  return parts.join(" ");
}

const reportCols = [
  { label: "Report", render: (r) => idLink("reports", r.report_id) },
  { label: "State", render: reportStateBadge },
  { label: "Priority", render: (r) => (r.priority === "urgent" ? badge("Urgent", "danger") : "Routine") },
  { label: "Order", render: (r) => idLink("orders", r.order_id) },
  { label: "Created", render: (r) => esc(fmtDateTime(r.created_at)) },
];

// panels: {awaiting, drafts, returned, samples, awaitingSample, corrected, exceptions, retractions, reconsent}
// Each is either undefined (not shown), {error}, or the API's answer.
export function worklistHtml(me, panels) {
  const out = [];
  const block = (title, p, render) => {
    if (p === undefined) return;
    if (p && p.error) out.push(section(title, notice(p.error, "danger")));
    else out.push(section(title, render(p)));
  };
  block("Waiting for your sign-off", panels.awaiting, (p) => table(reportCols, p.items, { emptyText: "No reports are waiting for you." }));
  block("Drafts to review", panels.drafts, (p) => table(reportCols, p.items, { emptyText: "No draft reports." }));
  block("Returned for changes", panels.returned, (p) => table(reportCols, p.items, { emptyText: "No returned reports." }));
  block("Samples waiting for QC", panels.samples, (p) =>
    table(
      [
        { label: "Sample", render: (s) => idLink("lab/samples", s.sample_id) },
        { label: "Type", key: "type" },
        { label: "Received", render: (s) => esc(fmtDateTime(s.received_at)) },
        { label: "QC", render: (s) => esc(label(QC_LABELS, s.qc_status)) },
      ],
      p.items,
      { emptyText: "No samples are waiting." },
    ),
  );
  block("Orders waiting for a sample", panels.awaitingSample, (p) => table(orderCols, p.items, { emptyText: "No orders are waiting for a sample." }));
  block("Corrected reports for your patients", panels.corrected, (p) => correctedTable(p.items.filter((n) => !n.read)));
  block("Open exceptions", panels.exceptions, (p) => exceptionsTable(p));
  block("Retraction reviews", panels.retractions, (p) =>
    table(
      [
        { label: "Report", render: (r) => idLink("reports", r.report_id) },
        { label: "Status", render: (r) => esc(String(r.status || "").replace(/_/g, " ")) },
        { label: "Retracted", render: (r) => esc(fmtDateTime(r.retracted_at)) },
      ],
      Array.isArray(p) ? p : p.items || [],
      { emptyText: "No open retraction reviews." },
    ),
  );
  block("Consents to renew at adulthood", panels.reconsent, (p) =>
    table(
      [
        { label: "Patient", render: (r) => idLink("patients", r.patient_id) },
        { label: "Consent", render: (r) => esc(r.scope || r.consent_id) },
      ],
      Array.isArray(p) ? p : p.items || [],
      { emptyText: "No consents need renewing." },
    ),
  );
  const body = out.length ? out.join("") : empty("There is nothing for your role on the worklist.");
  return page("Worklist", body, { lede: "What needs you now, at this hospital." });
}

export function correctedTable(items) {
  return table(
    [
      { label: "Order", render: (n) => idLink("orders", n.order_id) },
      { label: "Corrected report", render: (n) => idLink("reports", n.corrected_report_id) },
      { label: "Replaces", render: (n) => idLink("reports", n.original_report_id) },
      { label: "Reason", key: "reason" },
      { label: "Released", render: (n) => esc(fmtDateTime(n.released_at)) },
      {
        label: "",
        render: (n) =>
          n.read ? "Read" : `<button type="button" class="btn btn-small" data-action="mark-corrected-read" data-id="${esc(n.notification_id)}">Mark read</button>`,
      },
    ],
    items,
    { emptyText: "No new corrected reports." },
  );
}

export function exceptionsTable(items) {
  return table(
    [
      { label: "Order", render: (e) => idLink("orders", e.order_id) },
      { label: "Category", render: (e) => esc(String(e.category || "").replace(/_/g, " ")) },
      { label: "What happened", render: (e) => esc(e.error_message || e.reason_code) },
      { label: "Owner", render: (e) => esc(e.owner === "lab_operator" ? "Lab" : "Orderer") },
      { label: "Since", render: (e) => esc(fmtDateTime(e.created_at)) },
      { label: "", render: (e) => `<a class="btn btn-small" href="#/exceptions/${encodeURIComponent(e.id)}">Open</a>` },
    ],
    Array.isArray(items) ? items : [],
    { emptyText: "No open exceptions." },
  );
}

// ---------- Patients ----------

export function patientsHtml(me, pageData, query) {
  const canRegister = can(me, "patient.read") && me && Array.isArray(me.roles) && me.roles.some((r) => String(r).toLowerCase() === "orderer");
  const search = `<form data-form="patient-search" class="inline-form" role="search" novalidate>
      ${field("q", "Name contains", { value: query.q || "", hint: "At least 2 letters." })}
      ${field("mrn", "Hospital record number (MRN)", { value: query.mrn || "" })}
      <div class="form-actions"><button class="btn" type="submit">Search</button></div>
    </form>`;
  const list = table(
    [
      { label: "Name", render: (p) => `<a href="#/patients/${encodeURIComponent(p.patient_id)}">${esc(p.name)}</a>` },
      { label: "Date of birth", render: (p) => esc(fmtDate(p.dob)) },
      { label: "Sex", render: (p) => esc(label(SEX_LABELS, p.sex)) },
      { label: "MRN", render: (p) => (p.mrn ? `<code>${esc(p.mrn)}</code>` : "Not set") },
      { label: "", render: (p) => (p.disabled ? badge("Disabled", "muted") : "") },
    ],
    pageData.items,
    { emptyText: query.q || query.mrn ? "No patient matches that search." : "No patients registered yet." },
  );
  const more = pager(pageData, (o) => `#/patients?${new URLSearchParams({ ...query, offset: String(o) })}`);
  return page("Patients", search + list + more, { actions: canRegister ? `<a class="btn btn-primary" href="#/patients/new">Register a patient</a>` : "" });
}

const SEX_OPTIONS = [["", "Choose"], ["F", "Female"], ["M", "Male"], ["O", "Other"], ["U", "Unknown"]];

export function patientNewHtml({ values = {}, error = "", duplicate = null } = {}) {
  const fields = field("name", "Full name", { value: values.name, required: true, autocomplete: "off" }) +
    field("dob", "Date of birth", { type: "date", value: values.dob, required: true }) +
    field("sex", "Sex", { options: SEX_OPTIONS, value: values.sex, required: true });
  if (duplicate) {
    const cands = duplicate.candidates || [];
    const choose = cands
      .map((c, i) => `<div class="choice"><input type="radio" id="dup-${i}" name="patient_id" value="${esc(c.patient_id)}"${i === 0 ? " checked" : ""}><label for="dup-${i}">Patient ${idLink("patients", c.patient_id)}, registered ${esc(fmtDateTime(c.created_at))}</label></div>`)
      .join("");
    return page(
      "Possible duplicate",
      notice(duplicate.message || "A patient with these details may already be registered.", "warn") +
        `<p>Nothing has been saved yet. Decide whether this is the same person.</p>` +
        section("This is the same person", form("duplicate-resolution", `<fieldset><legend>Existing patient</legend>${choose}</fieldset>${field("reason", "Why you're sure", { type: "textarea", required: true })}${hidden(values)}`, { submit: "Use the existing record" })) +
        section("This is a different person", form("duplicate-registration", `${field("reason", "Why they are different", { type: "textarea", required: true, hint: "For example, a different parent's name or a different address." })}${hidden(values)}`, { submit: "Register as a new patient" })),
    );
  }
  return page("Register a patient", notice(error, "danger") + form("patient-new", fields, { submit: "Register", cancel: `<a class="btn" href="#/patients">Cancel</a>` }));
}

function hidden(values) {
  return ["name", "dob", "sex"].map((k) => `<input type="hidden" name="${k}" value="${esc(values[k] || "")}">`).join("");
}

export function patientHtml(me, { patient, consents, orders }, { error = "", editing = "" } = {}) {
  const isOrderer = can(me, "patient.details.update");
  const head = dl([
    ["Date of birth", esc(fmtDate(patient.dob))],
    ["Sex", esc(label(SEX_LABELS, patient.sex))],
    ["MRN", patient.mrn ? `<code>${esc(patient.mrn)}</code>` : "Not set"],
    ["Registered", esc(fmtDateTime(patient.created_at))],
    patient.disabled ? ["Status", badge("Disabled", "muted")] : null,
  ]);
  const editForms = [];
  if (can(me, "patient.mrn.set") && editing === "mrn") {
    editForms.push(section("Set the hospital record number", form("patient-mrn", field("mrn", "MRN", { value: patient.mrn || "", required: true, maxlength: 64, hint: "1 to 64 letters, digits and . / - _ , starting with a letter or digit. Unique in this hospital." }), { submit: "Save MRN", data: { id: patient.patient_id }, cancel: `<a class="btn" href="#/patients/${esc(patient.patient_id)}">Cancel</a>` })));
  }
  if (isOrderer && editing === "details") {
    editForms.push(section("Correct details", form("patient-details",
      field("name", "Full name", { value: patient.name, required: true }) +
      field("dob", "Date of birth", { type: "date", value: patient.dob, required: true }) +
      field("sex", "Sex", { options: SEX_OPTIONS, value: patient.sex, required: true }) +
      field("reason", "Reason for the correction", { type: "textarea", required: true, hint: "Kept with the earlier values in the patient's history." }),
      { submit: "Save correction", data: { id: patient.patient_id }, cancel: `<a class="btn" href="#/patients/${esc(patient.patient_id)}">Cancel</a>` })));
  }
  if (isOrderer && editing === "consent") {
    editForms.push(section("Record consent", form("consent-new",
      field("scope", "What the patient agreed to", { options: [["testing", "Genetic testing"], ["research", "Research use"]], required: true }) +
      field("supersedes_id", "Replaces an earlier consent", { options: [["", "No"], ...consents.items.filter((c) => c.status === "active").map((c) => [c.consent_id, `${c.scope}, recorded ${fmtDate(c.recorded_at)}`])] }),
      { submit: "Record consent", data: { id: patient.patient_id }, cancel: `<a class="btn" href="#/patients/${esc(patient.patient_id)}">Cancel</a>` })));
  }
  const actions = [
    isOrderer ? `<a class="btn" href="#/patients/${esc(patient.patient_id)}?edit=details">Correct details</a>` : "",
    can(me, "patient.mrn.set") ? `<a class="btn" href="#/patients/${esc(patient.patient_id)}?edit=mrn">${patient.mrn ? "Change MRN" : "Set MRN"}</a>` : "",
    can(me, "order.create") ? `<a class="btn btn-primary" href="#/orders/new?patient=${encodeURIComponent(patient.patient_id)}">New order</a>` : "",
  ].join("");
  const consentTable = table(
    [
      { label: "Scope", key: "scope" },
      { label: "Status", render: (c) => (c.status === "active" ? badge("Active", "ok") : badge(c.status === "withdrawn" ? "Withdrawn" : c.status, "muted")) },
      { label: "Recorded", render: (c) => esc(fmtDateTime(c.recorded_at)) },
      { label: "Withdrawn", render: (c) => esc(c.withdrawn_at ? fmtDateTime(c.withdrawn_at) : "") },
      {
        label: "",
        render: (c) =>
          isOrderer && c.status === "active"
            ? `<button type="button" class="btn btn-small btn-danger" data-action="withdraw-consent" data-id="${esc(c.consent_id)}" data-patient="${esc(patient.patient_id)}">Record withdrawal</button>`
            : "",
      },
    ],
    consents.items,
    { emptyText: "No consent recorded. An order needs an active consent." },
  );
  const consentActions = isOrderer ? `<p><a class="btn" href="#/patients/${esc(patient.patient_id)}?edit=consent">Record consent</a></p>` : "";
  const ordersBlock = orders ? section("Orders", table(orderCols, orders.items, { emptyText: "No orders for this patient." })) : "";
  return page(patient.name, notice(error, "danger") + head + editForms.join("") + section("Consent", consentTable + consentActions) + ordersBlock, { actions });
}

// ---------- Orders ----------

export const orderCols = [
  { label: "Order", render: (o) => idLink("orders", o.order_id) },
  { label: "Patient", render: (o) => idLink("patients", o.patient_id) },
  { label: "State", render: (o) => esc(label(ORDER_STATE_LABELS, o.state)) },
  { label: "Priority", render: (o) => (o.priority === "urgent" ? badge("Urgent", "danger") : "Routine") },
  { label: "Created", render: (o) => esc(fmtDateTime(o.created_at)) },
];

export function ordersHtml(me, pageData, query) {
  const filters = `<form data-form="order-filter" class="inline-form" novalidate>
    ${field("state", "State", { options: [["", "Any"], ...Object.entries(ORDER_STATE_LABELS)], value: query.state || "" })}
    ${field("priority", "Priority", { options: [["", "Any"], ["urgent", "Urgent"], ["routine", "Routine"]], value: query.priority || "" })}
    <div class="form-actions"><button class="btn" type="submit">Filter</button></div></form>`;
  const more = pager(pageData, (o) => `#/orders?${new URLSearchParams({ ...query, offset: String(o) })}`);
  return page("Orders", filters + table(orderCols, pageData.items, { emptyText: "No orders match." }) + more, {
    actions: can(me, "order.create") ? `<a class="btn btn-primary" href="#/patients">New order (choose a patient)</a>` : "",
  });
}

export function orderNewHtml({ patient, tests, consents, values = {}, error = "" }) {
  const active = (consents.items || []).filter((c) => c.status === "active");
  if (!active.length) {
    return page("New order", notice("This patient has no active consent. Record consent before ordering a test.", "warn") + `<p>${link(`#/patients/${patient.patient_id}?edit=consent`, "Record consent")}</p>`);
  }
  const usable = tests.filter((t) => !t.status || t.status === "active");
  const chosen = usable.find((t) => t.test_id === values.test_id) || usable[0];
  const genes = chosen && Array.isArray(chosen.genes) ? chosen.genes : [];
  const body =
    `<p>For ${esc(patient.name)}, born ${esc(fmtDate(patient.dob))}.</p>` +
    notice(error, "danger") +
    form("order-new",
      field("test_id", "Test", { options: usable.map((t) => [t.test_id, `${t.name} (${t.assembly || "assembly not stated"})`]), value: chosen ? chosen.test_id : "", required: true }) +
      `<div class="panel-genes" aria-live="polite"><h2>Genes this report may show</h2><p class="hint">The report is limited to this panel.</p>${genes.length ? `<p class="genes">${genes.map((g) => `<code>${esc(g)}</code>`).join(" ")}</p>` : empty("This test lists no genes.")}</div>` +
      field("consent_id", "Consent", { options: active.map((c) => [c.consent_id, `${c.scope}, recorded ${fmtDate(c.recorded_at)}`]), value: values.consent_id, required: true }) +
      field("required_scope", "Consent scope this test needs", { options: [["testing", "Genetic testing"], ["research", "Research use"]], value: values.required_scope || "testing", required: true }) +
      field("priority", "Priority", { options: [["routine", "Routine"], ["urgent", "Urgent"]], value: values.priority || "routine" }) +
      field("clinical_indication", "Clinical indication", { type: "textarea", value: values.clinical_indication }),
      { submit: "Save as draft", data: { patient: patient.patient_id }, cancel: `<a class="btn" href="#/patients/${esc(patient.patient_id)}">Cancel</a>` });
  return page("New order", body);
}

export function orderHtml(me, { order, reports, exceptions, samples, tests }, { error = "" } = {}) {
  const test = (tests || []).find((t) => t.test_id === order.test_id);
  const facts = dl([
    ["Patient", idLink("patients", order.patient_id)],
    ["Test", esc(test ? test.name : order.test_id)],
    ["State", esc(label(ORDER_STATE_LABELS, order.state))],
    ["Priority", order.priority === "urgent" ? badge("Urgent", "danger") : "Routine"],
    ["Consent scope", esc(order.required_scope)],
    ["Clinical indication", esc(order.clinical_indication || "Not recorded")],
    ["Created", esc(fmtDateTime(order.created_at))],
    ["Placed", esc(order.placed_at ? fmtDateTime(order.placed_at) : "Not yet")],
    order.cancelled_at ? ["Cancelled", esc(fmtDateTime(order.cancelled_at))] : null,
  ]);
  const genes = test && Array.isArray(test.genes) && test.genes.length ? section("Gene panel", `<p class="genes">${test.genes.map((g) => `<code>${esc(g)}</code>`).join(" ")}</p>`) : "";
  const actions = [];
  if (can(me, "order.create") && order.state === "draft") actions.push(`<button type="button" class="btn btn-primary" data-action="place-order" data-id="${esc(order.order_id)}">Place order</button>`);
  if (can(me, "order.cancel") && !["reported", "closed", "cancelled"].includes(order.state)) actions.push(`<a class="btn btn-danger" href="#/orders/${esc(order.order_id)}?cancel=1">Cancel order</a>`);
  if (can(me, "sample.receive") && ["placed", "sample_awaited"].includes(order.state)) actions.push(`<a class="btn btn-primary" href="#/lab/receive/${esc(order.order_id)}">Receive sample</a>`);
  const reportList = reports
    ? section("Reports", table(
        [
          { label: "Report", render: (r) => idLink("reports", r.report_id) },
          { label: "Kind", render: (r) => esc(r.kind === "amendment" ? "Corrected report" : "Report") },
          { label: "State", render: (r) => reportStateBadge(r) + (r.superseded_by ? " " + badge("Replaced by a corrected report", "muted") : "") },
          { label: "Created", render: (r) => esc(fmtDateTime(r.created_at)) },
          { label: "Released", render: (r) => esc(r.released_at ? fmtDateTime(r.released_at) : "") },
        ],
        reports.reports || [],
        { emptyText: "No report yet." },
      ))
    : "";
  const sampleList = samples ? section("Samples", table(
    [
      { label: "Sample", render: (s) => idLink("lab/samples", s.sample_id) },
      { label: "Type", key: "type" },
      { label: "QC", render: (s) => esc(label(QC_LABELS, s.qc_status)) },
      { label: "Received", render: (s) => esc(fmtDateTime(s.received_at)) },
    ], samples.items, { emptyText: "No sample received yet." })) : "";
  const exc = exceptions && exceptions.length ? section("Exceptions", exceptionsTable(exceptions)) : "";
  return page(`Order ${String(order.order_id).slice(0, 8)}`, notice(error, "danger") + facts + genes + sampleList + reportList + exc, { actions: actions.join("") });
}

export function orderCancelHtml(order) {
  return page("Cancel this order?", `<p>The order stays on record as cancelled. An order that has been reported can't be cancelled.</p>` +
    form("order-cancel", field("reason", "Reason", { type: "textarea" }), { submit: "Cancel the order", danger: true, data: { id: order.order_id }, cancel: `<a class="btn" href="#/orders/${esc(order.order_id)}">Keep it</a>` }));
}
