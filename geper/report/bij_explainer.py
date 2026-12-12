"""BIJ AI explanation layer, tier 1: deterministic explanations of VERIFIED genomic-result documents.

What it does
  Turns ``geper-genomic-result/1`` documents into clinician-facing and patient-facing explanations: what was found, how
  certain it is, what was not analysed, what evidence is missing, which guideline the interpretation follows, and the
  references the documents already carry. Every sentence is a fixed template filled ONLY with values read from the
  document, and every explanation block records the document fields it was built from (``sources``), so a reviewer can trace
  each statement back to the data.

What it must never do (each is enforced by geper/tests/test_bij_explainer.py)
  * invent a finding, a gene, a classification or a number that is not in the document;
  * change a classification (it reads ``interpretation`` and never writes it);
  * diagnose or recommend treatment (no such templates exist, and a vocabulary check refuses them);
  * present an uncertain, unvalidated or unreviewed result as confirmed (the reporting gates in
    shared/analysis_registry.py decide what each audience may see, and this module only explains what they allow).

What it is NOT
  It is not a language model, and it does not retrieve anything over the network. References are the citations already
  present in the documents (provenance, evidence) plus the published guideline each interpretation scheme names. A
  model-based assistant (tier 2) needs the owner's data-protection decision first (docs/GENOMIC_EXPANSION_AUDIT.md, D-AI-1).

Pure stdlib + shared/. No I/O.
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from shared import analysis_registry as ar
from shared import genomic_result as gr

EXPLAINER_VERSION = "bij-explainer/1"

LAYER_TITLES_CLINICIAN: Dict[str, str] = {
    gr.SMALL_VARIANT: "Small variants (SNV/indel)",
    gr.COPY_NUMBER_VARIANT: "Copy-number variants",
    gr.STRUCTURAL_VARIANT: "Structural variants",
    gr.MITOCHONDRIAL: "Mitochondrial DNA",
    gr.REPEAT_EXPANSION: "Repeat expansions",
    gr.RNA: "RNA analysis",
    gr.METHYLATION: "DNA methylation",
    gr.ROH: "Runs of homozygosity (research use only)",
    gr.ANEUPLOIDY: "Whole-chromosome copy-number screen (research use only)",
}
LAYER_TITLES_PATIENT: Dict[str, str] = {
    gr.SMALL_VARIANT: "Small changes in genes",
    gr.COPY_NUMBER_VARIANT: "Missing or extra pieces of DNA",
    gr.STRUCTURAL_VARIANT: "Rearranged pieces of DNA",
    gr.MITOCHONDRIAL: "DNA in the cell's energy centres (mitochondria)",
    gr.REPEAT_EXPANSION: "Repeated stretches of DNA",
    gr.RNA: "How genes are read (RNA)",
    gr.METHYLATION: "Chemical tags on DNA (methylation)",
    gr.ROH: "Long stretches of matching DNA",
    gr.ANEUPLOIDY: "Extra or missing whole chromosomes",
}

# Published guidelines an interpretation scheme may name. Matched by a case-insensitive key contained in the scheme text.
GUIDELINES: Tuple[Tuple[str, str], ...] = (
    (
        "acmg/amp",
        "Richards S, et al. Standards and guidelines for the interpretation of sequence variants. Genet Med. 2015;17:405-424. "
        "doi:10.1038/gim.2015.30",
    ),
    (
        "riggs",
        "Riggs ER, et al. Technical standards for the interpretation and reporting of constitutional copy-number variants. "
        "Genet Med. 2020;22:245-257. doi:10.1038/s41436-019-0686-8",
    ),
    (
        "mccormick",
        "McCormick EM, et al. Specifications of the ACMG/AMP standards and guidelines for mitochondrial DNA variant "
        "interpretation. Hum Mutat. 2020;41:2028-2057. doi:10.1002/humu.24107",
    ),
)

# Machine reason codes (shared/genomic_result.py derive_section_state) -> plain sentences.
_REASON_TEXT: Tuple[Tuple[str, str], ...] = (
    ("qc_failed", "quality control did not pass"),
    ("qc_not_assessed", "quality control was not assessed"),
    ("qc_metrics_absent", "no quality-control measurements were recorded"),
    ("qc_threshold_not_configured", "a quality-control threshold was not configured"),
    ("qc_metric_failed", "a quality-control measurement was below its threshold"),
    ("qc_metric_not_assessed", "a quality-control measurement was not assessed"),
    ("completion_not_attested", "the analysis was not confirmed as complete"),
    ("no_inputs_recorded", "no input files were recorded"),
    ("analysed_scope_not_stated", "the analysed regions were not stated"),
    ("records_not_analysed", "some input records could not be analysed"),
    ("finding_without_interpretation", "a finding has no interpretation"),
    ("invalid_document", "the result document did not pass validation"),
    ("analysis_not_clinically_validated", "this analysis is not yet clinically validated"),
    ("analysis_not_implemented", "this analysis is not available in GEPER"),
    ("not_performed", "this test was not performed"),
)

# Words that must never appear in generated text (diagnosis, treatment, certainty claims).
FORBIDDEN_PHRASES: Tuple[str, ...] = (
    "diagnos",
    "treatment",
    "treat ",
    "therapy",
    "prescri",
    "cure",
    "confirms",
    "confirmed",
    "definitely",
    "you have",
    "you will",
)

_PATIENT_STATE_TEXT: Dict[str, str] = {
    gr.STATE_POSITIVE: (
        "The laboratory found a genetic change in this area that is considered to be, or likely to be, linked to a health "
        "condition. Your clinician will explain what it means for you."
    ),
    gr.STATE_UNCERTAIN: (
        "The laboratory found a genetic change in this area, but there is not enough evidence yet to say whether it affects "
        "health. An uncertain result is not a positive result and not a negative result."
    ),
    gr.STATE_NEGATIVE: (
        "No reportable change was found in the parts of this area that the test could examine. This does not rule out every "
        "genetic cause, because no test examines everything."
    ),
    gr.STATE_UNAVAILABLE: (
        "A result for this area cannot be given in this report. This is not a negative result: it means no conclusion can be "
        "drawn from this part of the testing."
    ),
    gr.STATE_NOT_TESTED: "This area was not part of the testing that was done.",
}

_CLINICIAN_STATE_TEXT: Dict[str, str] = {
    gr.STATE_POSITIVE: "At least one detected finding is classified in the positive (pathogenic/likely pathogenic) range.",
    gr.STATE_UNCERTAIN: "Findings are present but none is a detected positive; at least one is uncertain or unclassified.",
    gr.STATE_NEGATIVE: (
        "No reportable finding within the stated analysed scope; QC, completion and scope were all established. "
        "Regions listed as not analysed are NOT covered by this negative."
    ),
    gr.STATE_UNAVAILABLE: "No conclusion may be drawn from this layer (see reasons). This is not a negative result.",
    gr.STATE_NOT_TESTED: "This layer was not tested for this sample.",
}


def _sub(obj: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    """A nested mapping, or an empty one when the key is missing or not a mapping."""
    value = obj.get(key)
    return value if isinstance(value, Mapping) else {}


def _reason_sentence(code: str) -> Optional[str]:
    for prefix, text in _REASON_TEXT:
        if code == prefix or code.startswith(prefix + ":"):
            detail = code.split(":", 1)[1] if ":" in code else ""
            return f"{text} ({detail})" if detail and prefix.startswith("qc_") else text
    return None


def guideline_references(scheme: Optional[str]) -> List[str]:
    if not isinstance(scheme, str):
        return []
    low = scheme.lower()
    return [ref for key, ref in GUIDELINES if key in low]


def _locus_text(locus: Any) -> Optional[str]:
    if not isinstance(locus, Mapping):
        return None
    chrom, start, end = locus.get("chrom"), locus.get("start"), locus.get("end")
    if chrom is None or start is None:
        return None
    return f"{chrom}:{start}" + (f"-{end}" if end is not None and end != start else "")


def _references(document: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """Citations the document itself carries, plus guideline references for the schemes its findings name. Nothing new."""
    refs: List[Dict[str, Any]] = []
    seen = set()

    def add(text: str, source: str) -> None:
        if text not in seen:
            seen.add(text)
            refs.append({"citation": text, "source": source})

    for i, p in enumerate(document.get("provenance") or []):
        if isinstance(p, Mapping) and p.get("source"):
            version = f" ({p['version']})" if p.get("version") else ""
            add(f"{p['source']}{version}", f"provenance[{i}]")
    for i, f in enumerate(document.get("findings") or []):
        if not isinstance(f, Mapping):
            continue
        interp = _sub(f, "interpretation")
        for ref in guideline_references(interp.get("scheme")):
            add(ref, f"findings[{i}].interpretation.scheme")
        for j, e in enumerate(f.get("evidence") or []):
            if isinstance(e, Mapping):
                for key in ("pmid", "pmids"):
                    vals = e.get(key)
                    for pmid in vals if isinstance(vals, list) else [vals] if vals else []:
                        add(f"PMID:{pmid}", f"findings[{i}].evidence[{j}].{key}")
    return refs


def _missing_evidence(document: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """What the document itself says is missing: not-evaluated criteria/evidence, unanalysed scope, unconsulted sources."""
    out: List[Dict[str, Any]] = []
    for i, f in enumerate(document.get("findings") or []):
        if not isinstance(f, Mapping):
            continue
        for j, e in enumerate(f.get("evidence") or []):
            if isinstance(e, Mapping) and e.get("status") in ("not_consulted", "unknown"):
                out.append(
                    {
                        "text": f"Evidence source {e.get('source')} was not available for finding {f.get('finding_id')}.",
                        "sources": [f"findings[{i}].evidence[{j}]"],
                    }
                )
        interp = _sub(f, "interpretation")
        for code in interp.get("not_evaluated", []) or []:
            out.append(
                {
                    "text": f"Criterion {code} was not evaluated for finding {f.get('finding_id')}.",
                    "sources": [f"findings[{i}].interpretation.not_evaluated"],
                }
            )
    for i, s in enumerate(document.get("unanalysed_scope") or []):
        if isinstance(s, Mapping):
            out.append(
                {"text": f"Not analysed: {s.get('id')} ({s.get('reason')}).", "sources": [f"unanalysed_scope[{i}]"]}
            )
    for i, p in enumerate(document.get("provenance") or []):
        if isinstance(p, Mapping) and p.get("status") == "not_consulted":
            out.append(
                {"text": f"Evidence source {p.get('source')} was not consulted.", "sources": [f"provenance[{i}]"]}
            )
    return out


def _clinician_findings(document: Mapping[str, Any]) -> List[Dict[str, Any]]:
    blocks: List[Dict[str, Any]] = []
    for i, f in enumerate(document.get("findings") or []):
        if not isinstance(f, Mapping):
            continue
        interp = _sub(f, "interpretation")
        parts = [f"Finding {f.get('finding_id')}"]
        locus = _locus_text(f.get("locus"))
        if locus:
            parts.append(f"at {locus}")
        if f.get("description"):
            parts.append(f"({f['description']})")
        sentence = " ".join(parts) + f": call status {f.get('call_status')}"
        if interp.get("classification"):
            sentence += f"; classification '{interp['classification']}'"
        if interp.get("scheme"):
            sentence += f" under {interp['scheme']}"
        sentence += "."
        if f.get("call_status") == gr.CALL_UNCERTAIN:
            sentence += " The call itself did not pass the caller's filters and needs confirmation."
        if interp.get("category") in (gr.CATEGORY_UNCERTAIN, gr.CATEGORY_UNCLASSIFIED):
            sentence += (
                " Evidence is insufficient for a definitive classification; further investigation may be warranted."
            )
        criteria = interp.get("criteria_met")
        if isinstance(criteria, list) and criteria:
            sentence += " Criteria met: " + ", ".join(str(c) for c in criteria) + "."
        conflicts = interp.get("conflicts")
        if isinstance(conflicts, list) and conflicts:
            sentence += " Conflicting evidence recorded: " + "; ".join(str(c) for c in conflicts) + "."
        blocks.append({"text": sentence, "sources": [f"findings[{i}]"]})
    return blocks


def explain_for_clinician(document: Mapping[str, Any]) -> Dict[str, Any]:
    """Clinician-facing explanation of one document, using the clinician reporting gate."""
    state, reasons = ar.presented_section_state(dict(document), ar.AUDIENCE_CLINICIAN)
    layer = document.get("analysis_type")
    summary = [{"text": _CLINICIAN_STATE_TEXT[state], "sources": ["section_state"]}]
    reason_text = [r for r in (_reason_sentence(c) for c in reasons) if r]
    if reason_text:
        summary.append({"text": "Reasons: " + "; ".join(reason_text) + ".", "sources": ["section_state_reasons"]})
    research = "research_use_only" in reasons
    if research:
        summary.append(
            {
                "text": "RESEARCH USE ONLY: this analysis is technically tested but not analytically or clinically "
                "validated. It must not be used for clinical decisions.",
                "sources": ["validation_status"],
            }
        )
    show_findings = state in (gr.STATE_POSITIVE, gr.STATE_UNCERTAIN, gr.STATE_NEGATIVE)
    return {
        "explainer": EXPLAINER_VERSION,
        "audience": ar.AUDIENCE_CLINICIAN,
        "analysis_type": layer,
        "title": LAYER_TITLES_CLINICIAN.get(str(layer), str(layer)),
        "presented_state": state,
        "research_use_only": research,
        "summary": summary,
        "findings": _clinician_findings(document) if show_findings else [],
        "missing_evidence": _missing_evidence(document) if state != gr.STATE_NOT_TESTED else [],
        "limitations": [
            {"text": t, "sources": [f"limitations[{i}]"]} for i, t in enumerate(document.get("limitations") or [])
        ],
        "references": _references(document) if show_findings else [],
    }


def explain_for_patient(document: Mapping[str, Any]) -> Dict[str, Any]:
    """Patient-facing explanation of one document, using the patient reporting gate. No technical identifiers, no
    classification jargon, no follow-up advice (follow-up text comes only from the clinician, in the unified report)."""
    state, _ = ar.presented_section_state(dict(document), ar.AUDIENCE_PATIENT)
    layer = document.get("analysis_type")
    return {
        "explainer": EXPLAINER_VERSION,
        "audience": ar.AUDIENCE_PATIENT,
        "analysis_type": layer,
        "title": LAYER_TITLES_PATIENT.get(str(layer), "Other testing"),
        "presented_state": state,
        "summary": [{"text": _PATIENT_STATE_TEXT[state], "sources": ["section_state"]}],
    }


def patient_state_sentence(state: str) -> Dict[str, Any]:
    """The fixed patient sentence for a presented state (used when the unified report overrides a state)."""
    return {"text": _PATIENT_STATE_TEXT[state], "sources": ["section_state"]}


def text_of(explanation: Mapping[str, Any]) -> str:
    """All generated sentences of an explanation, joined (used by the safety checks)."""
    parts: List[str] = [str(explanation.get("title", ""))]
    for key in ("summary", "findings", "missing_evidence", "limitations"):
        for block in explanation.get(key, []) or []:
            parts.append(str(block.get("text", "")))
    return "\n".join(parts)


def forbidden_phrases_in(text: str, *, allow_from: Sequence[str] = ()) -> List[str]:
    """Forbidden phrases present in generated text. Text copied verbatim from the document (``allow_from``, e.g. its own
    limitations) is excluded, since the explainer did not write it."""
    low = text.lower()
    for quoted in allow_from:
        low = low.replace(str(quoted).lower(), "")
    return [p for p in FORBIDDEN_PHRASES if p in low]
