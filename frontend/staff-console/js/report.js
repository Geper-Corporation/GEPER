// Reading the report document a reviewer signs.
// GET /review/reports/{id}/document returns `document_canonical` (the exact text the
// server hashes) and `document_sha256`. The console parses that same text for display
// and recomputes the hash itself, so what a reviewer reads is provably what they sign.
// Run documents have changed shape over time; every reader here is defensive and
// never turns a missing value into a blank or a negative.

export const EVIDENCE_STATUS = Object.freeze({
  not_run: { label: "Not run", tone: "muted", note: "This check was not run, so it says nothing either way." },
  error: { label: "Error", tone: "danger", note: "This check failed to run. Treat the evidence as missing." },
  not_found: { label: "Not found", tone: "neutral", note: "The check ran and found nothing." },
  found: { label: "Found", tone: "ok", note: "The check ran and returned a value." },
});

// Anything outside the four states is shown as unknown, never as one of them.
export function evidenceStatus(status) {
  const key = typeof status === "string" ? status.trim().toLowerCase() : "";
  if (Object.prototype.hasOwnProperty.call(EVIDENCE_STATUS, key)) return { key, ...EVIDENCE_STATUS[key] };
  return { key: "unknown", label: "Status not recorded", tone: "warn", note: "The document does not say whether this check ran." };
}

export function parseCanonical(text) {
  if (typeof text !== "string" || !text) return null;
  try {
    const value = JSON.parse(text);
    return value && typeof value === "object" && !Array.isArray(value) ? value : null;
  } catch {
    return null;
  }
}

export async function sha256Hex(text, subtle = globalThis.crypto && globalThis.crypto.subtle) {
  if (!subtle) throw new Error("This browser can't check the document hash (Web Crypto is unavailable).");
  const bytes = new TextEncoder().encode(String(text));
  const digest = await subtle.digest("SHA-256", bytes);
  return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, "0")).join("");
}

// Both hashes must match before Approve is offered. A mismatch means the text on
// screen is not the text the server would bind, so the reviewer must not sign it.
export async function verifyBinding(doc, subtle) {
  const result = { documentOk: false, claimsOk: false, reason: null };
  if (!doc || typeof doc.document_canonical !== "string" || typeof doc.document_sha256 !== "string") {
    result.reason = "The server did not send the document text and its hash.";
    return result;
  }
  const docHash = await sha256Hex(doc.document_canonical, subtle);
  result.documentOk = docHash === doc.document_sha256.toLowerCase();
  if (typeof doc.claims_canonical === "string" && typeof doc.claims_digest === "string") {
    result.claimsOk = (await sha256Hex(doc.claims_canonical, subtle)) === doc.claims_digest.toLowerCase();
  }
  if (!result.documentOk) result.reason = "The document text does not match its hash. Reload before you sign.";
  else if (!result.claimsOk) result.reason = "The review notes do not match their digest. Reload before you sign.";
  return result;
}

function bareChrom(value) {
  const text = String(value === undefined || value === null ? "" : value).trim();
  return text.toLowerCase().startsWith("chr") ? text.slice(3) : text;
}

// The review API's grammar: chrom:pos:ref>alt, chromosome without "chr".
export function variantKey(variant) {
  if (!variant || typeof variant !== "object") return null;
  const { chrom, pos, ref, alt } = variant;
  if (chrom === undefined || pos === undefined || !ref || !alt) return null;
  return `${bareChrom(chrom)}:${pos}:${String(ref).toUpperCase()}>${String(alt).toUpperCase()}`;
}

