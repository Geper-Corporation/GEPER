// Staff console screen tests: plain `node --test`, no DOM. Data here is made up for the test.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import * as signin from "../js/signin.js";
import * as clinic from "../js/clinic.js";
import * as lab from "../js/lab.js";
import * as review from "../js/review.js";
import * as misc from "../js/misc.js";
import { icon, ICON_NAMES } from "../js/icons.js";
import { SECTIONS } from "../js/access.js";
import { ApiError } from "../js/api.js";

const here = dirname(fileURLToPath(import.meta.url));
const root = join(here, "..");
const caps = {
  "Orderer": ["patient.read", "order.read", "sample.read", "report.corrected_notice.read", "order.create", "order.cancel", "patient.mrn.set", "patient.details.update", "knowledge.search"],
  "Lab technician": ["order.read", "sample.read", "sample.receive", "sample.qc", "analysis.request", "analysis.read", "knowledge.search"],
  "Interpreter": ["patient.read", "order.read", "sample.read", "report.read", "report.list", "report.document.read", "analysis.request", "analysis.read", "knowledge.search"],
  "Approver": ["patient.read", "order.read", "sample.read", "report.read", "report.list", "report.document.read", "report.approve", "report.finalise", "report.release", "patient_summary.seal", "report.amend", "analysis.read", "knowledge.search"],
};
const me = (role, user_id = "u-" + role) => ({ user_id, org_id: "org-1", roles: [role], capabilities: caps[role] });
const h1s = (html) => (html.match(/<h1[\s>]/g) || []).length;

function docFor(state, extra = {}) {
  return {
    report_id: "r-1", state, interpretation_id: "i-1",
    report_scope: { genes: ["BRCA1"], kind: "panel", statement: "Limited to the ordered panel.", test_id: "t", test_name: "Breast panel" },
    document_canonical: JSON.stringify({ variants: [] }), document_sha256: "x", claims: [], claims_canonical: "[]", claims_digest: "y",
    prepared_by_me: false, ...extra,
  };
}
const okBinding = { documentOk: true, claimsOk: true };

test("every screen escapes server text", () => {
  const evil = `<img src=x onerror=alert(1)>`;
  const html = clinic.patientHtml(me("Orderer"), { patient: { patient_id: "p1", name: evil, dob: "2000-01-01", sex: "F", mrn: evil }, consents: { items: [] }, orders: { items: [] } });
  assert.ok(!html.includes("<img"), "patient name must be escaped");
  const ex = misc.exceptionHtml(me("Orderer"), { id: "e1", order_id: "o1", category: evil, reason_code: evil, error_message: evil, status: "open", events: [{ id: "1", action: evil, actor: "a", timestamp: null, action_note: evil }] });
  assert.ok(!ex.includes("<img"));
  const k = misc.knowledgeHtml(me("Orderer"), { query: evil, results: [{ chunk_id: "c", title: evil, heading: evil, text: evil, score: 1 }] });
  assert.ok(!k.includes("<img"));
});

test("each screen has exactly one h1", () => {
  const pages = [
    clinic.worklistHtml(me("Approver"), {}),
    clinic.patientsHtml(me("Orderer"), { items: [], total: 0 }, {}),
    clinic.patientNewHtml(),
    lab.receiveHtml("o1"),
    review.reportShell(me("Approver"), "r-1", { state: "under_review" }, null, "signoff", review.signoffHtml(me("Approver"), docFor("under_review"), { binding: okBinding })),
    misc.knowledgeHtml(me("Orderer")),
    misc.accountHtml(me("Orderer")),
    signin.credentialsHtml(), signin.enrolStartHtml(), signin.passwordChangeHtml(),
  ];
  for (const p of pages) assert.equal(h1s(p), 1, p.slice(0, 120));
});

