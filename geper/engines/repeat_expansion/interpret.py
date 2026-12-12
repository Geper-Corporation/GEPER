"""Allele and locus interpretation against the catalogue thresholds (ruleset ``geper-repeat-ruleset/1``).

Allele rules
  1. Sizing reliability. An allele's size is a LOWER-BOUND ESTIMATE when its read support is INREPEAT or FLANKING (no read
     spans the whole repeat), or when the upper bound of its confidence interval, in base pairs (units x motif length),
     is at least the configured read length. A lower-bound allele never carries an exact size.
  2. A reliably sized allele is categorised on its CONFIDENCE INTERVAL, not its point estimate. When the interval spans a
     category boundary the allele is read as the more uncertain reading: interpretation ``uncertain``, classification the
     most severe uncertain category spanned, and a note says so.
  3. A lower-bound allele is categorised on its lower bound. If the lower bound is already in a positive category the
     allele is ``positive``; otherwise it is ``uncertain`` (expansion suspected). Either way orthogonal confirmation is
     required.

Locus rules
  * Dominant and X-linked loci: positive if any allele is positive, else uncertain if any is uncertain, else benign.
    X-linked loci are reported per allele exactly as the caller gave them; sex is never inferred and hemizygosity is never
    assumed.
  * Recessive loci (FXN): positive only when BOTH alleles are positive. One positive allele is a carrier: ``uncertain``.
    Any allele count other than two is ``uncertain``.
  * call_status is ``uncertain`` when any allele is a lower-bound estimate whose own category is not positive; otherwise
    ``detected``.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from .catalogue import AUTOSOMAL_RECESSIVE, Category, Locus
from .parsers import AlleleCall

RULESET_ID = "geper-repeat-ruleset/1"
SCHEME = "geper-repeat-catalogue-thresholds"

LOWER_BOUND_NOTE = (
    "expansion suspected; size estimate unreliable beyond read length; confirm by an orthogonal method "
    "(repeat-primed PCR / Southern blot / long-read)"
)
CI_SPAN_NOTE = (
    "confidence interval spans a category boundary ({spanned}); classified as the more uncertain reading ({chosen})"
)
SEX_NOT_INFERRED_NOTE = (
    "X-linked locus: alleles are reported exactly as the caller reported them; sex is not inferred and hemizygosity is "
    "not assumed"
)

_RANK = {"benign": 0, "uncertain": 1, "positive": 2}


def _most_severe_uncertain(spanned: Sequence[Category]) -> Optional[Category]:
    unc = [c for c in spanned if c.interpretation_category == "uncertain"]
    return unc[-1] if unc else None


def interpret_allele(locus: Locus, allele: AlleleCall, read_length_bp: int, index: int) -> Dict[str, Any]:
    motif_len = len(locus.motif)
    lb_reasons: List[str] = []
    if allele.support in ("INREPEAT", "FLANKING"):
        lb_reasons.append(f"read_support_{allele.support}")
    if allele.ci_high * motif_len >= read_length_bp:
        lb_reasons.append(f"ci_upper_bound_{allele.ci_high * motif_len}bp_at_or_beyond_read_length_{read_length_bp}bp")
    notes: List[str] = []
    out: Dict[str, Any] = {
        "allele_index": index,
        "gt_allele": allele.gt_index,
        "caller_estimate_repeat_units": allele.repeat_units,
        "ci_repeat_units": [allele.ci_low, allele.ci_high],
        "read_support": allele.support,
    }
    if lb_reasons:
        cat = locus.category_for(allele.ci_low)
        spanned = locus.categories_overlapping(allele.ci_low, None)
        if cat.interpretation_category == "positive":
            category, classification = "positive", cat.name
        else:
            category, classification = "uncertain", "expansion_suspected"
        notes.append(LOWER_BOUND_NOTE)
        out.update(
            sizing="lower_bound_estimate",
            exact_size_repeat_units=None,
            lower_bound_repeat_units=allele.ci_low,
            lower_bound_reasons=lb_reasons,
            lower_bound_category=cat.name,
            categories_spanned=[c.name for c in spanned],
            classification=classification,
            category=category,
            orthogonal_confirmation_required=True,
        )
    else:
        spanned = locus.categories_overlapping(allele.ci_low, allele.ci_high)
        if len(spanned) == 1:
            chosen: Optional[Category] = spanned[0]
            category = spanned[0].interpretation_category
            classification = spanned[0].name
        else:
            chosen = _most_severe_uncertain(spanned)
            category = "uncertain"
            classification = chosen.name if chosen is not None else "boundary_spanning_unresolved"
            notes.append(CI_SPAN_NOTE.format(spanned="|".join(c.name for c in spanned), chosen=classification))
        out.update(
            sizing="spanning_reads_within_read_length",
            exact_size_repeat_units=allele.repeat_units,
            lower_bound_repeat_units=None,
            lower_bound_reasons=[],
            categories_spanned=[c.name for c in spanned],
            classification=classification,
            category=category,
            orthogonal_confirmation_required=False,
        )
    out["notes"] = notes
    return out


def interpret_locus(locus: Locus, alleles: Sequence[AlleleCall], read_length_bp: int) -> Dict[str, Any]:
    """Interpret one locus genotype. Returns call_status, interpretation fields, per-allele detail and notes."""
    per_allele = [interpret_allele(locus, a, read_length_bp, i) for i, a in enumerate(alleles)]
    cats = [a["category"] for a in per_allele]
    notes: List[str] = []
    for a in per_allele:
        for n in a["notes"]:
            if n not in notes:
                notes.append(n)

    if not per_allele:  # defensive; the engine never calls with zero alleles
        category, classification = "unclassified", "no_alleles"
    elif locus.inheritance == AUTOSOMAL_RECESSIVE:
        if len(per_allele) != 2:
            category, classification = "uncertain", "allele_count_not_two_for_biallelic_locus"
            notes.append("recessive locus: two alleles are required to assess biallelic status")
        elif cats == ["positive", "positive"]:
            category = "positive"
            classification = "biallelic_" + "+".join(a["classification"] for a in per_allele)
        elif "positive" in cats:
            category = "uncertain"
            other = per_allele[cats.index("positive") ^ 1]
            classification = (
                "monoallelic_expansion_carrier"
                if other["category"] == "benign"
                else "one_positive_allele_and_one_uncertain_allele"
            )
            notes.append("recessive locus: one expanded allele indicates a carrier, not an affected genotype")
        elif "uncertain" in cats:
            category, classification = "uncertain", "uncertain_allele_present"
        else:
            category, classification = "benign", "normal"
    else:
        top = max(per_allele, key=lambda a: (_RANK[a["category"]], a["ci_repeat_units"][0]))
        category, classification = top["category"], top["classification"]

    if locus.inheritance == "x_linked":
        notes.append(SEX_NOT_INFERRED_NOTE)

    unreliable_non_positive = any(
        a["sizing"] == "lower_bound_estimate" and a["category"] != "positive" for a in per_allele
    )
    return {
        "call_status": "uncertain" if unreliable_non_positive else "detected",
        "category": category,
        "classification": classification,
        "alleles": per_allele,
        "orthogonal_confirmation_required": any(a["orthogonal_confirmation_required"] for a in per_allele),
        "notes": notes,
    }
