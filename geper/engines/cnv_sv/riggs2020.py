"""CNV interpretation per the ACMG/ClinGen technical standard (Riggs et al. 2020, Genet Med 22:245-257, Tables 1 and 2).

Only criteria that can be COMPUTED from the explicit inputs (gene intervals, ClinGen dosage records, benign CNV regions,
exon structures, HI-predictor counts) are scored. Everything else is recorded ``not_evaluated`` with a reason, never guessed:

  * Sections 4 (case reports, case-control, de novo, segregation, population frequency) and 5 (inheritance and family
    history) always: they need case, literature or family data this engine does not have.
  * Loss 2E and gain 2I (PVS1 strength for intragenic events): only the trivially computable "no exon involved" case of
    loss 2E is scored (PVS1 not applicable, 0); frame / NMD / critical-region assessment is not implemented.
  * Gain 2J / 2K: phenotype-dependent.
  * Any criterion whose input dataset was not supplied.

Point values (centipoints, so 0.90 == 90 and no float drift at the 0.89 / 0.90 / 0.98 / 0.99 boundaries) were checked
against the PMC full text of Riggs et al. 2020 (PMC7313390) on 2026-12-08. Where the paper gives a range, the suggested
default is used. RULESET_STATUS says this transcription has not had clinical review.

Combination policy (the paper says only that points are summed; it does not address repeated codes):
  * each criterion code is counted at most once (two established HI genes completely deleted score 2A once: 1.00);
  * mutually exclusive benign-comparison codes (loss 2F/2G; gain 2C-2G) count once, the strongest applying instance;
  * different codes are summed.

Robustness: the score bounds reachable if every not_evaluated criterion of sections 1-3 were scored are computed. A Likely
benign / Benign class whose upper bound leaves the benign classes is reported with category ``uncertain``: a missing fact
never yields a benign (negative) result. Sections 4 and 5 are excluded from the bound (they are never evaluated; the
limitation is stated on every result).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .reference_data import (
    BENIGN_GAIN,
    BENIGN_LOSS,
    DOSAGE_KIND_REGION,
    DosageRecord,
    ExonStructure,
    GeneInterval,
    ReferenceBundle,
)

LOSS = "loss"
GAIN = "gain"

RULESET_VERSION = "riggs2020_cnv/1"
RULESET_STATUS = "transcribed_pending_clinical_review"
SCHEME = "ACMG/ClinGen CNV technical standard (Riggs et al. 2020, Genet Med 22:245-257)"

MET = "met"
NOT_MET = "not_met"
NOT_EVALUATED = "not_evaluated"
SUPERSEDED = "superseded"  # applies, but a stronger code of the same mutually exclusive group was counted

PATHOGENIC = "Pathogenic"
LIKELY_PATHOGENIC = "Likely pathogenic"
VUS = "Uncertain significance"
LIKELY_BENIGN = "Likely benign"
BENIGN = "Benign"

CATEGORY_POSITIVE = "positive"
CATEGORY_UNCERTAIN = "uncertain"
CATEGORY_BENIGN = "benign"

_CATEGORY = {
    PATHOGENIC: CATEGORY_POSITIVE,
    LIKELY_PATHOGENIC: CATEGORY_POSITIVE,
    VUS: CATEGORY_UNCERTAIN,
    LIKELY_BENIGN: CATEGORY_BENIGN,
    BENIGN: CATEGORY_BENIGN,
}


def classify_points(centipoints: int) -> str:
    """Riggs et al. 2020 thresholds: >=0.99 P; 0.90-0.98 LP; -0.89-0.89 VUS; -0.90 to -0.98 LB; <=-0.99 B."""
    if centipoints >= 99:
        return PATHOGENIC
    if centipoints >= 90:
        return LIKELY_PATHOGENIC
    if centipoints > -90:
        return VUS
    if centipoints > -99:
        return LIKELY_BENIGN
    return BENIGN


def category_for(classification: str) -> str:
    return _CATEGORY[classification]


@dataclass(frozen=True)
class CriterionDef:
    code: str
    section: int
    description: str
    points: int  # centipoints awarded when met (the paper's suggested default)
    max_points: int  # largest value the paper allows (upper bound for not_evaluated)
    min_points: int  # smallest value the paper allows (lower bound for not_evaluated)


def _d(
    code: str, section: int, description: str, points: int, hi: Optional[int] = None, lo: Optional[int] = None
) -> CriterionDef:
    return CriterionDef(
        code, section, description, points, max(points, 0) if hi is None else hi, min(points, 0) if lo is None else lo
    )


LOSS_CRITERIA: Tuple[CriterionDef, ...] = (
    _d("1A", 1, "Contains protein-coding or other known functionally important elements", 0),
    _d("1B", 1, "Does not contain protein-coding or any known functionally important elements", -60),
    _d("2A", 2, "Complete overlap of an established HI gene or genomic region", 100),
    _d(
        "2B",
        2,
        "Partial overlap of an established HI genomic region (causative gene / critical region not included)",
        0,
    ),
    _d("2C-1", 2, "Partial overlap with the 5' end of an established HI gene, coding sequence involved", 90, 100, 45),
    _d("2C-2", 2, "Partial overlap with the 5' end of an established HI gene, only the 5' UTR involved", 0, 45, 0),
    _d("2D-1", 2, "Partial overlap with the 3' end of an established HI gene, only the 3' UTR involved", 0),
    _d(
        "2D-2",
        2,
        "Only the last exon of an HI gene involved; other established pathogenic variants in that exon",
        90,
        90,
        45,
    ),
    _d(
        "2D-3",
        2,
        "Only the last exon of an HI gene involved; no other established pathogenic variants in it",
        30,
        45,
        0,
    ),
    _d(
        "2D-4",
        2,
        "Includes exons of an HI gene other than the last exon; nonsense-mediated decay expected",
        90,
        100,
        45,
    ),
    _d("2E", 2, "Both breakpoints within the same established HI gene (PVS1 strength)", 0, 90, 0),
    _d("2F", 2, "Completely contained within an established benign CNV region", -100),
    _d("2G", 2, "Overlaps an established benign CNV but includes additional genomic material", 0),
    _d("2H", 2, "Two or more HI predictors suggest at least one gene in the interval is haploinsufficient", 15),
    _d("3A", 3, "0-24 protein-coding genes wholly or partially included", 0),
    _d("3B", 3, "25-34 protein-coding genes wholly or partially included", 45),
    _d("3C", 3, "35 or more protein-coding genes wholly or partially included", 90),
    _d(
        "4",
        4,
        "Section 4: detailed evaluation of genomic evidence from published literature, public databases and "
        "internal lab data (4A-4O)",
        0,
        0,
        0,
    ),
    _d("5", 5, "Section 5: evaluation of inheritance pattern / family history for the patient (5A-5H)", 0, 0, 0),
)

GAIN_CRITERIA: Tuple[CriterionDef, ...] = (
    _d("1A", 1, "Contains protein-coding or other known functionally important elements", 0),
    _d("1B", 1, "Does not contain protein-coding or any known functionally important elements", -60),
    _d("2A", 2, "Complete overlap of an established TS gene or minimal critical region", 100),
    _d("2B", 2, "Partial overlap of an established TS region (causative gene / critical region not included)", 0),
    _d("2C", 2, "Identical in gene content to an established benign copy-number gain", -100),
    _d("2D", 2, "Smaller than an established benign gain; breakpoints do not interrupt protein-coding genes", -100),
    _d(
        "2E", 2, "Smaller than an established benign gain; breakpoint(s) potentially interrupt a protein-coding gene", 0
    ),
    _d(
        "2F",
        2,
        "Larger than an established benign gain; does not include additional protein-coding genes",
        -100,
        0,
        -100,
    ),
    _d("2G", 2, "Overlaps an established benign gain but includes additional genomic material", 0),
    _d("2H", 2, "An established HI gene is fully contained within the gain", 0),
    _d("2I", 2, "Both breakpoints within the same established HI gene (PVS1 strength)", 0, 90, 0),
    _d("2J", 2, "One breakpoint within an established HI gene; phenotype inconsistent with LoF or unknown", 0),
    _d("2K", 2, "One breakpoint within an established HI gene; highly specific phenotype consistent with LoF", 45),
    _d("2L", 2, "One or both breakpoints within protein-coding genes of no established clinical significance", 0),
    _d("3A", 3, "0-34 protein-coding genes wholly or partially included", 0),
    _d("3B", 3, "35-49 protein-coding genes wholly or partially included", 45),
    _d("3C", 3, "50 or more protein-coding genes wholly or partially included", 90),
    _d(
        "4",
        4,
        "Section 4: detailed evaluation of genomic evidence from published literature, public databases and "
        "internal lab data (4A-4O)",
        0,
        0,
        0,
    ),
    _d("5", 5, "Section 5: evaluation of inheritance pattern / family history for the patient (5A-5H)", 0, 0, 0),
)

#: Mutually exclusive groups: counted once; bounds use the group's extreme, not a sum.
_GROUPS = {
    LOSS: (("1A", "1B"), ("2F", "2G"), ("2D-2", "2D-3"), ("3A", "3B", "3C")),
    GAIN: (("1A", "1B"), ("2C", "2D", "2E", "2F", "2G"), ("2J", "2K"), ("3A", "3B", "3C")),
}
#: Benign-comparison groups in which only the strongest (most negative) applying code is counted.
_BENIGN_GROUP = {LOSS: ("2F", "2G"), GAIN: ("2C", "2D", "2E", "2F", "2G")}

_SECTION_4_5_REASON = (
    "needs case-level, literature, population-frequency or family data; this engine has no such input and never guesses"
)


@dataclass
class CriterionResult:
    code: str
    section: int
    description: str
    status: str = NOT_MET
    points: int = 0
    reasons: List[str] = field(default_factory=list)
    evidence: List[Dict[str, Any]] = field(default_factory=list)
    #: met for one instance, but another instance could not be evaluated (e.g. a second gene lacks exon structure)
    also_pending: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "section": self.section,
            "description": self.description,
            "status": self.status,
            "another_instance_not_evaluated": self.also_pending,
            "points": self.points / 100 if self.status == MET else 0.0,
            "reasons": list(self.reasons),
            "evidence": list(self.evidence),
        }


@dataclass
class CnvInterpretation:
    direction: str
    interval: Tuple[str, int, int]
    criteria: List[CriterionResult]
    total: int
    classification: str
    category: str
    upper_bound: int
    lower_bound: int
    notes: List[str]
    protein_coding_genes: Optional[List[str]]

    @property
    def robust(self) -> bool:
        cls = self.classification
        return classify_points(self.upper_bound) == cls and classify_points(self.lower_bound) == cls

    def to_dict(self) -> Dict[str, Any]:
        return {
            "scheme": SCHEME,
            "ruleset": RULESET_VERSION,
            "ruleset_status": RULESET_STATUS,
            "direction": self.direction,
            "interval": {"chrom": self.interval[0], "start": self.interval[1], "end": self.interval[2]},
            "total_points": self.total / 100,
            "classification": self.classification,
            "category": self.category,
            "score_bounds_if_unevaluated_sections_1_3_were_scored": {
                "lower": self.lower_bound / 100,
                "upper": self.upper_bound / 100,
                "classification_at_lower": classify_points(self.lower_bound),
                "classification_at_upper": classify_points(self.upper_bound),
            },
            "robust_to_unevaluated_criteria": self.robust,
            "protein_coding_genes": self.protein_coding_genes,
            "criteria": [c.to_dict() for c in self.criteria],
            "notes": list(self.notes),
        }


class _Scorer:
    def __init__(self, direction: str) -> None:
        defs = LOSS_CRITERIA if direction == LOSS else GAIN_CRITERIA
        self.direction = direction
        self.defs = {d.code: d for d in defs}
        self.results: Dict[str, CriterionResult] = {
            d.code: CriterionResult(d.code, d.section, d.description) for d in defs
        }

    def met(
        self, code: str, evidence: Dict[str, Any], points: Optional[int] = None, reason: Optional[str] = None
    ) -> None:
        r = self.results[code]
        p = self.defs[code].points if points is None else points
        if r.status != MET or abs(p) > abs(r.points):
            r.points = p
        r.status = MET
        r.evidence.append(evidence)
        if reason:
            r.reasons.append(reason)

    def pending(self, code: str, reason: str, evidence: Optional[Dict[str, Any]] = None) -> None:
        r = self.results[code]
        if r.status == NOT_MET:
            r.status = NOT_EVALUATED
        elif r.status == MET:
            r.also_pending = True
        if reason not in r.reasons:
            r.reasons.append(reason)
        if evidence:
            r.evidence.append(evidence)

    def not_met(self, code: str, reason: str) -> None:
        r = self.results[code]
        if r.status == NOT_MET and reason not in r.reasons:
            r.reasons.append(reason)

    def resolve_benign_group(self) -> None:
        group = [self.results[c] for c in _BENIGN_GROUP[self.direction] if self.results[c].status == MET]
        if len(group) < 2:
            return
        best = min(group, key=lambda r: (r.points, _BENIGN_GROUP[self.direction].index(r.code)))
        for r in group:
            if r is not best:
                r.status = SUPERSEDED
                r.reasons.append(f"superseded by {best.code} (mutually exclusive benign-comparison codes count once)")

    def total(self) -> int:
        return sum(r.points for r in self.results.values() if r.status == MET)

    @staticmethod
    def _is_pending(r: CriterionResult) -> bool:
        return r.status == NOT_EVALUATED or (r.status == MET and r.also_pending)

    def bounds(self, total: int) -> Tuple[int, int]:
        grouped = {c for g in _GROUPS[self.direction] for c in g}
        hi = lo = 0
        for code, r in self.results.items():
            if code in grouped or not self._is_pending(r) or r.section >= 4:
                continue
            current = r.points if r.status == MET else 0
            hi += max(0, self.defs[code].max_points - max(current, 0))
            lo += min(0, self.defs[code].min_points - min(current, 0))
        for g in _GROUPS[self.direction]:
            pend = [self.defs[c] for c in g if self._is_pending(self.results[c])]
            if not pend:
                continue
            current = sum(self.results[c].points for c in g if self.results[c].status == MET)
            hi += max(0, max(d.max_points for d in pend) - max(current, 0))
            lo += min(0, min(d.min_points for d in pend) - min(current, 0))
        return total + hi, total + lo


def _contains(s: int, e: int, a_start: int, a_end: int) -> bool:
    return s <= a_start and e >= a_end


def _cuts(s: int, e: int, a_start: int, a_end: int) -> bool:
    """A CNV boundary falls strictly inside [a_start, a_end] (the element is interrupted, not wholly included)."""
    return (a_start < s <= a_end) or (a_start <= e < a_end)


def _dose_ev(d: DosageRecord) -> Dict[str, Any]:
    return {
        "kind": d.kind,
        "id": d.identifier,
        "chrom": d.chrom,
        "start": d.start,
        "end": d.end,
        "hi_score": d.hi_score,
        "ts_score": d.ts_score,
    }


def _section1(
    sc: _Scorer, ref: ReferenceBundle, chrom: str, s: int, e: int, genes: Optional[List[GeneInterval]]
) -> None:
    if genes is None:
        for code in ("1A", "1B"):
            sc.pending(code, "gene annotation not supplied")
        return
    elements = ref.elements_overlapping(chrom, s, e)
    dosage = ref.dosage_overlapping(chrom, s, e)
    curated = sorted({d.identifier for d in dosage or [] if d.established_hi or d.established_ts})
    if genes or elements or curated:
        sc.met(
            "1A",
            {
                "genes": sorted({g.symbol for g in genes}),
                "functional_elements": sorted({x.identifier for x in elements or []}),
                "established_dosage_sensitive_genes_or_regions": curated,
            },
        )
        sc.not_met("1B", "the interval contains annotated genes, functional elements or dosage-sensitive regions")
        return
    unassessed = [
        name
        for name, data in (("regulatory/functional elements", elements), ("ClinGen dosage regions", dosage))
        if data is None
    ]
    note = (
        "no annotated gene" + ("" if elements is None else " or supplied functional element") + " overlaps the interval"
    )
    if unassessed:
        note += "; not supplied and not assessed: " + ", ".join(unassessed)
    sc.met("1B", {"genes": [], "not_assessed": unassessed}, reason=note)
    sc.not_met("1A", note)


def _section3(sc: _Scorer, coding: Optional[List[str]]) -> None:
    if coding is None:
        for code in ("3A", "3B", "3C"):
            sc.pending(code, "gene annotation not supplied")
        return
    n = len(coding)
    b1, b2 = (25, 35) if sc.direction == LOSS else (35, 50)
    code = "3A" if n < b1 else ("3B" if n < b2 else "3C")
    sc.met(code, {"protein_coding_gene_count": n})
    for other in ("3A", "3B", "3C"):
        if other != code:
            sc.not_met(other, f"{n} protein-coding genes")


def _hi_partial_with_structure(sc: _Scorer, s: int, e: int, x: ExonStructure, ev: Dict[str, Any]) -> None:
    """Loss 2C-2E for an established HI gene the CNV only partly covers, from its transcript structure."""
    ev = {**ev, "transcript": x.transcript, "strand": x.strand}
    left_in, right_in = s > x.start, e < x.end
    if left_in and right_in:
        exons_hit = [ex for ex in x.exons if ex[0] <= e and ex[1] >= s]
        if not exons_hit:
            sc.met(
                "2E", {**ev, "exons_involved": 0}, 0, "intragenic deletion involving no exon: PVS1 not applicable (0)"
            )
        else:
            sc.pending(
                "2E",
                "intragenic deletion involving exons: PVS1 strength (reading frame, NMD, critical region) is not "
                "implemented",
                {**ev, "exons_involved": len(exons_hit)},
            )
        return
    if not left_in and not right_in:
        sc.met("2A", {**ev, "basis": "every exon of the transcript is within the deletion"})
        return
    covers_left = not left_in  # the deletion runs over the transcript's leftmost (lowest-coordinate) end
    five_prime = covers_left == (x.strand == "+")
    if five_prime:
        coding = e >= x.cds_start if x.strand == "+" else s <= x.cds_end
        sc.met("2C-1" if coding else "2C-2", {**ev, "coding_sequence_involved": coding})
        return
    only_utr = s > x.cds_end if x.strand == "+" else e < x.cds_start
    if only_utr:
        sc.met("2D-1", {**ev, "only_3prime_utr": True})
        return
    pen = x.penultimate_exon
    other_exons = pen is not None and (pen[1] >= s if x.strand == "+" else pen[0] <= e)
    if other_exons:
        sc.met("2D-4", {**ev, "exons_other_than_last_involved": True})
    elif x.last_exon_pathogenic_variants is True:
        sc.met("2D-2", {**ev, "only_last_exon": True, "last_exon_pathogenic_variants": True})
    elif x.last_exon_pathogenic_variants is False:
        sc.met("2D-3", {**ev, "only_last_exon": True, "last_exon_pathogenic_variants": False})
    else:
        reason = "only the last exon is involved; whether pathogenic variants are reported in it was not supplied"
        sc.pending("2D-2", reason, ev)
        sc.pending("2D-3", reason, ev)


def _loss_section2(
    sc: _Scorer, ref: ReferenceBundle, chrom: str, s: int, e: int, genes: Optional[List[GeneInterval]]
) -> None:
    dosage = ref.dosage_overlapping(chrom, s, e)
    hi_codes = ("2A", "2B", "2C-1", "2C-2", "2D-1", "2D-2", "2D-3", "2D-4", "2E")
    if dosage is None:
        for code in hi_codes:
            sc.pending(code, "ClinGen dosage-sensitivity data not supplied")
    else:
        hi = [d for d in dosage if d.established_hi]
        for d in hi:
            ev = _dose_ev(d)
            if _contains(s, e, d.start, d.end):
                sc.met("2A", ev)
            elif d.kind == DOSAGE_KIND_REGION:
                sc.met("2B", ev, reason="partial overlap of an established HI region")
            else:
                structure = None if ref.exon_structures is None else ref.exon_structures.get(d.identifier)
                if structure is not None and structure.chrom == d.chrom:
                    _hi_partial_with_structure(sc, s, e, structure, ev)
                else:
                    why = f"partial overlap of established HI gene {d.identifier}: exon structure not supplied"
                    if s > d.start and e < d.end:
                        sc.pending("2E", why, ev)
                    else:
                        for code in ("2C-1", "2C-2", "2D-1", "2D-2", "2D-3", "2D-4"):
                            sc.pending(code, why, ev)
        for code in hi_codes:
            sc.not_met(
                code,
                "no established HI gene or region (ClinGen HI score 3) overlaps the interval"
                if not hi
                else "does not apply to the established HI genes/regions overlapped",
            )

    benign = ref.benign_overlapping(chrom, s, e)
    if benign is None:
        sc.pending("2F", "established benign CNV regions not supplied")
        sc.pending("2G", "established benign CNV regions not supplied")
    else:
        losses = [b for b in benign if b.cnv_type == BENIGN_LOSS]
        for b in losses:
            ev = {"id": b.identifier, "chrom": b.chrom, "start": b.start, "end": b.end, "source": b.source}
            sc.met("2F" if _contains(b.start, b.end, s, e) else "2G", ev)
        if not losses:
            sc.not_met("2F", "no established benign loss region overlaps the interval")
            sc.not_met("2G", "no established benign loss region overlaps the interval")

    if ref.hi_predictor_counts is None:
        sc.pending("2H", "haploinsufficiency predictor scores not supplied")
    elif genes is None:
        sc.pending("2H", "gene annotation not supplied")
    else:
        hits = sorted(g.symbol for g in genes if g.protein_coding and ref.hi_predictor_counts.get(g.symbol, 0) >= 2)
        if hits:
            sc.met("2H", {"genes_with_two_or_more_hi_predictors": hits})
        else:
            sc.not_met("2H", "no gene in the interval has two or more supplied HI predictors")


def _gain_section2(
    sc: _Scorer, ref: ReferenceBundle, chrom: str, s: int, e: int, genes: Optional[List[GeneInterval]]
) -> None:
    dosage = ref.dosage_overlapping(chrom, s, e)
    if dosage is None:
        for code in ("2A", "2B", "2H", "2I", "2J", "2K", "2L"):
            sc.pending(code, "ClinGen dosage-sensitivity data not supplied")
    else:
        ts = [d for d in dosage if d.established_ts]
        for d in ts:
            if _contains(s, e, d.start, d.end):
                sc.met("2A", _dose_ev(d))
            else:
                sc.met("2B", _dose_ev(d), reason="partial overlap of an established TS gene/region")
        if not ts:
            sc.not_met("2A", "no established TS gene or region (ClinGen TS score 3) overlaps the interval")
            sc.not_met("2B", "no established TS gene or region (ClinGen TS score 3) overlaps the interval")
        hi_genes = [d for d in dosage if d.established_hi and d.kind != DOSAGE_KIND_REGION]
        for d in hi_genes:
            if _contains(s, e, d.start, d.end):
                sc.met("2H", _dose_ev(d))
            elif s > d.start and e < d.end:
                sc.pending(
                    "2I",
                    "both breakpoints in an established HI gene: PVS1 strength for an intragenic gain (tandem "
                    "orientation, reading frame) is not implemented",
                    _dose_ev(d),
                )
            else:
                why = "one breakpoint in an established HI gene: 2J vs 2K depends on the patient's phenotype"
                sc.pending("2J", why, _dose_ev(d))
                sc.pending("2K", why, _dose_ev(d))
        for code in ("2H", "2I", "2J", "2K"):
            sc.not_met(code, "no established HI gene (ClinGen HI score 3) is involved in this way")
        if genes is None:
            sc.pending("2L", "gene annotation not supplied")
        else:
            established = {d.identifier for d in dosage if d.established_hi or d.established_ts}
            cut = sorted(
                g.symbol
                for g in genes
                if g.protein_coding and g.symbol not in established and _cuts(s, e, g.start, g.end)
            )
            if cut:
                sc.met("2L", {"genes_interrupted": cut})
            else:
                sc.not_met("2L", "no breakpoint within a protein-coding gene of no established dosage significance")

    benign = ref.benign_overlapping(chrom, s, e)
    group = ("2C", "2D", "2E", "2F", "2G")
    if benign is None:
        for code in group:
            sc.pending(code, "established benign CNV regions not supplied")
        return
    gains = [b for b in benign if b.cnv_type == BENIGN_GAIN]
    if not gains:
        for code in group:
            sc.not_met(code, "no established benign gain region overlaps the interval")
        return
    for b in gains:
        ev = {"id": b.identifier, "chrom": b.chrom, "start": b.start, "end": b.end, "source": b.source}
        within = _contains(b.start, b.end, s, e)
        holds = _contains(s, e, b.start, b.end)
        if genes is None:
            if within or holds:
                for code in ("2C", "2D", "2E", "2F"):
                    sc.pending(code, "gene annotation not supplied: gene content cannot be compared", ev)
            else:
                sc.met("2G", ev)
            continue
        cnv_coding = {g.symbol for g in genes if g.protein_coding}
        ben_genes = ref.genes_overlapping(b.chrom, b.start, b.end) or []
        ben_coding = {g.symbol for g in ben_genes if g.protein_coding}
        ev = {**ev, "cnv_genes": sorted(cnv_coding), "benign_genes": sorted(ben_coding)}
        if within and (holds or cnv_coding == ben_coding):
            sc.met("2C", ev)  # same extent, or smaller with identical gene content
        elif within:
            interrupted = sorted(g.symbol for g in genes if g.protein_coding and _cuts(s, e, g.start, g.end))
            sc.met("2E" if interrupted else "2D", {**ev, "genes_interrupted": interrupted})
        elif holds:
            extra = sorted(cnv_coding - ben_coding)
            sc.met("2G" if extra else "2F", {**ev, "additional_genes": extra})
        else:
            sc.met("2G", ev)
    for code in group:
        sc.not_met(code, "does not apply to any overlapping benign gain region")


def score_cnv(direction: str, chrom: str, start: int, end: int, ref: ReferenceBundle) -> CnvInterpretation:
    """Score one copy-number loss or gain over the AFFECTED interval [start, end] (1-based, closed)."""
    if direction not in (LOSS, GAIN):
        raise ValueError(f"direction must be {LOSS!r} or {GAIN!r}")
    if end < start:
        raise ValueError("end precedes start")
    sc = _Scorer(direction)
    genes = ref.genes_overlapping(chrom, start, end)
    coding = None if genes is None else sorted({g.symbol for g in genes if g.protein_coding})
    _section1(sc, ref, chrom, start, end, genes)
    (_loss_section2 if direction == LOSS else _gain_section2)(sc, ref, chrom, start, end, genes)
    _section3(sc, coding)
    for code in ("4", "5"):
        sc.pending(code, _SECTION_4_5_REASON)
    sc.resolve_benign_group()
    total = sc.total()
    upper, lower = sc.bounds(total)
    cls = classify_points(total)
    category = category_for(cls)
    notes: List[str] = []
    if category == CATEGORY_BENIGN and category_for(classify_points(upper)) != CATEGORY_BENIGN:
        category = CATEGORY_UNCERTAIN
        notes.append(
            "benign_classification_not_robust: criteria that were not evaluated (missing reference data) could move "
            f"the score to {upper / 100:.2f} ({classify_points(upper)}); reported as uncertain"
        )
    if classify_points(upper) != cls or classify_points(lower) != cls:
        notes.append("provisional: the classification depends on criteria that were not evaluated")
    notes.append("sections 4 and 5 (case, literature, population and family evidence) were not evaluated")
    return CnvInterpretation(
        direction=direction,
        interval=(chrom, start, end),
        criteria=list(sc.results.values()),
        total=total,
        classification=cls,
        category=category,
        upper_bound=upper,
        lower_bound=lower,
        notes=notes,
        protein_coding_genes=coding,
    )


def worst_case_category(interpretations: Sequence[CnvInterpretation]) -> str:
    """When the same call is scored at several plausible intervals (breakpoint uncertainty), a benign category survives only
    if every interval is benign; otherwise uncertain. A positive primary call keeps positive (never downgraded silently,
    but flagged by the caller)."""
    cats = [i.category for i in interpretations]
    primary = cats[0]
    if primary == CATEGORY_BENIGN and any(c != CATEGORY_BENIGN for c in cats[1:]):
        return CATEGORY_UNCERTAIN
    return primary
