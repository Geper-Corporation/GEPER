// Audit and compliance, retractions and procedure documents. Plain `node --test`, no DOM. Data here is made up.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import * as c from "../js/compliance.js";
import { ApiError } from "../js/api.js";

const here = dirname(fileURLToPath(import.meta.url));
const src = readFileSync(join(here, "..", "js", "compliance.js"), "utf8");
const evil = `<img src=x onerror=alert(1)>`;
const h1s = (html) => (html.match(/<h1[\s>]/g) || []).length;
const me = (roles, capabilities = []) => ({ user_id: "u1", org_id: "o1", roles, capabilities });
const legal = me(["Legal and Privacy"]);
const auditor = me(["Auditor"]);
const admin = me(["Administrator"]);
const approver = me(["Approver"], ["report.approve"]);

const incident = {
  incident_id: "inc-1", title: evil, summary: evil, incident_type: evil, aware_at: "2026-12-01T10:00:00Z", declared_by: evil, declared_at: null,
  incident_category: "other", affected_systems: [evil],
  obligations: [{ regime: "cert_in", due_at: "2026-12-01T16:00:00Z", state: "not_prepared", overdue: true, in_force: true }],
  reports: [
    { report_id: "br-1", regime: "cert_in", state: "prepared", prepared_by: evil, content_sha256: evil },
    { report_id: "br-2", regime: "dpdp_board_initial", state: "approved" },
    { report_id: "br-3", regime: "dpdp_principal_notice", state: "submitted" },
  ],
  evidence: [{ description: evil, sha256: evil, location_ref: evil }],
  affected: { confirmed: 1, possible: 0, notified: 0 },
};

function allScreens() {
  return [
    c.auditHtml(auditor),
    c.auditLogHtml([{ log_id: 1, action: evil, user_id: evil, ip_address: evil, details: { note: evil }, timestamp: "2026-12-01T10:00:00Z" }], { action: evil }),
    c.holdsHtml(legal, [{ hold_id: "h1", report_id: "r1", status: "release_requested", events: [{ event: "placed", actor_id: evil, reason: evil, scope: evil, reference: evil }] }], { report_id: evil }),
    c.requestsHtml(legal, [{ request_id: "q1", patient_id: "p1", kind: "access", channel: "staff", details: evil, status: "submitted", overdue: true, events: [{ event: "x", note: evil }] }], [{ kind: "grievance", due_days: 90, source: "default", basis_note: evil }], { patient_id: evil }),
    c.inboxHtml({ counts: { open: 1 }, items: [{ patient_id: "p1", status: evil, needs: [evil] }] }, "order_cancellation"),
    c.breachesHtml(legal, [{ incident_id: "inc-1", title: evil, incident_type: evil }], { items: [{ incident_id: "inc-1", regime: "cert_in", state: evil, level: "overdue" }] }),
    c.breachNewHtml({ key: "k-1", values: { title: evil } }),
    c.breachHtml(legal, incident, { worklist: [{ patient_id: "p1", basis: evil }], keys: { evidence: "ke", report: "kr" } }),
    c.bundleHtml("inc-1", { incident: { title: evil }, category_list_status: evil }),
    c.reconciliationHtml({ checked: 2, missing: [{ report_id: "r1", kind: evil }], orphans: [{ key: evil, version_id: evil }] }, { retractedId: "r9" }),
    c.retractionsHtml(approver, { reviews: [{ retraction_id: "rt1", report_id: "r1", status: evil, assigned_reviewer_id: evil }] }, { notifications: [{ notification_id: "n1", report_id: "r1", consumer: evil, reason: evil, state: "owed" }] }),
    c.retractionHtml(approver, "rt1", { status: "assigned", events: [{ event: evil, note: evil, actor_id: evil }] }, { reportId: "r1" }),
    c.documentsHtml(me(["Administrator", "Approver"], ["report.approve"]), { documents: [{ document_id: "d1", title: evil, source_label: evil, version_label: evil, language: "en", status: "draft", chunk_count: 2 }] }, {}, { draft: { title: evil, text: evil, chunks: [{ heading: evil, text: evil }] } }),
  ];
}