test("Approve shows only to an Approver who did not prepare the report, with the binding checked and no open overrides", () => {
  const live = (who, doc, opts = {}) => review.signoffHtml(who, doc, { binding: okBinding, ...opts }).includes('data-action="approve-report"');
  assert.equal(live(me("Approver"), docFor("under_review")), true);
  assert.equal(live(me("Interpreter"), docFor("under_review")), false);
  assert.equal(live(me("Approver"), docFor("under_review", { prepared_by_me: true })), false);
  assert.equal(live(me("Approver"), docFor("draft")), false);
  assert.equal(live(me("Approver"), docFor("under_review"), { binding: { documentOk: false, claimsOk: true, reason: "Hash mismatch." } }), false);
  assert.equal(review.signoffHtml(me("Approver"), docFor("under_review"), { binding: null }).includes('data-action="approve-report"'), false);
  const open = [{ claim_id: "c1", variant_key: "17:1:C>A", classification: "Benign", raised_by: "someone", raised_at: null, acknowledged: false }];
  assert.equal(live(me("Approver"), docFor("under_review"), { disagreements: open }), false);
  assert.equal(live(me("Approver"), docFor("under_review"), { identity: { error: "Signing details incomplete." } }), false);
});

test("a corrected report started by this Approver says a different Approver signs it", () => {
  const html = review.signoffHtml(me("Approver"), docFor("under_review", { prepared_by_me: true }), { binding: okBinding, revision: { amends: { original_report_id: "r-0" } } });
  assert.match(html, /You started this corrected report/);
});

test("an override's author can't acknowledge or resolve it; carried-over overrides are flagged", () => {
  const d = { claim_id: "c1", variant_key: "17:1:C>A", classification: "Benign", raised_by: "u-Approver", raised_at: null, acknowledged: false, carried_over_from_claim_id: "c0" };
  const mine = review.signoffHtml(me("Approver"), docFor("under_review"), { binding: okBinding, disagreements: [d] });
  assert.ok(!mine.includes('data-form="acknowledge"'));
  assert.match(mine, /Carried over from the previous report/);
  const theirs = review.signoffHtml(me("Approver", "other"), docFor("under_review"), { binding: okBinding, disagreements: [d] });
  assert.ok(theirs.includes('data-form="acknowledge"'));
  const acked = review.signoffHtml(me("Approver", "other"), docFor("under_review"), { binding: okBinding, disagreements: [{ ...d, acknowledged: true }] });
  assert.ok(acked.includes('data-form="resolve"'));
});

test("the sign-off watermark stays on while the reviewer is not named", () => {
  assert.ok(review.signoffHtml(me("Approver"), docFor("under_review"), { binding: okBinding }).includes(review.SIGNOFF_WATERMARK));
});

test("draft marking shows until release", () => {
  for (const state of ["draft", "under_review", "returned", "approved"]) {
    assert.match(review.reportShell(me("Approver"), "r-1", { state }, null, "history", ""), /draft-banner/, state);
  }
  assert.doesNotMatch(review.reportShell(me("Approver"), "r-1", { state: "released" }, null, "history", ""), /draft-banner/);
});

test("seal wording follows the patient-summary switch, which is off", () => {
  assert.equal(review.PATIENT_SUMMARY_SHOWN_TO_PATIENTS, false);
  const html = review.finalHtml(me("Approver"), { state: "approved", report_id: "r-1" }, { summary: { sealed: false, body: "text" }, renderer: { available: true } });
  assert.match(html, /Seal the summary \(kept on record\)/);
  assert.doesNotMatch(html, /for the patient/);
});

test("release needs the signed files first; generation needs the renderer", () => {
  const noRec = review.finalHtml(me("Approver"), { state: "approved", report_id: "r-1" }, { renderer: { available: true } });
  assert.ok(noRec.includes('data-action="finalise-report"'));
  assert.ok(!noRec.includes('data-action="release-report"'));
  const down = review.finalHtml(me("Approver"), { state: "approved", report_id: "r-1" }, { renderer: { available: false } });
  assert.ok(!down.includes('data-action="finalise-report"'));
  const rec = review.finalHtml(me("Approver"), { state: "approved", report_id: "r-1" }, { record: { report_id: "r-1", rendered_at: null } });
  assert.ok(rec.includes('data-action="release-report"'));
  assert.ok(!review.finalHtml(me("Interpreter"), { state: "approved", report_id: "r-1" }, { record: { report_id: "r-1" } }).includes("release-report"));
});

