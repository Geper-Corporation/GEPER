"""D3: findings classification -- P/LP, VUS, unclassified and benign kept DISTINCT, and a VUS never read as a negative.

A run's variants fall into four ACMG/AMP groups, and the report must say which it has, in words a reader cannot take for "nothing
found":

* ``pathogenic_or_likely_pathogenic`` -- classification "Pathogenic" or "Likely Pathogenic".
* ``uncertain_significance``          -- "Uncertain Significance". NOT a negative result, NOT a diagnosis.
* ``benign_or_likely_benign``         -- "Benign" or "Likely Benign".
* ``unclassified``                    -- no usable class (insufficient or missing evidence). NEVER treated as benign.

The category of a document (``classify_findings``), most restrictive first:

``qc_failed``            a measured QC metric is below its configured threshold: nothing may be said about absence of findings.
``analysis_incomplete``  the run is degraded (failed variants, a required source offline): same.
``pathogenic_or_likely_pathogenic`` / ``mixed_pathogenic_and_vus`` / ``vus_only`` / ``insufficient_evidence`` -- by what was found.
``no_reportable_findings`` / ``no_findings``  only here may a negative-result report apply (and the negative-result pathway still
                         demands its own established QC and caller completion; this module never creates a negative).

What this does NOT do: it does not define or alter the ACMG/AMP classification (it reads the class the engine already assigned),
and the WORDING below is an engineering draft until the clinical owner approves it (``WORDING_STATUS``;
docs/CLINICAL_CONFIGURATION_DECISIONS.md). It carries counts and loci already in the report -- no new patient data.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Mapping, Optional

SCHEMA = "geper-findings-classification/1"
WORDING_STATUS = "engineering_draft_pending_clinical_owner_approval"

PLP = frozenset({"Pathogenic", "Likely Pathogenic"})
VUS = frozenset({"Uncertain Significance"})
BENIGN = frozenset({"Benign", "Likely Benign"})

CATEGORY_PLP = "pathogenic_or_likely_pathogenic"
CATEGORY_MIXED = "mixed_pathogenic_and_vus"
CATEGORY_VUS_ONLY = "vus_only"
CATEGORY_INSUFFICIENT = "insufficient_evidence"
CATEGORY_NO_REPORTABLE = "no_reportable_findings"
CATEGORY_NO_FINDINGS = "no_findings"
CATEGORY_INCOMPLETE = "analysis_incomplete"
CATEGORY_QC_FAILED = "qc_failed"

#: the only categories to which a negative-result report can ever apply
NEGATIVE_ELIGIBLE = frozenset({CATEGORY_NO_REPORTABLE, CATEGORY_NO_FINDINGS})

NOT_A_NEGATIVE = (
    "This is NOT a negative result: a variant of uncertain significance cannot be classified as pathogenic or benign with the "
    "evidence available, and its presence does not rule out, or establish, any condition."
)


def variant_class(variant: Any) -> Optional[str]:
    """The ACMG class the engine assigned to one variant result, or None when there is no usable class."""
    interp = variant.get("interpretation") if isinstance(variant, Mapping) else None
    acmg = interp.get("acmg_evaluation") if isinstance(interp, Mapping) else None
    cls = acmg.get("classification") if isinstance(acmg, Mapping) else None
    return cls if isinstance(cls, str) and cls.strip() else None


def _locus(variant: Mapping[str, Any]) -> Dict[str, Any]:
    v = variant.get("variant") if isinstance(variant.get("variant"), Mapping) else {}
    interp = variant.get("interpretation") if isinstance(variant.get("interpretation"), Mapping) else {}
    return {
        "locus": f"{v.get('chrom')}:{v.get('pos')} {v.get('ref')}>{v.get('alt')}",
        "gene": (interp.get("gene") if isinstance(interp, Mapping) else None) or v.get("gene"),
        "classification": variant_class(variant),
    }


def _statement(category: str, counts: Mapping[str, int]) -> str:
    plp, vus, unc = counts[CATEGORY_PLP], counts["uncertain_significance"], counts["unclassified"]
    if category == CATEGORY_QC_FAILED:
        return (
            "Sequencing quality control failed for this run. No statement can be made about the presence or absence of "
            "variants; this report is not a result."
        )
    if category == CATEGORY_INCOMPLETE:
        return (
            "The analysis did not complete for every variant or required source. No statement can be made about the absence "
            "of findings; this report is incomplete."
        )
    if category == CATEGORY_PLP:
        return f"{plp} pathogenic or likely pathogenic variant(s) are reported. Confirm with a qualified reviewer before any use."
    if category == CATEGORY_MIXED:
        return (
            f"{plp} pathogenic or likely pathogenic variant(s) and {vus} variant(s) of uncertain significance are reported "
            "separately. The variant(s) of uncertain significance are not diagnostic and are not a basis for clinical "
            "decisions on their own."
        )
    if category == CATEGORY_VUS_ONLY:
        return (
            f"No pathogenic or likely pathogenic variant was identified among the variants analysed. {vus} variant(s) of "
            f"uncertain significance are reported below. {NOT_A_NEGATIVE}"
        )
    if category == CATEGORY_INSUFFICIENT:
        return (
            f"{unc} variant(s) could not be classified because the evidence was insufficient or unavailable. A missing "
            "classification is not evidence that a variant is benign. This is NOT a negative result."
        )
    return (
        "No pathogenic, likely pathogenic or uncertain-significance variant was identified in the analysed scope. This does "
        "not rule out any genetic condition; see the negative-result limitations."
    )


def classify_findings(
    variants: Iterable[Any],
    *,
    qc_assessment: Optional[Mapping[str, Any]] = None,
    run_status: Optional[Mapping[str, Any]] = None,
    negative_outcome: Optional[str] = None,
    calls_not_assessed: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Classify a run's findings. `variants` are the engine's variant results; `qc_assessment` is ``evaluate_qc``'s output;
    `run_status` the PIPE-13 run status; `negative_outcome` the outcome code of a negative-result block when the document has one
    (``qc_failed`` / ``analysis_incomplete`` take precedence like the measured facts do)."""
    items: List[Any] = list(variants or [])
    counts = {CATEGORY_PLP: 0, "uncertain_significance": 0, "benign_or_likely_benign": 0, "unclassified": 0}
    vus_variants: List[Dict[str, Any]] = []
    unclassified_variants: List[Dict[str, Any]] = []
    for item in items:
        cls = variant_class(item)
        if cls in PLP:
            counts[CATEGORY_PLP] += 1
        elif cls in VUS:
            counts["uncertain_significance"] += 1
            if isinstance(item, Mapping):
                vus_variants.append(_locus(item))
        elif cls in BENIGN:
            counts["benign_or_likely_benign"] += 1
        else:  # None, or a class this code does not know: never benign, never dropped
            counts["unclassified"] += 1
            if isinstance(item, Mapping):
                unclassified_variants.append(_locus(item))

    qc_overall = qc_assessment.get("overall") if isinstance(qc_assessment, Mapping) else None
    degraded = isinstance(run_status, Mapping) and run_status.get("status") == "degraded"
    if qc_overall == "fail" or negative_outcome == "qc_failed":
        category = CATEGORY_QC_FAILED
    elif degraded or negative_outcome == "analysis_incomplete":
        category = CATEGORY_INCOMPLETE
    elif counts[CATEGORY_PLP] and counts["uncertain_significance"]:
        category = CATEGORY_MIXED
    elif counts[CATEGORY_PLP]:
        category = CATEGORY_PLP
    elif counts["unclassified"]:
        category = CATEGORY_INSUFFICIENT
    elif counts["uncertain_significance"]:
        category = CATEGORY_VUS_ONLY
    elif counts["benign_or_likely_benign"]:
        category = CATEGORY_NO_REPORTABLE
    else:
        category = CATEGORY_NO_FINDINGS
    # RULE: calls the sequencer could not make (no-call GT, FILTER not PASS) are listed as not assessed and are never read as
    # a negative. A run that would otherwise be negative-eligible is therefore incomplete; a P/LP or VUS finding is unchanged.
    if category in NEGATIVE_ELIGIBLE and isinstance(calls_not_assessed, Mapping) and calls_not_assessed.get("total"):
        category = CATEGORY_INCOMPLETE
    return {
        "schema": SCHEMA,
        "category": category,
        "counts": counts,
        "negative_eligible": category in NEGATIVE_ELIGIBLE,
        "statement": _statement(category, counts),
        "vus_variants": vus_variants,
        "unclassified_variants": unclassified_variants,
        "wording_status": WORDING_STATUS,
    }


def findings_disclosure_text(document: Mapping[str, Any]) -> Optional[str]:
    """The reviewer-visible disclosure every renderer prints for a document whose findings are not a plain P/LP result: VUS-only,
    mixed, insufficient evidence, incomplete, QC failed. None for a plain P/LP document or one without the block (an older
    document), and for a negative-eligible category (the negative-result block speaks there)."""
    block = document.get("findings_classification") if isinstance(document, Mapping) else None
    if not isinstance(block, Mapping):
        return None
    category = block.get("category")
    if category in (CATEGORY_PLP,) or category in NEGATIVE_ELIGIBLE or not isinstance(block.get("statement"), str):
        return None
    extra = ""
    vus = block.get("vus_variants") or []
    if vus:
        extra = " Variants of uncertain significance: " + "; ".join(
            f"{v.get('gene') or 'gene unknown'} {v.get('locus')}" for v in vus if isinstance(v, Mapping)
        ) + "."
    return f"Findings classification ({category}): {block['statement']}{extra}"