test("every compliance screen escapes server text", () => {
  for (const html of allScreens()) assert.ok(!html.includes("<img"), html.slice(0, 160));
  // the details JSON is escaped too
  assert.match(c.auditLogHtml([{ log_id: 1, action: "a", details: { x: "<b>" }, timestamp: "t" }]), /&lt;b&gt;/);
});

test("each compliance screen has exactly one h1", () => {
  for (const html of allScreens()) assert.equal(h1s(html), 1, html.slice(0, 160));
});

test("breach buttons for outside events say Record that", () => {
  const html = c.breachHtml(legal, incident, { worklist: [] });
  assert.match(html, />Record that it was submitted</);
  assert.match(html, />Record that it was acknowledged</);
  assert.match(html, />Record that the notice was attempted</);
  assert.match(html, /A different person from the one who prepared it decides it/);
  const notif = c.notificationHtml(approver, { notification_id: "n1", state: "delivered" });
  assert.match(notif, />Record that receipt was acknowledged</);
});

test("idempotency key is a hidden field and the same key is sent on a repeat submit", async () => {
  const html = c.breachNewHtml({ key: "key-123" });
  assert.match(html, /<input type="hidden" name="idempotency_key" value="key-123">/);
  const detail = c.breachHtml(legal, incident, { keys: { evidence: "ke-1", report: "kr-1" } });
  assert.match(detail, /name="idempotency_key" value="ke-1"/);
  assert.match(detail, /name="idempotency_key" value="kr-1"/);
  assert.notEqual(c.newKey(), c.newKey());

  const sent = [];
  let fail = true;
  const api = {
    async post(path, body, opts) {
      sent.push({ path, body, key: opts && opts.headers && opts.headers["Idempotency-Key"] });
      if (fail) { fail = false; throw new ApiError(503, "network_error", "Couldn't reach the server."); }
      return { incident_id: "inc-9" };
    },
  };
  const gone = [];
  const ctx = { api, state: {}, mount() {}, flash() {}, go: (h) => gone.push(h), render() {}, soft: (p) => p, need() {}, msg: (e) => e.message, ApiError };
  const { handlers } = c.register(ctx);
  const v = { idempotency_key: "key-123", title: "T", summary: "S", incident_type: "X", aware_at: "2026-12-01T10:00" };
  await assert.rejects(handlers["audit-breach-create"](v, {}));
  await handlers["audit-breach-create"](v, {});
  assert.equal(sent.length, 2);
  assert.equal(sent[0].key, "key-123");
  assert.equal(sent[1].key, "key-123");
  assert.ok(!("idempotency_key" in sent[0].body), "the key goes in the header, not the body");
  assert.match(sent[0].body.aware_at, /Z$/);
  assert.deepEqual(gone, ["#/audit/breaches/inc-9"]);
});

test("legal hold release and document approval say a second person decides", () => {
  const h = c.holdHtml({ hold_id: "h1", report_id: "r1", status: "release_requested", events: [] }, true);
  assert.match(h, /A different Legal and Privacy person/);
  assert.ok(h.includes('data-form="audit-hold-release-review"'));
  assert.ok(!c.holdHtml({ hold_id: "h1", status: "release_requested", events: [] }, false).includes("release-review"));
  const d = c.documentsHtml(approver, { documents: [] });
  assert.match(d, /A different person, an Approver, approves a draft/);
});

test("pasted text splits into sections at blank lines with optional headings", () => {
  const text = "Intro line one\nline two\n\n## Sample handling\n\nKeep cold.\n\nLabel tubes.\n\n## Disposal\nBin it.\n\n\n";
  const chunks = c.splitChunks(text);
  assert.deepEqual(chunks, [
    { heading: null, text: "Intro line one\nline two" },
    { heading: "Sample handling", text: "Keep cold." },
    { heading: "Sample handling", text: "Label tubes." },
    { heading: "Disposal", text: "Bin it." },
  ]);
  assert.deepEqual(c.splitChunks("   \n\n"), []);
  const up = c.uploadHtml({ title: "t", chunks });
  assert.match(up, /4 sections will be sent/);
  assert.match(up, /Upload 4 sections as a draft/);
  assert.match(up, /Procedure text only. Never paste patient data/);
  const tooLong = c.uploadHtml({ chunks: [{ heading: null, text: "x".repeat(4001) }] });
  assert.ok(!tooLong.includes('data-form="doc-upload"'));
});

