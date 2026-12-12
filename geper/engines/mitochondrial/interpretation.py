"""Population evidence and the interpretation category of one call. Re-implements nothing.

* Population numbers: ``pipeline.mtdna.population.MtPopulationProvider.lookup`` (gnomAD v3.1 chrM snapshot).
* PM2_Supporting / BA1 / BS1 outcomes: ``pipeline.acmg_rules.ACMGRuleEngine._mtdna_population_criteria``, the existing
  McCormick et al. 2020 implementation, called as-is (its thresholds live in population.py).
* Category: ``benign`` ONLY when that function reports BA1 ``triggered``. Otherwise ``uncertain`` when population evidence was
  consulted (it can only ever support Uncertain Significance on its own: owner decision 1 in docs/MTDNA_EVIDENCE.md), or
  ``unclassified`` when it was not available. Population evidence alone is never ``positive``.
* A site the callset filters ``artifact_prone_site`` / ``indel_stack`` (population.UNRELIABLE_FILTERS) adds a flag to the call
  (which makes it ``uncertain``); this is the only artefact-site list used, because it is the one the repository holds.

Gene / region annotation: no authoritative offline rCRS gene table exists in the repository (the kim_pipeline MT GFF3 is
fetched from NCBI at run time and never committed), so annotation is recorded as not available rather than hand-typed.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from pipeline.mtdna.population import UNRELIABLE_FILTERS, MtPopulationProvider

from .caller import Call

SCHEME = "McCormick et al. 2020 mtDNA ACMG/AMP specification: population-frequency criteria only"
CRITERIA = ("PM2", "BA1", "BS1")


def _criteria(lookup: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    # Imported lazily: acmg_rules is a large module and only this function needs it.
    from pipeline.acmg_rules import ACMGRuleEngine

    results = ACMGRuleEngine._mtdna_population_criteria(lookup)
    out: Dict[str, Dict[str, Any]] = {}
    for code, res in zip(CRITERIA, results, strict=True):
        if res is None:
            out[code] = {"status": "not_evaluated", "rationale": "no mitochondrial population result supplied"}
            continue
        out[code] = {"status": res.status, "strength": res.strength, "rationale": res.rationale}
    return out


def population_evidence(
    call: Call, provider: Optional[MtPopulationProvider], unavailable_reason: Optional[str], ruleset: str
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """(interpretation, evidence entries) for one call. Mutates ``call.flags`` to add a gnomAD-mt artefact-site flag."""
    evidence: List[Dict[str, Any]] = []
    if provider is None:
        evidence.append(
            {
                "source": "gnomAD v3.1 mitochondrial callset (GRCh38 chrM)",
                "status": "not_consulted",
                "notes": unavailable_reason or "no mitochondrial population snapshot configured",
            }
        )
        return (
            {
                "scheme": SCHEME,
                "classification": "Not classified: population evidence not consulted",
                "category": "unclassified",
                "ruleset": ruleset,
                "criteria": {c: {"status": "not_evaluated", "rationale": unavailable_reason} for c in CRITERIA},
            },
            evidence,
        )
    lookup = provider.lookup(call.pos, call.ref, call.alt)
    unreliable = [f for f in (lookup.get("filters") or []) if f in UNRELIABLE_FILTERS]
    for f in unreliable:
        call.flags.append(f"gnomad_mt_filter:{f}")
    criteria = _criteria(lookup)
    evidence.append(
        {
            "source": lookup.get("source") or "gnomAD v3.1 mitochondrial callset (GRCh38 chrM)",
            "status": "version_known",
            "version": lookup.get("release"),
            "content_hash": lookup.get("snapshot_body_sha256"),
            "hash_algorithm": "sha256",
            "notes": "population frequency; McCormick 2020 PM2_Supporting/BA1/BS1 via pipeline.acmg_rules",
            "lookup": {
                k: lookup.get(k)
                for k in (
                    "found",
                    "filters",
                    "an",
                    "ac_hom",
                    "ac_het",
                    "af_hom",
                    "af_het",
                    "af_total",
                    "max_hl",
                    "hap_defining_variant",
                    "note",
                )
                if k in lookup
            },
            "criteria": criteria,
        }
    )
    if criteria["BA1"]["status"] == "triggered":
        classification, category = "Benign (BA1: stand-alone population evidence)", "benign"
    elif all(v["status"] == "not_evaluated" for v in criteria.values()):
        classification, category = "Not classified: population criteria not evaluable at this site", "unclassified"
    else:
        met = [c for c, v in criteria.items() if v["status"] == "triggered"]
        classification = "Uncertain significance on population evidence alone" + (
            f" ({', '.join(met)} met)" if met else ""
        )
        category = "uncertain"
    return (
        {
            "scheme": SCHEME,
            "classification": classification,
            "category": category,
            "ruleset": ruleset,
            "criteria": criteria,
        },
        evidence,
    )