test("the synthetic-data banner appears only with analysis requests", () => {
  const sample = { sample_id: "s1", order_id: "o1", type: "blood", qc_status: "passed" };
  const withAnalysis = lab.sampleHtml(me("Lab technician"), { sample, corrections: [], analyses: [] });
  assert.ok(withAnalysis.includes(lab.SYNTHETIC_BANNER));
  const without = lab.sampleHtml(me("Orderer"), { sample, corrections: [] });
  assert.ok(!without.includes(lab.SYNTHETIC_BANNER));
  for (const p of [clinic.worklistHtml(me("Lab technician"), {}), lab.labHtml(me("Lab technician"), { items: [], total: 0 }, {}), review.signoffHtml(me("Approver"), docFor("under_review"), { binding: okBinding })]) {
    assert.ok(!p.includes(lab.SYNTHETIC_BANNER));
  }
});

test("Soma opens in its own tab from the knowledge screen", () => {
  assert.match(misc.knowledgeHtml(me("Orderer")), /href="\/soma"[^>]*target="_blank"[^>]*rel="noopener"/);
});

test("sign-in steps follow the server's answer", () => {
  assert.equal(signin.nextStepAfterLogin(new ApiError(409, "organisation_choice_required", "", { organisations: [{ org_id: "a", name: "A" }] })).step, "organisation");
  assert.equal(signin.nextStepAfterLogin(new ApiError(403, "second_factor_enrolment_required")).step, "enrol");
  assert.ok(signin.nextStepAfterLogin(new ApiError(401, null, "x")).error);
  assert.ok(signin.nextStepAfterLogin(new ApiError(429, null, "Too many attempts.")).error);
  assert.deepEqual(signin.loginBody({ email: " a@b.c ", password: "pw", totp_code: "123 456" }).totp_code, "123456");
  assert.ok(!("totp_code" in signin.loginBody({ email: "a@b.c", password: "pw", totp_code: "" })));
  assert.ok(signin.passwordChangeBody({ current_password: "a", new_password: "b", confirm_password: "c" }).error);
});

test("index.html meets the build standards and the copy has no em dashes", () => {
  const html = readFileSync(join(root, "index.html"), "utf8");
  assert.match(html, /<html lang="en">/);
  assert.match(html, /name="description"/);
  assert.match(html, /name="robots" content="noindex/);
  assert.match(html, /rel="icon"/);
  assert.match(html, /script-src 'self'/);
  const files = ["index.html", "staff.css", ...readdirSync(join(root, "js")).map((f) => join("js", f))];
  for (const f of files) assert.ok(!readFileSync(join(root, f), "utf8").includes("—"), `em dash in ${f}`);
  const css = readFileSync(join(root, "staff.css"), "utf8");
  // GEPER's palette (paper, ink, one blue), shared with Soma and the website.
  assert.match(css, /--paper: #f6f3ec;/);
  assert.match(css, /--accent: #1d4ed8;/);
  // The GEPER Labs logo is a local file: in the sidebar, on the sign-in card and as the favicon.
  assert.match(html, /<img src="logo-mark\.png" alt=""/);
  assert.match(html, /rel="icon" href="favicon\.png"/);
  assert.match(css, /url\("logo\.png"\)/);
  for (const f of ["logo.png", "logo-mark.png", "favicon.png"]) assert.ok(readFileSync(join(root, f)).length > 0, f);
  // Nothing from outside: the CSP allows no remote fonts, images or imports.
  assert.doesNotMatch(css, /@import|@font-face|url\(\s*["']?(https?:)?\/\//);
});

test("every sidebar section has its own line icon, hidden from screen readers", () => {
  for (const s of SECTIONS) assert.ok(ICON_NAMES.includes(s.id), `no icon for ${s.id}`);
  for (const n of ["account", "sign-out"]) assert.ok(ICON_NAMES.includes(n), n);
  const svg = icon("lab");
  assert.match(svg, /^<svg class="nav-icon"[^>]* aria-hidden="true"/);
  assert.doesNotMatch(svg, /style=/);
  assert.match(icon("no-such-section"), /<circle cx="12" cy="12" r="2.5"\/>/);
});
