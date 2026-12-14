// GEPER staff console: DOM mount, hash router, data loading and form handling.
// Everything that decides what to show lives in the pure modules; this file only
// fetches, mounts HTML and turns form submits into API calls.
import { createClient, ApiError } from "./api.js";
import { qs, esc } from "./util.js";
import { visibleSections, can, roleLabel } from "./access.js";
import { notice } from "./ui.js";
import { icon } from "./icons.js";
import * as signin from "./signin.js";
import * as clinic from "./clinic.js";
import * as lab from "./lab.js";
import * as review from "./review.js";
import * as misc from "./misc.js";
import * as admin from "./admin.js";
import * as compliance from "./compliance.js";
import { verifyBinding, overridesByVariant } from "./report.js";

const state = { me: null, identity: null, flash: null, pending: null, returnTo: null, doc: null };
const api = createClient({ onUnauthorised: () => toSignIn() });

const $main = () => document.getElementById("main");
const $nav = () => document.getElementById("nav");

function mount(html) {
  const el = $main();
  el.innerHTML = (state.flash ? notice(state.flash.text, state.flash.tone) : "") + html;
  state.flash = null;
  const h = el.querySelector("h1");
  if (h) { h.setAttribute("tabindex", "-1"); h.focus({ preventScroll: false }); }
  document.title = `${h ? h.textContent : "GEPER Labs"} | GEPER Labs Clinical staff`;
}

function flash(text, tone = "ok") { state.flash = { text, tone }; }