export function sameVariantKey(a, b) {
  const norm = (k) => {
    const text = String(k || "").trim();
    let chrom, pos, ref, alt;
    const dashed = text.split("-");
    if (!text.includes(":") && dashed.length === 4) [chrom, pos, ref, alt] = dashed;
    else {
      const parts = text.split(":");
      if (parts.length !== 3 || !parts[2].includes(">")) return null;
      [chrom, pos] = parts;
      [ref, alt] = parts[2].split(">");
    }
    return `${bareChrom(chrom).toUpperCase()}:${String(pos).trim()}:${String(ref).toUpperCase()}>${String(alt).toUpperCase()}`;
  };
  const x = norm(a);
  return x !== null && x === norm(b);
}

function asList(v) {
  return Array.isArray(v) ? v : [];
}

function firstObject(...values) {
  for (const v of values) if (v && typeof v === "object" && !Array.isArray(v)) return v;
  return null;
}

// ACMG evaluation lives in different places in different document versions.
// Newer keys are read first, by presence, so an older alias never wins over them.
export function acmgOf(entry) {
  const e = entry && typeof entry === "object" ? entry : {};
  const candidate = firstObject(e.candidate_interpretation, e.clinical_report);
  const result = firstObject(e.interpretation_result);
  const interp = firstObject(e.interpretation);
  const block = firstObject(
    candidate && candidate.acmg_classification,
    result && typeof result.acmg_classification === "object" ? result.acmg_classification : null,
    interp && interp.acmg_evaluation,
  );
  const classification =
    (block && block.classification) ||
    (result && typeof result.acmg_classification === "string" ? result.acmg_classification : null) ||
    null;
  const pick = (blockKey, ruleKey) => {
    if (block && Array.isArray(block[blockKey])) return block[blockKey];
    if (result && Array.isArray(result[ruleKey])) return result[ruleKey];
    return [];
  };
  return {
    classification,
    triggered: pick("triggered_criteria", "triggered_rules").map(criterion),
    notTriggered: pick("not_triggered_criteria", "not_triggered_rules").map(criterion),
    notEvaluated: pick("not_evaluated_criteria", "not_evaluated_rules").map(criterion),
    notEvaluatedCount: block && Number.isFinite(block.not_evaluated_count) ? block.not_evaluated_count : null,
    points: block
      ? { net: num(block.net_points), pathogenic: num(block.pathogenic_points), benign: num(block.benign_points), band: block.net_points_band || null }
      : null,
    ba1ContradictedBy: block && block.ba1_contradicted_by ? asList(block.ba1_contradicted_by) : [],
    outcome: (candidate && candidate.interpretation_outcome) || (block && block.interpretation_outcome) || null,
    reviewReasons: asList((candidate && candidate.review_required_reasons) || (block && block.review_required_reasons)),
    limitations: asList(candidate && candidate.limitations),
    summary: (candidate && candidate.executive_summary) || (interp && interp.summary) || null,
    gene: (result && result.gene_symbol) || (interp && interp.gene) || (candidate && candidate.gene_symbol) || null,
  };
}

function num(v) {
  return typeof v === "number" && Number.isFinite(v) ? v : null;
}

function criterion(c) {
  if (typeof c === "string") return { code: c, strength: null, direction: null, rationale: null, category: null, sources: [] };
  const o = c && typeof c === "object" ? c : {};
  return {
    code: o.code || o.rule || o.criterion || "?",
    strength: o.strength || null,
    direction: o.direction || null,
    rationale: o.rationale || null,
    category: o.category || o.status || null,
    sources: asList(o.evidence_sources).map(String),
  };
}

// Variant allele fraction per sample, keeping the four evidence states distinct.
export function allelesOf(variant) {
  const fr = variant && typeof variant.variant_allele_fractions === "object" ? variant.variant_allele_fractions : null;
  if (!fr) return [];
  return Object.keys(fr).sort().map((sample) => {
    const v = fr[sample] && typeof fr[sample] === "object" ? fr[sample] : {};
    return { sample, status: evidenceStatus(v.status), value: num(v.value), altDepth: num(v.alt_depth), depth: num(v.depth), reason: v.reason || null };
  });
}

