// Staff console foundation tests. Plain `node --test`; no DOM, no dependencies.
// The run document used here is the repo's SYNTHETIC engine fixture: not patient data.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createHash, webcrypto } from "node:crypto";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { esc, qs, label, REPORT_STATE_LABELS, isDraftState, fmtDate } from "../js/util.js";
import { parseError, createClient, ApiError } from "../js/api.js";
import { visibleSections, can, roleLabel } from "../js/access.js";
import {
  evidenceStatus, parseCanonical, sha256Hex, verifyBinding, variantKey, sameVariantKey, acmgOf,
  variantsOf, notAssessedOf, qcOf, modelsOf, runOf, overridesByVariant,
} from "../js/report.js";

const here = dirname(fileURLToPath(import.meta.url));
const RUN = JSON.parse(
  readFileSync(join(here, "..", "..", "..", "geper", "tests", "fixtures", "engine_small_variant", "synthetic_geper_results.json"), "utf8"),
);
const sha = (s) => createHash("sha256").update(s, "utf8").digest("hex");

test("esc neutralises markup and quotes", () => {
  assert.equal(esc(`<b onclick="x('y')">&</b>`), "&lt;b onclick=&quot;x(&#39;y&#39;)&quot;&gt;&amp;&lt;/b&gt;");
  assert.equal(esc(null), "");
  assert.equal(esc(0), "0");
});

test("qs skips empty values and repeats arrays", () => {
  assert.equal(qs({ state: "under_review", limit: 50, empty: "", none: null }), "?state=under_review&limit=50");
  assert.equal(qs({ action: ["a b", "c"] }), "?action=a%20b&action=c");
  assert.equal(qs({}), "");
});

test("labels fall back to the raw value and draft marking holds until release", () => {
  assert.equal(label(REPORT_STATE_LABELS, "under_review"), "Awaiting approval");
  assert.equal(label(REPORT_STATE_LABELS, "mystery"), "mystery");
  assert.equal(label(REPORT_STATE_LABELS, null), "—");
  for (const s of ["draft", "under_review", "returned", "approved"]) assert.equal(isDraftState(s), true);
  assert.equal(isDraftState("released"), false);
  assert.equal(fmtDate("not a date"), "—");
});

test("parseError reads bare codes, coded errors and validation lists", () => {
  const bare = parseError(409, { detail: "organisation_choice_required", organisations: [] });
  assert.equal(bare.code, "organisation_choice_required");
  assert.match(bare.message, /hospital/);
  const coded = parseError(409, { detail: "The claims changed since you read them.", code: "review_changed" });
  assert.equal(coded.code, "review_changed");
  assert.equal(coded.message, "The claims changed since you read them.");
  const valid = parseError(422, { detail: [{ loc: ["body", "reason"], msg: "field required" }] });
  assert.equal(valid.code, "validation_failed");
  assert.equal(valid.message, "reason: field required");
  assert.match(parseError(401, null).message, /Sign in again/);
});

function fakeFetch(responses) {
  const calls = [];
  const fn = async (url, init) => {
    calls.push({ url, init });
    const r = responses.shift();
    return { status: r.status, ok: r.status >= 200 && r.status < 300, text: async () => (r.body === undefined ? "" : JSON.stringify(r.body)) };
  };
  fn.calls = calls;
  return fn;
}

test("client sends same-origin JSON and maps errors", async () => {
  const f = fakeFetch([{ status: 200, body: { roles: ["Approver"] } }, { status: 204 }, { status: 403, body: { detail: "password_change_required" } }]);
  const api = createClient({ fetchImpl: f });
  assert.deepEqual(await api.get("/auth/me/roles"), { roles: ["Approver"] });
  assert.equal(f.calls[0].init.credentials, "same-origin");
  assert.equal(f.calls[0].init.body, undefined);
  assert.equal(await api.post("/auth/logout"), null);
  assert.equal(f.calls[1].init.body, "{}");
  assert.equal(f.calls[1].init.headers["Content-Type"], "application/json");
  await assert.rejects(api.get("/clinic/patients"), (e) => e instanceof ApiError && e.code === "password_change_required");
});

test("client reports a 401 outside sign-in so the app can return to the sign-in screen", async () => {
  let seen = 0;
  const api = createClient({ fetchImpl: fakeFetch([{ status: 401, body: { detail: "Not authenticated" } }, { status: 401, body: {} }]), onUnauthorised: () => seen++ });
  await assert.rejects(api.get("/review/reports"));
  await assert.rejects(api.post("/auth/login", { email: "a", password: "b" }));
  assert.equal(seen, 1);
});

test("network failure becomes a readable error", async () => {
  const api = createClient({ fetchImpl: async () => { throw new TypeError("fetch failed"); } });
  await assert.rejects(api.get("/x"), (e) => e.code === "network_error" && e.status === 0);
});

test("sections follow capabilities; audit is the Auditor's", () => {
  const approver = { roles: ["Approver"], capabilities: ["report.list", "report.read", "report.approve", "patient.read", "order.read", "sample.read", "knowledge.search"] };
  const ids = visibleSections(approver).map((s) => s.id);
  assert.ok(ids.includes("reports") && ids.includes("worklist") && ids.includes("exceptions"));
  assert.ok(!ids.includes("audit") && !ids.includes("admin"));
  assert.ok(visibleSections({ roles: ["Auditor"], capabilities: [] }).some((s) => s.id === "audit"));
  assert.deepEqual(visibleSections({ roles: [], capabilities: [] }), []);
  assert.equal(can(approver, "report.approve"), true);
  assert.equal(can(approver, "order.create"), false);
  assert.equal(roleLabel("Legal and Privacy"), "Legal and privacy");
});