test("audit sub-areas follow the role", () => {
  const ids = (who) => c.auditAreas(who).map((a) => a.id);
  assert.deepEqual(ids(auditor), ["log", "reconciliation"]);
  assert.deepEqual(ids(legal), ["holds", "requests", "breaches"]);
  assert.deepEqual(ids(admin), ["requests", "reconciliation"]);
  assert.deepEqual(ids(me(["Orderer"])), []);
  assert.match(c.auditHtml(me(["Orderer"])), /no audit or compliance areas/);
  assert.ok(c.auditHtml(auditor).includes("#/audit/log"));
  assert.ok(!c.auditHtml(auditor).includes("#/audit/breaches"));
});

test("audit log offers a next page from the last row's cursor", () => {
  const rows = [{ log_id: 7, action: "a", timestamp: "2026-12-01T10:00:00Z" }, { log_id: 8, action: "b", timestamp: "2026-12-01T11:00:00Z" }];
  const html = c.auditLogHtml(rows, { limit: "2", order: "desc" });
  assert.match(html, /after_log_id=8/);
  assert.match(html, /after_timestamp=2026-12-01T11%3A00%3A00Z/);
  assert.ok(!c.auditLogHtml(rows, { limit: "5" }).includes("Next page"));
});

test("parsers for report content, affected patients and lists", () => {
  assert.deepEqual(c.parseContent("description: It leaked\ncontact: dpo@example.invalid\n"), { description: "It leaked", contact: "dpo@example.invalid" });
  assert.throws(() => c.parseContent("no field here"));
  assert.deepEqual(c.parseAffected("p1, confirmed\np2 possible\np3"), [
    { patient_id: "p1", basis: "confirmed" }, { patient_id: "p2", basis: "possible" }, { patient_id: "p3", basis: "confirmed" },
  ]);
  assert.throws(() => c.parseAffected("p1, maybe"));
  assert.deepEqual(c.splitList("a, b\nc"), ["a", "b", "c"]);
  assert.equal(c.toAwareIso(""), null);
  assert.equal(c.toAwareIso("nonsense"), undefined);
});

test("unclear server codes become sentences", async () => {
  const api = { async post() { throw new ApiError(409, "legal_hold_state", "raw"); } };
  const ctx = { api, state: {}, mount() {}, flash() {}, go() {}, render() {}, soft: (p) => p, need() {}, msg: (e) => e.message, ApiError };
  const { handlers, screens, actions } = c.register(ctx);
  await assert.rejects(handlers["audit-hold-release-review"]({ authorise: "true", reason: "r" }, { id: "h1" }), (e) => e.message === c.CODE.legal_hold_state);
  for (const k of Object.keys(handlers)) assert.match(k, /^(audit|retraction|doc)-/);
  for (const k of Object.keys(actions)) assert.match(k, /^(audit|retraction|doc)-/);
  assert.deepEqual(Object.keys(screens).sort(), ["audit", "documents", "retractions"]);
});

test("retraction wording is strong and only an Approver sees the form", () => {
  const html = c.retractionsHtml(approver, { reviews: [] }, { notifications: [] });
  assert.match(html, /cannot be undone/);
  assert.ok(html.includes('data-form="retraction-create"'));
  assert.ok(!c.retractionsHtml(legal, { reviews: [] }, { notifications: [] }).includes('data-form="retraction-create"'));
});

test("compliance.js has no em or en dashes and no exclamation in copy", () => {
  assert.ok(!src.includes("—"), "em dash");
  assert.ok(!src.includes("–"), "en dash");
  for (const html of allScreens()) assert.ok(!/[A-Za-z]!/.test(html.replace(/<[^>]*>/g, "")), "exclamation mark in copy");
});