export function zygosityText(variant) {
  const z = variant && typeof variant.zygosity === "object" && variant.zygosity ? variant.zygosity : null;
  if (!z || !z.label) return "Not determined (no genotype recorded)";
  let text = String(z.label);
  if (z.genotype) text += `, GT ${z.genotype}`;
  return text;
}

export function variantsOf(document) {
  return asList(document && document.variants).map((entry, index) => {
    const variant = entry && typeof entry.variant === "object" && entry.variant ? entry.variant : {};
    return {
      index,
      key: variantKey(variant),
      chrom: variant.chrom ?? null,
      pos: variant.pos ?? null,
      ref: variant.ref ?? null,
      alt: variant.alt ?? null,
      filter: variant.filter ?? null,
      type: variant.variant_type || null,
      zygosity: zygosityText(variant),
      alleles: allelesOf(variant),
      acmg: acmgOf(entry),
      errors: asList(entry && entry.errors).map((e) => (typeof e === "string" ? e : e && (e.message || e.stage || JSON.stringify(e)))),
    };
  });
}

// Calls the sequencer could not make. They are "not assessed", never negatives.
export function notAssessedOf(document) {
  const block = document && (document.vcf_calls_not_assessed || document.calls_not_assessed);
  if (!block || typeof block !== "object" || !block.total) return null;
  return {
    total: block.total,
    byReason: block.by_reason && typeof block.by_reason === "object" ? block.by_reason : {},
    truncated: Boolean(block.calls_truncated),
    calls: asList(block.calls).map((c) => ({
      key: variantKey(c),
      genotype: c.genotype || null,
      zygosity: c.genotype ? `Genotype ${c.genotype}` : "Genotype not recorded",
      filter: c.filter || null,
      reasons: asList(c.reasons).map(String),
    })),
  };
}

export function qcOf(document) {
  const metrics = document && typeof document.qc_metrics === "object" && document.qc_metrics ? document.qc_metrics : {};
  const assessment = document && typeof document.qc_assessment === "object" && document.qc_assessment ? document.qc_assessment : null;
  return {
    overall: assessment ? assessment.overall || null : null,
    failed: asList(assessment && assessment.failed).map(String),
    notAssessed: asList(assessment && assessment.not_assessed).map(String),
    metrics: Object.keys(metrics).sort().map((name) => {
      const m = metrics[name] && typeof metrics[name] === "object" ? metrics[name] : {};
      return { name, status: evidenceStatus(m.status), value: m.value ?? null, reason: m.reason || null };
    }),
  };
}

export function modelsOf(document) {
  const s = document && typeof document.ai_model_status === "object" && document.ai_model_status ? document.ai_model_status : {};
  return Object.keys(s).map((name) => {
    const m = s[name] && typeof s[name] === "object" ? s[name] : {};
    return { name, status: String(m.status || "unknown"), reason: m.reason || null };
  });
}

export function runOf(document) {
  const d = document && typeof document === "object" ? document : {};
  const rs = d.run_status && typeof d.run_status === "object" ? d.run_status : {};
  const fc = d.findings_classification && typeof d.findings_classification === "object" ? d.findings_classification : null;
  return {
    complete: d.run_complete === true,
    status: rs.status || null,
    reasons: asList(rs.reasons).map(String),
    assembly: d.assembly || null,
    findings: fc ? { category: fc.category || null, statement: fc.statement || null } : null,
    reviewStatus: d.review_status || null,
  };
}

// Disagreements (doctor overrides) by variant, so each variant row can show its open override.
export function overridesByVariant(claims) {
  const out = new Map();
  for (const c of asList(claims)) {
    if (!c || c.tombstoned || c.claim_type !== "disagree" || !c.variant_key) continue;
    out.set(c.variant_key, c);
  }
  return out;
}

export const CLASSIFICATIONS = Object.freeze([
  "Pathogenic", "Likely Pathogenic", "Uncertain Significance", "Likely Benign", "Benign",
]);
