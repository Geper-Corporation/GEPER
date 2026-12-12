"""
Laboratory-asserted, case-level ACMG/AMP evidence.

Nine of the 28 ACMG/AMP criteria are about the patient and their family, not about the variant in a database: de novo
status (PS2, PM6), phase (PM3, BP2), segregation (PP1, BS4), observation in healthy adults (BS2), an alternate molecular
cause (BP5) and case-control enrichment (PS4). No public resource can answer them for a given patient. A laboratory can:
it has the trio, the pedigree, the confirmation of parentage, the phasing assay.

This module is the one door through which such evidence enters GEPER. It is deliberately strict:

* Evidence comes from a structured file the laboratory writes (schema ``geper.case_evidence/1``), never from free text,
  never inferred by GEPER.
* Every entry names the person who asserted it AND a different person who independently reviewed it. An entry without an
  independent reviewer is loaded but never counted: the criterion is reported ``not_evaluated`` with that reason. This is
  the independent-review checkpoint.
* Each criterion's own data is checked against its published definition (Richards et al. 2015; Jarvik & Browning 2016 for
  segregation). Data that does not meet the definition gives ``not_triggered`` with the reason, never a forced trigger.
* A strength other than the 2015 default is accepted only when the laboratory names its published basis (for example a
  ClinGen SVI or VCEP specification) in ``strength_basis``. GEPER does not compute ClinGen SVI point totals itself; the
  laboratory does, and the basis is printed with the result.
* A malformed file is refused at load time (``CaseEvidenceError``). Nothing partial is used.

PP5 and PP2 are not here: PP5 is withheld by policy (ClinGen SVI) and PP2 needs a gene-level constraint resource.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

SCHEMA = "geper.case_evidence/1"

CASE_LEVEL_CODES = ("PS2", "PM6", "PM3", "BP2", "PP1", "BS4", "BS2", "BP5", "PS4")

ALLOWED_STRENGTHS = ("supporting", "moderate", "strong", "very_strong")

_ASSEMBLIES = {"GRCh38": "GRCh38", "hg38": "GRCh38", "GRCh38.p14": "GRCh38"}


class CaseEvidenceError(ValueError):
    """The case-evidence file is malformed. Nothing from it is used."""


VariantKey = Tuple[str, int, str, str]


def variant_key(chrom: Any, pos: Any, ref: Any, alt: Any) -> VariantKey:
    c = str(chrom).strip()
    if c.lower().startswith("chr"):
        c = c[3:]
    if c.upper() in ("M", "MT"):
        c = "MT"
    return (c.upper(), int(pos), str(ref).strip().upper(), str(alt).strip().upper())


@dataclass(frozen=True)
class CaseEvidenceEntry:
    criterion: str
    variant: VariantKey
    data: Mapping[str, Any]
    asserted_by: str
    asserted_at: str
    evidence_reference: str
    reviewed_by: Optional[str] = None
    reviewed_at: Optional[str] = None
    strength: Optional[str] = None
    strength_basis: Optional[str] = None

    @property
    def independently_reviewed(self) -> bool:
        return bool(self.reviewed_by) and bool(self.reviewed_at) and self.reviewed_by != self.asserted_by

    def provenance(self) -> Dict[str, Any]:
        return {
            "source": "laboratory_case_evidence",
            "schema": SCHEMA,
            "asserted_by": self.asserted_by,
            "asserted_at": self.asserted_at,
            "reviewed_by": self.reviewed_by,
            "reviewed_at": self.reviewed_at,
            "evidence_reference": self.evidence_reference,
            "strength_basis": self.strength_basis,
            "independently_reviewed": self.independently_reviewed,
        }


@dataclass
class CaseEvidenceSet:
    assembly: str
    entries: List[CaseEvidenceEntry] = field(default_factory=list)

    def for_variant(self, chrom: Any, pos: Any, ref: Any, alt: Any) -> Dict[str, CaseEvidenceEntry]:
        key = variant_key(chrom, pos, ref, alt)
        return {e.criterion: e for e in self.entries if e.variant == key}


def _require_str(obj: Mapping[str, Any], name: str, where: str) -> str:
    value = obj.get(name)
    if not isinstance(value, str) or not value.strip():
        raise CaseEvidenceError(f"{where}: '{name}' is required and must be a non-empty string")
    return value.strip()


def _optional_str(obj: Mapping[str, Any], name: str, where: str) -> Optional[str]:
    value = obj.get(name)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise CaseEvidenceError(f"{where}: '{name}' must be a non-empty string when given")
    return value.strip()


def parse_case_evidence(document: Any) -> CaseEvidenceSet:
    if not isinstance(document, dict):
        raise CaseEvidenceError("case evidence must be a JSON object")
    if document.get("schema") != SCHEMA:
        raise CaseEvidenceError(f"case evidence 'schema' must be {SCHEMA!r}")
    assembly = _ASSEMBLIES.get(str(document.get("assembly", "")))
    if assembly is None:
        raise CaseEvidenceError("case evidence 'assembly' must be GRCh38 (GEPER's clinical path is GRCh38 only)")
    raw_entries = document.get("entries")
    if not isinstance(raw_entries, list):
        raise CaseEvidenceError("case evidence 'entries' must be a list")
    entries: List[CaseEvidenceEntry] = []
    seen = set()
    for index, raw in enumerate(raw_entries):
        where = f"entries[{index}]"
        if not isinstance(raw, dict):
            raise CaseEvidenceError(f"{where}: must be an object")
        criterion = _require_str(raw, "criterion", where).upper()
        if criterion not in CASE_LEVEL_CODES:
            raise CaseEvidenceError(
                f"{where}: criterion {criterion!r} is not case-level evidence; accepted: {', '.join(CASE_LEVEL_CODES)}"
            )
        variant = raw.get("variant")
        if not isinstance(variant, dict):
            raise CaseEvidenceError(f"{where}: 'variant' must be an object with chrom, pos, ref, alt")
        try:
            key = variant_key(variant["chrom"], variant["pos"], variant["ref"], variant["alt"])
        except (KeyError, TypeError, ValueError) as exc:
            raise CaseEvidenceError(f"{where}: 'variant' needs chrom, pos (integer), ref and alt") from exc
        if (key, criterion) in seen:
            raise CaseEvidenceError(
                f"{where}: a second {criterion} entry for the same variant. Aggregate the observations and state the "
                "resulting strength with its published basis in one entry."
            )
        seen.add((key, criterion))
        data = raw.get("data")
        if not isinstance(data, dict):
            raise CaseEvidenceError(f"{where}: 'data' must be an object")
        strength = _optional_str(raw, "strength", where)
        strength_basis = _optional_str(raw, "strength_basis", where)
        if strength is not None:
            strength = strength.lower()
            if strength not in ALLOWED_STRENGTHS:
                raise CaseEvidenceError(f"{where}: 'strength' must be one of {', '.join(ALLOWED_STRENGTHS)}")
            if strength_basis is None:
                raise CaseEvidenceError(
                    f"{where}: a 'strength' other than the default needs 'strength_basis' naming the published "
                    "specification it follows"
                )
            if criterion == "PP1":
                raise CaseEvidenceError(
                    f"{where}: PP1 strength is computed from the cosegregation probability; do not supply 'strength'"
                )
        entries.append(
            CaseEvidenceEntry(
                criterion=criterion,
                variant=key,
                data=dict(data),
                asserted_by=_require_str(raw, "asserted_by", where),
                asserted_at=_require_str(raw, "asserted_at", where),
                evidence_reference=_require_str(raw, "evidence_reference", where),
                reviewed_by=_optional_str(raw, "reviewed_by", where),
                reviewed_at=_optional_str(raw, "reviewed_at", where),
                strength=strength,
                strength_basis=strength_basis,
            )
        )
    return CaseEvidenceSet(assembly=assembly, entries=entries)


def load_case_evidence(path: str) -> CaseEvidenceSet:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            document = json.load(handle)
    except json.JSONDecodeError as exc:
        raise CaseEvidenceError(f"case evidence file is not valid JSON: {exc}") from exc
    return parse_case_evidence(document)


# ---------------------------------------------------------------------------
# Criterion decisions. Each returns (status, strength, rationale). status is
# "triggered" or "not_triggered"; strength is the strength to apply when
# triggered. Pure functions of the entry's data, so they are tested alone.
# ---------------------------------------------------------------------------

Decision = Tuple[str, Optional[str], str]


def _bool(data: Mapping[str, Any], name: str) -> Optional[bool]:
    value = data.get(name)
    return value if isinstance(value, bool) else None


def _int(data: Mapping[str, Any], name: str) -> Optional[int]:
    value = data.get(name)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _number(data: Mapping[str, Any], name: str) -> Optional[float]:
    value = data.get(name)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def decide_de_novo(code: str, data: Mapping[str, Any]) -> Decision:
    """PS2 (parentage confirmed) / PM6 (assumed), Richards 2015: de novo in a patient with the disease and no family
    history."""
    parentage = data.get("parentage")
    if parentage not in ("confirmed", "assumed"):
        return "not_triggered", None, "'parentage' must be 'confirmed' or 'assumed'."
    expected = "PS2" if parentage == "confirmed" else "PM6"
    if code != expected:
        return (
            "not_triggered",
            None,
            f"{code} needs parentage {'confirmed' if code == 'PS2' else 'assumed'}; the laboratory recorded "
            f"'{parentage}', which is {expected}'s criterion.",
        )
    if _bool(data, "phenotype_consistent") is not True:
        return "not_triggered", None, "The patient's phenotype was not recorded as consistent with the gene's disease."
    if _bool(data, "family_history_absent") is not True:
        return "not_triggered", None, "Absence of family history was not recorded."
    return (
        "triggered",
        None,
        f"De novo ({'maternity and paternity confirmed' if parentage == 'confirmed' else 'parentage not confirmed'}) "
        "in a patient whose phenotype is consistent with the disease, with no family history.",
    )


_PATHOGENIC_WORDS = ("pathogenic", "likely_pathogenic")


def decide_pm3(data: Mapping[str, Any], has_strength_basis: bool) -> Decision:
    """PM3: for a recessive disorder, detected in trans with a pathogenic variant (Richards 2015)."""
    if data.get("inheritance") != "recessive":
        return "not_triggered", None, "PM3 applies only to a recessive disorder."
    phase = data.get("phase")
    other = data.get("other_variant_classification")
    if phase == "cis":
        return "not_triggered", None, "The variants are in cis; PM3 needs them in trans (see BP2)."
    if other not in _PATHOGENIC_WORDS:
        return (
            "not_triggered",
            None,
            f"The other variant is classified '{other}'; PM3 needs a pathogenic (or, with a stated basis, likely "
            "pathogenic) variant.",
        )
    if phase != "trans" and not has_strength_basis:
        return (
            "not_triggered",
            None,
            f"Phase recorded as '{phase}'. The 2015 criterion needs the variants shown to be in trans (parental or "
            "offspring testing, or a phasing assay); a laboratory applying a phase-unknown point scheme must state "
            "the strength and its basis.",
        )
    if phase == "trans" and other == "pathogenic":
        return "triggered", None, "In trans with a pathogenic variant, for a recessive disorder."
    if has_strength_basis:
        return (
            "triggered",
            None,
            f"Phase '{phase}', other variant '{other}': outside the 2015 base case; the strength is the laboratory's, "
            "from the stated basis.",
        )
    return (
        "not_triggered",
        None,
        f"The variant in trans is classified '{other}'. The 2015 criterion needs a pathogenic variant; a likely "
        "pathogenic one counts only with a stated strength and basis.",
    )


def decide_bp2(data: Mapping[str, Any]) -> Decision:
    """BP2: in trans with a pathogenic variant for a fully penetrant dominant disorder, or in cis with a pathogenic
    variant in any inheritance pattern (Richards 2015)."""
    phase = data.get("phase")
    if data.get("other_variant_classification") != "pathogenic":
        return "not_triggered", None, "BP2 needs the other variant to be pathogenic."
    if phase == "cis":
        return "triggered", None, "In cis with a pathogenic variant."
    if phase == "trans":
        if data.get("inheritance") == "dominant" and _bool(data, "gene_fully_penetrant") is True:
            return "triggered", None, "In trans with a pathogenic variant, in a fully penetrant dominant gene."
        return (
            "not_triggered",
            None,
            "In trans counts for BP2 only in a fully penetrant dominant gene; that was not recorded.",
        )
    return "not_triggered", None, f"Phase recorded as '{phase}'; BP2 needs a proven cis or trans phase."


# Jarvik & Browning 2016 (Am J Hum Genet 98:1077), Table 1: cosegregation likelihood N thresholds.
_SEGREGATION_THRESHOLDS = {
    "single_family": (("strong", 1 / 32), ("moderate", 1 / 16), ("supporting", 1 / 8)),
    "multiple_families": (("strong", 1 / 16), ("moderate", 1 / 8), ("supporting", 1 / 4)),
}


def decide_pp1(data: Mapping[str, Any]) -> Decision:
    """PP1 strength from the cosegregation probability N (Jarvik & Browning 2016). For an autosomal dominant disorder
    N = (1/2)^m over m informative meioses; for any other model the laboratory supplies N."""
    families = _int(data, "families")
    if families is None or families < 1:
        return "not_triggered", None, "'families' (number of families with segregation data, ≥ 1) is required."
    meioses = _int(data, "informative_meioses")
    probability = _number(data, "cosegregation_probability")
    if probability is None:
        if data.get("inheritance") != "dominant" or meioses is None:
            return (
                "not_triggered",
                None,
                "Give 'informative_meioses' for an autosomal dominant disorder, or the computed "
                "'cosegregation_probability' for any other inheritance model.",
            )
        probability = 0.5**meioses
    if not 0 < probability <= 1:
        return "not_triggered", None, "'cosegregation_probability' must be in (0, 1]."
    if _int(data, "affected_noncarriers"):
        return "not_triggered", None, "Affected family members without the variant were recorded; see BS4."
    table = _SEGREGATION_THRESHOLDS["single_family" if families == 1 else "multiple_families"]
    for strength, threshold in table:
        if probability <= threshold + 1e-12:
            return (
                "triggered",
                strength,
                f"Cosegregation probability N = {probability:.4g} across {families} famil"
                f"{'y' if families == 1 else 'ies'} meets the {strength} threshold (≤ {threshold:.4g}; Jarvik & "
                "Browning 2016). Cosegregation alone is not sufficient evidence of pathogenicity.",
            )
    return (
        "not_triggered",
        None,
        f"Cosegregation probability N = {probability:.4g} does not reach the supporting threshold "
        f"(≤ {table[-1][1]:.4g}, Jarvik & Browning 2016).",
    )


def decide_bs4(data: Mapping[str, Any]) -> Decision:
    """BS4: lack of segregation in affected members of a family (Richards 2015), phenocopy having been considered."""
    noncarriers = _int(data, "affected_noncarriers")
    if not noncarriers or noncarriers < 1:
        return "not_triggered", None, "No affected family member without the variant was recorded."
    if _bool(data, "phenocopy_considered") is not True:
        return (
            "not_triggered",
            None,
            "Affected non-carriers were recorded, but phenocopy (a common disease, or an alternative cause in that "
            "relative) was not recorded as considered.",
        )
    return "triggered", None, f"{noncarriers} affected family member(s) do not carry the variant; phenocopy considered."


_ZYGOSITY_FOR = {"recessive": "homozygous", "dominant": "heterozygous", "x_linked": "hemizygous"}


def decide_bs2(data: Mapping[str, Any]) -> Decision:
    """BS2: observed in a healthy adult with the zygosity that would cause a fully penetrant early-onset disorder."""
    inheritance = data.get("inheritance")
    if inheritance not in _ZYGOSITY_FOR:
        return "not_triggered", None, "'inheritance' must be recessive, dominant or x_linked."
    if data.get("zygosity") != _ZYGOSITY_FOR[inheritance]:
        return (
            "not_triggered",
            None,
            f"For a {inheritance} disorder BS2 needs a {_ZYGOSITY_FOR[inheritance]} observation; recorded "
            f"'{data.get('zygosity')}'.",
        )
    count = _int(data, "unaffected_adults")
    if not count or count < 1:
        return "not_triggered", None, "No unaffected adult observation was recorded."
    if _bool(data, "full_penetrance_by_observed_age") is not True:
        return (
            "not_triggered",
            None,
            "The disorder was not recorded as fully penetrant by the age at which the individual was observed.",
        )
    return (
        "triggered",
        None,
        f"Observed {_ZYGOSITY_FOR[inheritance]} in {count} healthy adult(s) past the age of full penetrance.",
    )


def decide_bp5(data: Mapping[str, Any]) -> Decision:
    """BP5: found in a case with an alternate molecular basis for disease (Richards 2015). Not for disorders where
    multiple pathogenic variants can contribute."""
    basis = data.get("alternate_molecular_basis")
    if not isinstance(basis, str) or not basis.strip():
        return (
            "not_triggered",
            None,
            "'alternate_molecular_basis' (the variant or gene explaining the disease) is required.",
        )
    if _bool(data, "multilocus_contribution_excluded") is not True:
        return (
            "not_triggered",
            None,
            "BP5 does not apply where more than one variant can contribute to the disorder; that was not recorded as "
            "excluded.",
        )
    return "triggered", None, f"An alternate molecular basis explains the disease: {basis.strip()}."


def decide_ps4(data: Mapping[str, Any]) -> Decision:
    """PS4: prevalence in affected individuals significantly increased over controls, odds ratio > 5 with a confidence
    interval that does not include 1 (Richards 2015)."""
    odds = _number(data, "odds_ratio")
    lower = _number(data, "ci_lower")
    if odds is None or lower is None:
        return (
            "not_triggered",
            None,
            "'odds_ratio' and 'ci_lower' (lower bound of its confidence interval) are required.",
        )
    if odds > 5 and lower > 1:
        return "triggered", None, f"Odds ratio {odds:g} (> 5) with confidence interval lower bound {lower:g} (> 1)."
    return "not_triggered", None, f"Odds ratio {odds:g}, lower bound {lower:g}: needs OR > 5 and a lower bound > 1."


def decide(code: str, entry: CaseEvidenceEntry) -> Decision:
    data = entry.data
    if code in ("PS2", "PM6"):
        return decide_de_novo(code, data)
    if code == "PM3":
        return decide_pm3(data, entry.strength_basis is not None and entry.strength is not None)
    if code == "BP2":
        return decide_bp2(data)
    if code == "PP1":
        return decide_pp1(data)
    if code == "BS4":
        return decide_bs4(data)
    if code == "BS2":
        return decide_bs2(data)
    if code == "BP5":
        return decide_bp5(data)
    if code == "PS4":
        return decide_ps4(data)
    raise KeyError(code)


def codes_with_entries(entries: Iterable[CaseEvidenceEntry]) -> List[str]:
    return sorted({e.criterion for e in entries})