test("the four evidence states stay distinct, and anything else is unknown, never blank", () => {
  const labels = ["not_run", "error", "not_found", "found"].map((s) => evidenceStatus(s).label);
  assert.equal(new Set(labels).size, 4);
  for (const l of labels) assert.ok(l.length > 0);
  assert.equal(evidenceStatus(undefined).key, "unknown");
  assert.equal(evidenceStatus("FOUND").key, "found");
  assert.equal(evidenceStatus("").key, "unknown");
});

test("hash check matches Python's sha256 of the canonical text, including non-ASCII", async () => {
  const canonical = JSON.stringify({ b: "Ünïcode — ✓", a: 1 });
  assert.equal(await sha256Hex(canonical, webcrypto.subtle), sha(canonical));
  const claims = "[]";
  const doc = { document_canonical: canonical, document_sha256: sha(canonical).toUpperCase(), claims_canonical: claims, claims_digest: sha(claims) };
  assert.deepEqual(await verifyBinding(doc, webcrypto.subtle), { documentOk: true, claimsOk: true, reason: null });
  const tampered = await verifyBinding({ ...doc, document_canonical: canonical + " " }, webcrypto.subtle);
  assert.equal(tampered.documentOk, false);
  assert.match(tampered.reason, /does not match/);
  const badClaims = await verifyBinding({ ...doc, claims_digest: "0".repeat(64) }, webcrypto.subtle);
  assert.equal(badClaims.documentOk, true);
  assert.equal(badClaims.claimsOk, false);
  assert.equal((await verifyBinding({}, webcrypto.subtle)).documentOk, false);
  assert.equal(parseCanonical("not json"), null);
  assert.equal(parseCanonical("[1]"), null);
  assert.deepEqual(parseCanonical(canonical), { b: "Ünïcode — ✓", a: 1 });
});

test("variant keys use the review API grammar and accept the engine's dashed form", () => {
  assert.equal(variantKey({ chrom: "chr17", pos: 43106534, ref: "c", alt: "a" }), "17:43106534:C>A");
  assert.equal(variantKey({ chrom: "17" }), null);
  assert.ok(sameVariantKey("17:43106534:C>A", "chr17-43106534-c-a"));
  assert.ok(!sameVariantKey("17:43106534:C>A", "17:43106535:C>A"));
  assert.ok(!sameVariantKey("garbage", "garbage"));
});

test("the synthetic run document reads into variants, criteria and evidence states", () => {
  const vs = variantsOf(RUN);
  assert.equal(vs.length, RUN.variants.length);
  const first = vs[0];
  assert.equal(first.key, "7:" + RUN.variants[0].variant.pos + ":G>A");
  assert.equal(first.acmg.classification, "Pathogenic");
  assert.deepEqual(first.acmg.triggered.map((c) => c.code), ["PVS1", "PM2"]);
  assert.equal(first.acmg.notEvaluated[0].category, "data_unavailable");
  assert.equal(first.acmg.points.net, 10);
  assert.equal(first.alleles[0].status.key, "found");
  assert.equal(first.alleles[0].value, 0.5);
  assert.match(first.zygosity, /Not determined/);
  const qc = qcOf(RUN);
  assert.equal(qc.overall, "pass");
  assert.ok(qc.metrics.every((m) => m.status.key === "found"));
  assert.equal(runOf(RUN).complete, RUN.run_complete === true);
});

test("newer document keys win over older aliases, and string criteria still read", () => {
  const entry = {
    candidate_interpretation: { acmg_classification: { classification: "Likely Benign", triggered_criteria: ["BP4"] }, executive_summary: "new" },
    clinical_report: { acmg_classification: { classification: "Pathogenic" } },
    interpretation_result: { acmg_classification: "Benign", triggered_rules: [{ code: "BA1" }], gene_symbol: "GENEX" },
  };
  const a = acmgOf(entry);
  assert.equal(a.classification, "Likely Benign");
  assert.deepEqual(a.triggered.map((c) => c.code), ["BP4"]);
  assert.equal(a.summary, "new");
  assert.equal(a.gene, "GENEX");
  const legacy = acmgOf({ interpretation_result: { acmg_classification: "Benign", triggered_rules: [{ code: "BA1", strength: "stand_alone" }] } });
  assert.equal(legacy.classification, "Benign");
  assert.equal(legacy.triggered[0].strength, "stand_alone");
  const empty = acmgOf(null);
  assert.equal(empty.classification, null);
  assert.deepEqual(empty.triggered, []);
});

test("no-calls read as not assessed with their genotype", () => {
  assert.equal(notAssessedOf({}), null);
  const na = notAssessedOf({ vcf_calls_not_assessed: { total: 2, by_reason: { no_call: 2 }, calls: [{ chrom: "1", pos: 5, ref: "A", alt: "T", genotype: "./.", reasons: ["no_call"] }], calls_truncated: true } });
  assert.equal(na.total, 2);
  assert.equal(na.calls[0].key, "1:5:A>T");
  assert.equal(na.calls[0].zygosity, "Genotype ./.");
  assert.equal(na.truncated, true);
});

test("model status and overrides read defensively", () => {
  assert.deepEqual(modelsOf({ ai_model_status: { esm2: { status: "disabled", reason: "no GPU" } } }), [{ name: "esm2", status: "disabled", reason: "no GPU" }]);
  assert.deepEqual(modelsOf({}), []);
  const m = overridesByVariant([
    { claim_type: "disagree", variant_key: "1:5:A>T", tombstoned: false, classification: "Benign" },
    { claim_type: "disagree", variant_key: "1:6:A>T", tombstoned: true },
    { claim_type: "concur", variant_key: null, tombstoned: false },
  ]);
  assert.deepEqual([...m.keys()], ["1:5:A>T"]);
});