function route() {
  const raw = location.hash.replace(/^#/, "") || "/";
  const [path, query = ""] = raw.split("?");
  return { parts: path.split("/").filter(Boolean).map(decodeURIComponent), query: Object.fromEntries(new URLSearchParams(query)) };
}

function go(hash) {
  if (location.hash === hash) render();
  else location.hash = hash;
}

function toSignIn() {
  state.me = null;
  const r = location.hash;
  if (r && !r.startsWith("#/signin") && !r.startsWith("#/enrol")) state.returnTo = r;
  renderNav();
  go("#/signin");
}

function msg(e) { return e instanceof ApiError ? e.message : "Something went wrong. Try again."; }

async function soft(p) {
  try { return await p; } catch (e) { if (e instanceof ApiError && e.status === 401) throw e; return { error: msg(e) }; }
}

// Sidebar groups. A section not listed here falls into the last group, so a new
// section in access.js still shows up without touching this file.
const NAV_GROUPS = [
  ["Clinical work", ["worklist", "patients", "orders", "lab", "reports", "corrected", "exceptions"]],
  ["Knowledge", ["knowledge", "soma", "documents", "retractions"]],
  ["Hospital", ["admin", "audit", "support"]],
];

function navItem(s, current) {
  if (s.external) return `<li><a href="${esc(s.href)}" target="_blank" rel="noopener">${icon(s.id)}${esc(s.label)}<span class="nav-ext" aria-hidden="true">↗</span><span class="visually-hidden"> (opens in a new tab)</span></a></li>`;
  return `<li><a href="#/${s.id === "worklist" ? "" : s.id}"${s.id === current ? ' aria-current="page"' : ""}>${icon(s.id)}${esc(s.label)}</a></li>`;
}

function renderNav() {
  const nav = $nav();
  document.body.classList.toggle("signed-in", Boolean(state.me));
  if (!state.me) { nav.innerHTML = ""; nav.hidden = true; return; }
  nav.hidden = false;
  const current = route().parts[0] || "worklist";
  const visible = visibleSections(state.me);
  const known = new Set(NAV_GROUPS.flatMap(([, ids]) => ids));
  const groups = NAV_GROUPS.map(([label, ids], i) => {
    const last = i === NAV_GROUPS.length - 1;
    const items = visible.filter((s) => ids.includes(s.id) || (last && !known.has(s.id)));
    return items.length ? `<p class="nav-group">${esc(label)}</p><ul>${items.map((s) => navItem(s, current)).join("")}</ul>` : "";
  }).join("");
  const roles = (state.me.roles || []).map(roleLabel).filter(Boolean).join(", ");
  nav.innerHTML = `<div class="nav-sections">${groups}</div><div class="nav-account">${roles ? `<p class="nav-who"><span class="visually-hidden">Signed in as </span>${esc(roles)}</p>` : ""}<ul><li><a href="#/account"${current === "account" ? ' aria-current="page"' : ""}>${icon("account")}Your account</a></li><li><button type="button" class="link-button" data-action="sign-out">${icon("sign-out")}Sign out</button></li></ul></div>`;
}

async function loadMe() {
  try {
    state.me = await api.get("/auth/me/roles");
    return "ok";
  } catch (e) {
    if (e instanceof ApiError && e.code === "password_change_required") return "password";
    if (e instanceof ApiError && e.status === 401) return "signin";
    throw e;
  }
}

// ---------- Screens ----------

const screens = {
  async signin() {
    // Ask the server first: outside the hospital's allowed networks sign-in is refused anyway,
    // so say so plainly instead of offering a form that can't work.
    const net = await api.get("/auth/staff-network").catch((e) => (e instanceof ApiError && e.status === 403 ? { allowed: false, code: e.code } : null));
    if (net && net.allowed === false) return mount(signin.networkBlockedHtml(net.code));
    mount(signin.credentialsHtml({ email: state.pending && state.pending.email }));
  },
  async enrol() { mount(signin.enrolStartHtml({ email: state.pending && state.pending.email })); },
  async password() { mount(signin.passwordChangeHtml()); },

  async worklist() {
    const me = state.me;
    const p = {};
    const jobs = [];
    const add = (key, cond, fn) => { if (cond) jobs.push(soft(fn()).then((v) => (p[key] = v))); };
    add("awaiting", can(me, "report.approve"), () => api.get("/review/reports" + qs({ awaiting_my_approval: "true", limit: 50 })));
    const interp = me.roles.some((r) => r.toLowerCase() === "interpreter");
    add("drafts", interp, () => api.get("/review/reports" + qs({ state: "draft", limit: 50 })));
    add("returned", interp, () => api.get("/review/reports" + qs({ state: "returned", limit: 50 })));
    add("samples", can(me, "sample.qc"), () => api.get("/lab/samples" + qs({ qc_status: "pending", limit: 50 })));
    add("awaitingSample", can(me, "order.create"), () => api.get("/clinic/orders" + qs({ state: "sample_awaited", limit: 50 })));
    add("corrected", can(me, "report.corrected_notice.read"), () => api.get("/clinic/corrected-reports" + qs({ limit: 50 })));
    add("exceptions", can(me, "order.create") || can(me, "sample.receive"), () => api.get("/exceptions/worklist" + qs({ owner: can(me, "sample.receive") ? "lab_operator" : "orderer" })));
    add("retractions", can(me, "report.approve"), () => api.get("/review/retraction-reviews" + qs({ state: "open" })));
    add("reconsent", can(me, "order.create"), () => api.get("/clinic/guardian-reconsent-due"));
    await Promise.all(jobs);
    mount(clinic.worklistHtml(me, p));
  },

  async patients(parts, query) {
    if (parts[1] === "new") return mount(clinic.patientNewHtml({ values: state.pending || {} }));
    if (parts[1]) {
      const id = parts[1];
      const [patient, consents, orders] = await Promise.all([
        api.get(`/clinic/patients/${encodeURIComponent(id)}`),
        api.get(`/clinic/patients/${encodeURIComponent(id)}/consents`).catch(() => ({ items: [] })),
        can(state.me, "order.read") ? soft(api.get("/clinic/orders" + qs({ patient_id: id, limit: 50 }))) : null,
      ]);
      return mount(clinic.patientHtml(state.me, { patient, consents, orders: orders && !orders.error ? orders : null }, { editing: query.edit || "" }));
    }
    const params = { q: query.q, mrn: query.mrn, limit: 50, offset: query.offset };
    const data = query.q && query.q.length < 2 ? { items: [], total: 0 } : await api.get("/clinic/patients" + qs(params));
    mount(clinic.patientsHtml(state.me, data, query));
  },

  async orders(parts, query) {
    if (parts[1] === "new") {
      const pid = query.patient;
      const [patient, tests, consents] = await Promise.all([
        api.get(`/clinic/patients/${encodeURIComponent(pid)}`),
        api.get("/clinic/tests"),
        api.get(`/clinic/patients/${encodeURIComponent(pid)}/consents`),
      ]);
      state.cache = { tests };
      return mount(clinic.orderNewHtml({ patient, tests, consents, values: query }));
    }
    if (parts[1]) {
      const id = encodeURIComponent(parts[1]);
      const order = await api.get(`/clinic/orders/${id}`);
      if (query.cancel) return mount(clinic.orderCancelHtml(order));
      const [reports, exceptions, samples, tests] = await Promise.all([
        soft(api.get(`/clinic/orders/${id}/reports`)),
        soft(api.get(`/exceptions/orders/${id}`)),
        can(state.me, "sample.read") ? soft(api.get("/lab/samples" + qs({ order_id: parts[1] }))) : null,
        soft(api.get("/clinic/tests")),
      ]);
      return mount(clinic.orderHtml(state.me, {
        order,
        reports: reports && !reports.error ? reports : null,
        exceptions: Array.isArray(exceptions) ? exceptions : [],
        samples: samples && !samples.error ? samples : null,
        tests: Array.isArray(tests) ? tests : [],
      }));
    }
    const data = await api.get("/clinic/orders" + qs({ state: query.state, priority: query.priority, limit: 50, offset: query.offset }));
    mount(clinic.ordersHtml(state.me, data, query));
  },

  async lab(parts, query) {
    if (parts[1] === "receive") return mount(lab.receiveHtml(parts[2]));
    if (parts[1] === "samples" && parts[2]) {
      const id = encodeURIComponent(parts[2]);
      const [sample, corrections, analyses] = await Promise.all([
        api.get(`/lab/samples/${id}`),
        api.get(`/lab/samples/${id}/qc-corrections`).catch(() => []),
        can(state.me, "analysis.read") ? soft(api.get(`/lab/samples/${id}/analysis-requests`)) : undefined,
      ]);
      return mount(lab.sampleHtml(state.me, { sample, corrections, analyses }, { editing: query.decide ? `decide:${query.decide}` : "" }));
    }
    const data = await api.get("/lab/samples" + qs({ qc_status: query.qc_status, limit: 50, offset: query.offset }));
    mount(lab.labHtml(state.me, data, query));
  },

  async reports(parts, query) {
    if (!parts[1]) {
      const data = await api.get("/review/reports" + qs({ state: query.state, awaiting_my_approval: query.awaiting_my_approval, limit: 50, offset: query.offset }));
      return mount(review.reportsHtml(state.me, data, query));
    }
    const rid = parts[1];
    const id = encodeURIComponent(rid);
    const tabs = review.tabsFor(state.me).map(([t]) => t);
    const tab = tabs.includes(parts[2]) ? parts[2] : tabs[0] || "history";
    const [status, revisionRes] = await Promise.all([api.get(`/review/reports/${id}`), soft(api.get(`/review/reports/${id}/revision`))]);
    const revision = revisionRes && !revisionRes.error ? revisionRes.revision : null;
    let body = "";
    if (tab === "review" || tab === "signoff") {
      const doc = await api.get(`/review/reports/${id}/document`);
      state.doc = doc;
      if (tab === "review") {
        const history = await soft(api.get(`/review/reports/${id}/review-history`));
        body = review.interpretationHtml(state.me, doc, { history: history && !history.error ? history : null });
      } else {
        const [disagreements, identity] = await Promise.all([
          soft(api.get(`/review/reports/${id}/disagreements`)),
          state.identity || soft(api.get("/auth/me/signing-identity")),
        ]);
        if (identity && !identity.error) state.identity = identity;
        // Overrides with their reason text come from the claims on the document; the open list says what still blocks.
        const claims = overridesByVariant(doc.claims);
        const open = Array.isArray(disagreements) ? disagreements.map((d) => ({ ...d, reason: (claims.get(d.variant_key) || {}).reason })) : [];
        const shell = review.reportShell(state.me, rid, status, revision, tab, review.signoffHtml(state.me, doc, { binding: null, disagreements: open, identity, revision }));
        mount(shell);
        const binding = await verifyBinding(doc).catch((e) => ({ documentOk: false, claimsOk: false, reason: e.message }));
        if (state.doc !== doc) return;
        body = review.signoffHtml(state.me, doc, { binding, disagreements: open, identity, revision, error: disagreements && disagreements.error ? disagreements.error : "" });
        state.binding = binding;
      }
    } else if (tab === "final") {
      const [renderer, summary, record] = await Promise.all([
        can(state.me, "report.finalise") ? soft(api.get("/review/final-report/renderer-status")) : null,
        can(state.me, "patient_summary.seal") ? soft(api.get(`/review/reports/${id}/patient-summary`)) : null,
        soft(api.get(`/review/reports/${id}/final-report-record`)),
      ]);
      body = review.finalHtml(state.me, { ...status, report_id: rid }, { renderer, summary, record });
    } else {
      body = review.historyHtml(await soft(api.get(`/review/reports/${id}/review-history`)));
    }
    mount(review.reportShell(state.me, rid, status, revision, tab, body));
  },

  async corrected() { mount(misc.correctedHtml(await api.get("/clinic/corrected-reports" + qs({ limit: 100 })))); },

  async exceptions(parts, query) {
    if (parts[1]) {
      // There is no single-exception read; find it on its order.
      const list = await api.get(`/exceptions/orders/${encodeURIComponent(query.order || "")}`).catch(() => null);
      const owner = can(state.me, "sample.receive") ? "lab_operator" : "orderer";
      const pool = Array.isArray(list) ? list : await api.get("/exceptions/worklist" + qs({ owner })).catch(() => []);
      const ex = pool.find((e) => e.id === parts[1]);
      if (!ex) return mount(misc.exceptionsHtml([], owner, { error: "Not found." }));
      return mount(misc.exceptionHtml(state.me, ex));
    }
    const owner = query.owner || (can(state.me, "sample.receive") ? "lab_operator" : "orderer");
    const items = await soft(api.get("/exceptions/worklist" + qs({ owner })));
    mount(misc.exceptionsHtml(Array.isArray(items) ? items : [], owner, { error: items && items.error }));
  },

  async knowledge(parts, query) { mount(misc.knowledgeHtml(state.me, { query: query.q || "" })); },

  async account() {
    const identity = can(state.me, "report.approve") ? state.identity || (await soft(api.get("/auth/me/signing-identity"))) : null;
    mount(misc.accountHtml(state.me, { identity }));
  },
};

async function render() {
  const { parts, query } = route();
  const name = parts[0] || "worklist";
  if (!state.me && !["signin", "enrol", "password"].includes(name)) {
    const who = await loadMe().catch(() => "signin");
    if (who === "signin") return toSignIn();
    if (who === "password") return go("#/password");
  }
  renderNav();
  const screen = screens[name];
  if (!screen) return mount(`<h1>Page not found</h1><p><a href="#/">Go to the worklist</a></p>`);
  try {
    await screen(parts, query);
  } catch (e) {
    if (e instanceof ApiError && e.status === 401) return;
    if (e instanceof ApiError && e.code === "password_change_required") return go("#/password");
    mount(`<h1>${e instanceof ApiError && e.status === 404 ? "Not found" : "Couldn't load this page"}</h1>${notice(msg(e), "danger")}<p><a href="#/">Back to the worklist</a></p>`);
  }
}

// ---------- Forms ----------

function values(formEl) {
  const out = {};
  for (const [k, v] of new FormData(formEl)) out[k] = typeof v === "string" ? v.trim() : v;
  return out;
}

function need(v, keys) {
  const missing = keys.filter((k) => !v[k]);
  if (missing.length) throw new ApiError(400, "missing", "Fill in every required field.");
}

const handlers = {
  async login(v) {
    state.pending = { email: v.email };
    try {
      await api.post("/auth/login", signin.loginBody({ ...v, org_id: state.pendingOrg }));
    } catch (e) {
      const next = signin.nextStepAfterLogin(e);
      if (next.step === "organisation") { state.pending = { ...v }; return mount(signin.organisationHtml({ organisations: next.organisations })); }
      if (next.step === "enrol") return go("#/enrol");
      return mount(signin.credentialsHtml({ email: v.email, error: next.error }));
    }
    await afterSignIn();
  },
  async organisation(v) {
    const creds = state.pending || {};
    try {
      await api.post("/auth/login", signin.loginBody({ ...creds, org_id: v.org_id }));
    } catch (e) {
      state.pending = { email: creds.email };
      const next = signin.nextStepAfterLogin(e);
      if (next.step === "enrol") return go("#/enrol");
      return mount(signin.credentialsHtml({ email: creds.email, error: next.error || "Sign in again." }));
    }
    state.pending = null;
    await afterSignIn();
  },
  async "enrol-begin"(v) {
    need(v, ["email", "password", "enrolment_code"]);
    try {
      const begun = await api.post("/auth/enrol-second-factor/begin", { email: v.email, password: v.password, enrolment_code: v.enrolment_code });
      state.enrol = { ...v, ticket: begun.ticket };
      mount(signin.enrolCodeHtml(begun));
    } catch (e) {
      mount(signin.enrolStartHtml({ email: v.email, error: e.status === 429 ? e.message : "Those details didn't work. Check them, or ask your administrator for a new set-up code." }));
    }
  },
  async "enrol-complete"(v) {
    const base = state.enrol || {};
    const body = { email: base.email, password: base.password, enrolment_code: base.enrolment_code, ticket: base.ticket, totp_code: (v.totp_code || "").replace(/\s+/g, "") };
    if (v.new_password) body.new_password = v.new_password;
    try {
      await api.post("/auth/enrol-second-factor/complete", body);
    } catch (e) {
      const err = document.querySelector("form[data-form='enrol-complete']");
      if (err) err.insertAdjacentHTML("beforebegin", notice("That code didn't work. Check the time on your phone and try the newest code. If your administrator gave you a temporary password, a new password is needed too.", "danger"));
      return;
    }
    state.enrol = null;
    await afterSignIn();
  },
  async "password-change"(v) {
    const r = signin.passwordChangeBody(v);
    if (r.error) return mount(signin.passwordChangeHtml({ error: r.error }));
    try { await api.post("/auth/password", r.body); } catch (e) { return mount(signin.passwordChangeHtml({ error: e.status === 400 ? e.message : msg(e) })); }
    flash("Password changed.");
    await afterSignIn();
  },
  async "own-password"(v) {
    const r = signin.passwordChangeBody(v);
    if (r.error) throw new ApiError(400, "invalid", r.error);
    await api.post("/auth/password", r.body);
    flash("Password changed.");
    go("#/account");
  },

  "patient-search"(v) { go("#/patients" + qs({ q: v.q, mrn: v.mrn })); },
  async "patient-new"(v) {
    need(v, ["name", "dob", "sex"]);
    try {
      const made = await api.post("/clinic/patients", { name: v.name, dob: v.dob, sex: v.sex });
      flash("Patient registered.");
      go(`#/patients/${encodeURIComponent(made.patient_id)}`);
    } catch (e) {
      if (e.status === 409 && e.body && e.body.detail && Array.isArray(e.body.detail.candidates)) return mount(clinic.patientNewHtml({ values: v, duplicate: e.body.detail }));
      throw e;
    }
  },
  async "duplicate-registration"(v) {
    need(v, ["reason"]);
    const made = await api.post("/clinic/patients/duplicate-registration", { name: v.name, dob: v.dob, sex: v.sex, reason: v.reason });
    flash("Registered as a new patient.");
    go(`#/patients/${encodeURIComponent(made.patient_id)}`);
  },
  async "duplicate-resolution"(v) {
    need(v, ["reason", "patient_id"]);
    await api.post("/clinic/patients/duplicate-resolution", { name: v.name, dob: v.dob, sex: v.sex, patient_id: v.patient_id, reason: v.reason });
    flash("Recorded as the same person. No new patient was made.");
    go(`#/patients/${encodeURIComponent(v.patient_id)}`);
  },
  async "patient-mrn"(v, d) {
    need(v, ["mrn"]);
    await api.put(`/clinic/patients/${encodeURIComponent(d.id)}/mrn`, { mrn: v.mrn });
    flash("MRN saved.");
    go(`#/patients/${encodeURIComponent(d.id)}`);
  },
  async "patient-details"(v, d) {
    need(v, ["reason"]);
    await api.patch(`/clinic/patients/${encodeURIComponent(d.id)}`, { reason: v.reason, name: v.name, dob: v.dob, sex: v.sex });
    flash("Details corrected. The earlier values are kept in the history.");
    go(`#/patients/${encodeURIComponent(d.id)}`);
  },
  async "consent-new"(v, d) {
    const body = { scope: v.scope };
    if (v.supersedes_id) body.supersedes_id = v.supersedes_id;
    await api.post(`/clinic/patients/${encodeURIComponent(d.id)}/consents`, body);
    flash("Consent recorded.");
    go(`#/patients/${encodeURIComponent(d.id)}`);
  },

  "order-filter"(v) { go("#/orders" + qs(v)); },
  async "order-new"(v, d) {
    need(v, ["test_id", "consent_id", "required_scope"]);
    const body = { patient_id: d.patient, test_id: v.test_id, consent_id: v.consent_id, required_scope: v.required_scope, priority: v.priority };
    if (v.clinical_indication) body.clinical_indication = v.clinical_indication;
    const made = await api.post("/clinic/orders", body);
    flash("Order saved as a draft. Place it when you're ready.");
    go(`#/orders/${encodeURIComponent(made.order_id)}`);
  },
  async "order-cancel"(v, d) {
    await api.post(`/clinic/orders/${encodeURIComponent(d.id)}/cancellation`, v.reason ? { reason: v.reason } : {});
    flash("Order cancelled.");
    go(`#/orders/${encodeURIComponent(d.id)}`);
  },

  "sample-filter"(v) { go("#/lab" + qs(v)); },
  async "sample-receive"(v, d) {
    const body = { sample_type: v.sample_type };
    if (v.condition_on_receipt) body.condition_on_receipt = v.condition_on_receipt;
    const made = await api.post(`/lab/orders/${encodeURIComponent(d.order)}/samples`, body);
    flash("Sample received.");
    go(`#/lab/samples/${encodeURIComponent(made.sample_id)}`);
  },
  async "sample-qc"(v, d) {
    if (v.qc_status === "failed" && !v.qc_reason) throw new ApiError(400, "missing", "Give the reason QC failed.");
    await api.post(`/lab/samples/${encodeURIComponent(d.id)}/qc`, v.qc_reason ? v : { qc_status: v.qc_status });
    flash("QC result recorded.");
    go(`#/lab/samples/${encodeURIComponent(d.id)}`);
  },
  async "qc-correction"(v, d) {
    need(v, ["reason"]);
    await api.post(`/lab/samples/${encodeURIComponent(d.id)}/qc-corrections`, { reason: v.reason });
    flash("Correction requested. A different Approver will decide it.");
    go(`#/lab/samples/${encodeURIComponent(d.id)}`);
  },
  async "qc-decision"(v, d) {
    need(v, ["decision", "reason"]);
    await api.post(`/lab/qc-corrections/${encodeURIComponent(d.id)}/decision`, { decision: v.decision, reason: v.reason });
    flash("Decision recorded.");
    go(`#/lab/samples/${encodeURIComponent(d.sample)}`);
  },
  async "analysis-request"(v, d) {
    need(v, ["vcf_path", "assembly", "sample_ref"]);
    // One key per click: a retried request with the same key can't make a second analysis.
    const key = globalThis.crypto && globalThis.crypto.randomUUID ? globalThis.crypto.randomUUID() : String(Date.now());
    await api.post(`/lab/samples/${encodeURIComponent(d.id)}/analysis-requests`, v, { headers: { "Idempotency-Key": key } });
    flash("Sent for analysis.");
    go(`#/lab/samples/${encodeURIComponent(d.id)}`);
  },

  "report-filter"(v) { go("#/reports" + qs(v)); },
  async concurrence(v, d) {
    need(v, ["reason"]);
    await api.post(`/review/reports/${encodeURIComponent(d.id)}/concurrence`, { interpretation_id: d.interpretation, reason: v.reason });
    flash("Agreement recorded.");
    go(`#/reports/${encodeURIComponent(d.id)}/review`);
  },
  async disagreement(v, d) {
    need(v, ["variant_key", "new_classification", "reason"]);
    await api.post(`/review/reports/${encodeURIComponent(d.id)}/disagreement`, { interpretation_id: d.interpretation, variant_key: v.variant_key, new_classification: v.new_classification, reason: v.reason });
    flash("Override recorded. An Approver must resolve it before sign-off.");
    go(`#/reports/${encodeURIComponent(d.id)}/review`);
  },
  async "return-report"(v, d) {
    need(v, ["reason", "required_corrections"]);
    await api.post(`/review/reports/${encodeURIComponent(d.id)}/return`, { reason: v.reason, required_corrections: v.required_corrections });
    flash("Returned for changes.");
    go(`#/reports/${encodeURIComponent(d.id)}/history`);
  },
  async acknowledge(v, d) {
    need(v, ["note"]);
    await api.post(`/review/claims/${encodeURIComponent(d.id)}/acknowledgement`, { note: v.note });
    flash("Override acknowledged. Resolve it next.");
    go(`#/reports/${encodeURIComponent(d.report)}/signoff`);
  },
  async resolve(v, d) {
    need(v, ["outcome", "note"]);
    await api.post(`/review/claims/${encodeURIComponent(d.id)}/resolution`, { outcome: v.outcome, note: v.note });
    flash("Override resolved.");
    go(`#/reports/${encodeURIComponent(d.report)}/signoff`);
  },
  async "amend-report"(v, d) {
    need(v, ["reason"]);
    const made = await api.post(`/review/reports/${encodeURIComponent(d.id)}/amendment`, { reason: v.reason });
    flash("Corrected report started. It now goes through review and sign-off again, signed by a different Approver.");
    go(`#/reports/${encodeURIComponent(made.amendment_report_id)}/review`);
  },
  async "knowledge-search"(v) {
    const text = v.search_text || "";
    if (text.length < 2) return mount(misc.knowledgeHtml(state.me, { query: text, error: "Type at least 2 characters." }));
    const r = await soft(api.post("/knowledge/search", { search_text: text, limit: 10 }));
    mount(misc.knowledgeHtml(state.me, { query: text, results: r.results || null, error: r.error || "" }));
  },
  "exception-filter"(v) { go("#/exceptions" + qs(v)); },
  async "exception-resolve"(v, d) {
    need(v, ["resolution_action", "resolution_note"]);
    await api.patch(`/exceptions/${encodeURIComponent(d.id)}`, { resolution_action: v.resolution_action, resolution_note: v.resolution_note });
    flash("Action recorded.");
    go(`#/orders/${encodeURIComponent(d.order)}`);
  },
};

const actions = {
  async "sign-out"() {
    try { await api.post("/auth/logout"); } catch { /* the session may already be gone */ }
    state.me = null; state.identity = null; state.doc = null;
    renderNav();
    go("#/signin");
  },
  "restart-signin"() { state.pending = null; go("#/signin"); },
  async "mark-corrected-read"(d) { await api.post(`/clinic/corrected-reports/${encodeURIComponent(d.id)}/read`); render(); },
  async "withdraw-consent"(d) {
    if (!confirm("Record that the patient withdrew this consent? Reports on orders that rely on it can no longer be read.")) return;
    await api.post(`/clinic/consents/${encodeURIComponent(d.id)}/withdrawal`);
    flash("Withdrawal recorded."); render();
  },
  async "place-order"(d) { await api.post(`/clinic/orders/${encodeURIComponent(d.id)}/placement`); flash("Order placed."); render(); },
  async "submit-report"(d) {
    await api.post(`/review/reports/${encodeURIComponent(d.id)}/submission`);
    flash("Submitted for sign-off."); go(`#/reports/${encodeURIComponent(d.id)}/history`);
  },
  async "approve-report"(d) {
    const doc = state.doc;
    if (!doc || doc.report_id !== d.id || !state.binding || !state.binding.documentOk || !state.binding.claimsOk) throw new ApiError(400, "not_verified", "Reload the report before you sign.");
    if (!confirm("Approve and sign this report? Your name will print on it.")) return;
    try {
      await api.post(`/review/reports/${encodeURIComponent(d.id)}/approval`, { document_sha256: doc.document_sha256, claims_digest: doc.claims_digest });
    } catch (e) {
      // Never retry: the reviewer must read the changed report first.
      if (e.code === "review_changed") { flash("Someone changed the reviews on this report while you were reading it. Read it again before you sign.", "warn"); return render(); }
      throw e;
    }
    flash("Approved and signed."); go(`#/reports/${encodeURIComponent(d.id)}/final`);
  },
  async "seal-summary"(d) { await api.post(`/review/reports/${encodeURIComponent(d.id)}/patient-summary`); flash("Summary sealed."); render(); },
  async "finalise-report"(d) { await api.post(`/review/reports/${encodeURIComponent(d.id)}/final-report`); flash("Signed report generated."); render(); },
  async "release-report"(d) {
    if (!confirm("Release this report to the patient portal? A later change will need a corrected report.")) return;
    await api.post(`/review/reports/${encodeURIComponent(d.id)}/release`);
    flash("Report released."); render();
  },
};

async function afterSignIn() {
  state.me = null;
  const who = await loadMe();
  if (who === "password") return go("#/password");
  if (who !== "ok") return go("#/signin");
  const back = state.returnTo; state.returnTo = null;
  go(back || "#/");
}

// Screens, forms and buttons from the administration and compliance modules plug in here.
// Each module's register(ctx) returns { screens, handlers, actions } keyed like the maps above.
const moduleCtx = { api, state, mount, flash, go, render, soft, need, msg, ApiError };
for (const m of [admin, compliance]) {
  const r = m.register(moduleCtx) || {};
  for (const [k, v] of Object.entries(r.screens || {})) { if (screens[k]) throw new Error(`screen ${k} defined twice`); screens[k] = v; }
  for (const [k, v] of Object.entries(r.handlers || {})) { if (handlers[k]) throw new Error(`form ${k} defined twice`); handlers[k] = v; }
  for (const [k, v] of Object.entries(r.actions || {})) { if (actions[k]) throw new Error(`action ${k} defined twice`); actions[k] = v; }
}

function showError(target, e) {
  const box = target.querySelector(".form-error");
  const html = notice(msg(e), "danger");
  if (box) box.outerHTML = html.replace('<p class="', '<p class="form-error ');
  else target.insertAdjacentHTML("afterbegin", html.replace('<p class="', '<p class="form-error '));
}

function busy(el, on) {
  for (const b of el.querySelectorAll ? el.querySelectorAll("button") : [el]) b.disabled = on;
  if (el.tagName === "BUTTON") el.disabled = on;
}

document.addEventListener("submit", async (ev) => {
  const f = ev.target.closest("form[data-form]");
  if (!f) return;
  ev.preventDefault();
  const h = handlers[f.dataset.form];
  if (!h) return;
  busy(f, true);
  try { await h(values(f), { ...f.dataset }); }
  catch (e) { if (!(e instanceof ApiError && e.status === 401)) showError(f, e); }
  finally { if (document.body.contains(f)) busy(f, false); }
});

document.addEventListener("click", async (ev) => {
  const b = ev.target.closest("[data-action]");
  if (!b) return;
  const a = actions[b.dataset.action];
  if (!a) return;
  ev.preventDefault();
  busy(b, true);
  try { await a({ ...b.dataset }); }
  catch (e) { if (!(e instanceof ApiError && e.status === 401)) showError($main(), e); }
  finally { if (document.body.contains(b)) busy(b, false); }
});

window.addEventListener("hashchange", render);
render();
