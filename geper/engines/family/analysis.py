"""Family-based, phase-aware OBSERVATIONS for a reviewer: Mendelian consistency, de novo candidates, inherited patterns and
compound-heterozygosity phase. Never an ACMG/AMP criterion, never a classification.

Every observation carries ``ACMG_NOTE``: the facts it reports are what a reviewer weighs for PS2/PM6 (de novo), PM3
(in trans / homozygous) or BP2 (in cis), but this engine does not apply those criteria and geper/pipeline/acmg_rules.py
still reports them as never integrated.

Trio QC first: the Mendelian error rate over high-quality autosomal sites (all three members called, FILTER PASS or ``.``,
GQ and depth at or above ``mendelian_min_gq`` / ``mendelian_min_dp``) must be at or below ``mendelian_max_error_rate`` with at
least ``mendelian_min_informative_sites`` informative sites. When QC fails, a parent is missing from the pedigree or the
input, the section status is ``unavailable`` and NO observation is reported -- never "no de novo variants".
"""

from __future__ import annotations

import hashlib
import os
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple, Union

from ..genome_wide import common
from . import genes as genes_mod
from . import pars
from .config import FamilyConfig, load_config
from .genotypes import (
    ROLES,
    SOURCE_REF_BLOCK,
    Call,
    FamilyRefusal,
    SiteKey,
    TrioSites,
    ingest_multi_sample,
    ingest_single_sample_vcfs,
    vcf_samples,
)
from .ped import SEX_FEMALE, SEX_MALE, Pedigree, parse_ped

ENGINE_NAME = "geper.engines.family"
ENGINE_VERSION = "1.0.0"
SECTION = "family_segregation"
SCHEMA = "geper-family-observations/1"
STATUS_COMPLETED = "completed"
STATUS_UNAVAILABLE = "unavailable"
ACMG_NOTE = "not applied to ACMG/AMP classification; requires reviewer assessment (PS2/PM6/PM3/BP2 candidates)"
MAX_LISTED_EXAMPLES = 100

CTX_AUTOSOMAL = "autosomal"
CTX_X_PAR = "x_par"
CTX_X_NONPAR = "x_nonpar"
CTX_Y = "y"
CTX_MT = "mt"

LIMITATIONS: Tuple[str, ...] = (
    "Single-sample calling (FreeBayes per sample, as the kim pipeline runs it) is not joint calling: a site absent from a "
    "parent's variant-only VCF is UNKNOWN, not hom-ref. Reliable de novo calling needs joint genotyping of the trio or "
    "per-sample gVCFs / all-sites VCFs.",
    "No read-backed phasing tool runs in the pipeline. Read-backed phase is used only when the proband's GT is phased ('|') "
    "with the same PS on both variants, as an upstream tool (e.g. WhatsHap, MIT licence) would write it; phased GTs without PS "
    "are not trusted.",
    "Transmission phase is undetermined when both parents carry a variant, when a parental genotype is unknown or below the "
    "quality thresholds, and for de novo variants (parental origin unknown).",
    "Alleles are normalised without the reference sequence (trim only, no left-alignment); multi-allelic records and symbolic "
    "alleles are not analysed. Normalise inputs with bcftools norm -f <ref> -m- first.",
    "Chromosome Y and the mitochondrial genome are not analysed. Proband sex is taken from the PED and never inferred; sex "
    "chromosome aneuploidy is not considered. Homozygous X-linked patterns in a female proband are not reported.",
    "Copy-number and structural variants, uniparental disomy, parental gonadal mosaicism and sample relatedness are not "
    "assessed; a high Mendelian error rate can indicate a sample swap or misattributed parentage but is not diagnosed as such.",
    "Engineering tests on synthetic trios only; no analytical validation against a reference trio (e.g. GIAB HG002/HG003/HG004) "
    "has been performed.",
    common.REGISTRY_NOTE,
)


# ── small helpers ────────────────────────────────────────────────────────────────────────────────────────────────────────


def _file_entry(role: str, path: str) -> Dict[str, Any]:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return {"role": role, "name": os.path.basename(path), "sha256": h.hexdigest(), "size_bytes": os.path.getsize(path)}


def site_context(assembly: str, chrom: str, pos: int) -> str:
    if chrom in common.AUTOSOMES:
        return CTX_AUTOSOMAL
    if chrom == "X":
        return CTX_X_PAR if pars.par_name(assembly, chrom, pos) else CTX_X_NONPAR
    if chrom == "Y":
        return CTX_Y
    return CTX_MT


def _view(call: Optional[Call], haploid: bool) -> Tuple[str, Tuple[int, ...]]:
    """("ok", alleles) | ("unknown", ()) | ("anomalous_ploidy", ()). A diploid homozygous call where one allele is expected
    (male X outside the PARs; callers often emit diploid calls there) is read as that single allele."""
    if call is None or not call.called:
        return "unknown", ()
    alleles = tuple(a for a in call.alleles if a is not None)
    if haploid:
        if len(alleles) == 1:
            return "ok", alleles
        if len(alleles) == 2 and alleles[0] == alleles[1]:
            return "ok", alleles[:1]
        return "anomalous_ploidy", ()
    if len(alleles) == 2:
        return "ok", tuple(sorted(alleles))
    return "anomalous_ploidy", ()


def _ploidy(ctx: str, role: str, proband_sex: str) -> Optional[bool]:
    """True = haploid expected, False = diploid, None = unknown (proband sex unknown on non-PAR X)."""
    if ctx != CTX_X_NONPAR:
        return False
    if role == "father":
        return True
    if role == "mother":
        return False
    if proband_sex == SEX_MALE:
        return True
    if proband_sex == SEX_FEMALE:
        return False
    return None


def _required_roles(ctx: str, proband_sex: str) -> Tuple[str, ...]:
    if ctx == CTX_X_NONPAR and proband_sex == SEX_MALE:
        return ("proband", "mother")
    return ROLES


def _is_hq(call: Optional[Call], cfg: FamilyConfig, gq_key: str, dp_key: str) -> bool:
    return (
        call is not None
        and call.called
        and call.filter_pass
        and call.gq is not None
        and call.gq >= cfg[gq_key]
        and call.dp is not None
        and call.dp >= cfg[dp_key]
    )


def mendelian_status(ctx: str, proband_sex: str, calls: Sequence[Optional[Call]]) -> Tuple[str, str]:
    """(status, reason): status is consistent / inconsistent / undetermined / not_evaluated."""
    if ctx in (CTX_Y, CTX_MT):
        return "not_evaluated", f"{ctx}_not_analysed"
    views: Dict[str, Tuple[str, Tuple[int, ...]]] = {}
    for role, call in zip(ROLES, calls):
        hap = _ploidy(ctx, role, proband_sex)
        if hap is None:
            return "undetermined", "proband_sex_unknown_on_x_nonpar"
        views[role] = _view(call, hap)
    for role in _required_roles(ctx, proband_sex):
        state = views[role][0]
        if state == "anomalous_ploidy":
            return "inconsistent", f"{role}_ploidy_anomalous"
        if state != "ok":
            return "undetermined", f"{role}_genotype_unknown"
    child = views["proband"][1]
    mother = views["mother"][1]
    if ctx == CTX_X_NONPAR and proband_sex == SEX_MALE:
        return ("consistent", "") if child[0] in mother else ("inconsistent", "allele_not_in_mother")
    father = views["father"][1]
    a, b = child
    ok = (a in father and b in mother) or (b in father and a in mother)
    return ("consistent", "") if ok else ("inconsistent", "alleles_not_transmissible")


def _filter(name: str, value: Any, threshold: Any, comparison: str, passed: Optional[bool]) -> Dict[str, Any]:
    return {"name": name, "value": value, "threshold": threshold, "comparison": comparison, "passed": passed}


def _ge(name: str, value: Optional[float], threshold: float) -> Dict[str, Any]:
    return _filter(name, value, threshold, ">=", None if value is None else value >= threshold)


def _quality_filters(role: str, call: Call, cfg: FamilyConfig, gq_key: str, dp_key: str) -> List[Dict[str, Any]]:
    gq = _ge(f"{role}_gq", call.gq, cfg[gq_key])
    dp = _ge(f"{role}_depth", call.dp, cfg[dp_key])
    for f in (gq, dp):  # a missing GQ or depth cannot be confirmed: it fails
        if f["passed"] is None:
            f["passed"] = False
    return [_filter(f"{role}_filter_pass", call.filter, "PASS or .", "in", call.filter_pass), gq, dp]


def _locus(assembly: str, key: SiteKey, ctx: str) -> Dict[str, Any]:
    chrom, pos, ref, alt = key
    return {
        "chrom": chrom,
        "pos": pos,
        "ref": ref,
        "alt": alt,
        "assembly": assembly,
        "context": ctx,
        "par": pars.par_name(assembly, chrom, pos),
    }


def _genotypes(ids: Mapping[str, str], calls: Sequence[Optional[Call]]) -> Dict[str, Any]:
    return {
        role: {"individual_id": ids[role], **(call.to_dict() if call is not None else {"gt": None, "source": "absent"})}
        for role, call in zip(ROLES, calls)
    }


def _observation(
    *,
    obs_id: str,
    obs_type: str,
    statement: str,
    consistency: str,
    reviewer_criteria: Sequence[str],
    body: Mapping[str, Any],
) -> Dict[str, Any]:
    return {
        "observation_id": obs_id,
        "type": obs_type,
        "statement": statement,
        "inheritance_pattern_consistency": consistency,
        **body,
        "applied_to_acmg_classification": False,
        "acmg_note": ACMG_NOTE,
        "reviewer_criteria_to_consider": list(reviewer_criteria),
    }


# ── the analysis ─────────────────────────────────────────────────────────────────────────────────────────────────────────


class _Analysis:
    def __init__(
        self,
        *,
        trio: TrioSites,
        ids: Dict[str, str],
        proband_sex: str,
        assembly: str,
        cfg: FamilyConfig,
        intervals: Optional[genes_mod.GeneIntervals],
        results_genes: Optional[Dict[SiteKey, Set[str]]],
    ) -> None:
        self.trio = trio
        self.ids = ids
        self.sex = proband_sex
        self.assembly = assembly
        self.cfg = cfg
        self.intervals = intervals
        self.results_genes = results_genes
        self.observations: List[Dict[str, Any]] = []
        self.filtered: List[Dict[str, Any]] = []
        self.unanalysed: List[Dict[str, Any]] = []
        self.undetermined_de_novo: List[Dict[str, Any]] = []
        self.undetermined_de_novo_count = 0
        self.mendel_counts = {"consistent": 0, "inconsistent": 0}
        self.mendel_inconsistent_examples: List[Dict[str, Any]] = []
        self.site_status_counts: Dict[str, int] = {}
        self.comphet_variants: Dict[str, List[Tuple[SiteKey, str]]] = {}
        self.ploidy_anomalies: List[Dict[str, Any]] = []

    # Mendelian QC ---------------------------------------------------------------------------------------------------------
    def mendelian_qc(self) -> Tuple[bool, List[str], Dict[str, Any]]:
        for key, calls in self.trio.sites.items():
            ctx = site_context(self.assembly, key[0], key[1])
            status, reason = mendelian_status(ctx, self.sex, calls)
            self.site_status_counts[status] = self.site_status_counts.get(status, 0) + 1
            if ctx != CTX_AUTOSOMAL or status not in self.mendel_counts:
                continue
            if not all(_is_hq(c, self.cfg, "mendelian_min_gq", "mendelian_min_dp") for c in calls):
                continue
            self.mendel_counts[status] += 1
            if status == "inconsistent" and len(self.mendel_inconsistent_examples) < MAX_LISTED_EXAMPLES:
                self.mendel_inconsistent_examples.append(
                    {
                        "locus": _locus(self.assembly, key, ctx),
                        "reason": reason,
                        "genotypes": _genotypes(self.ids, calls),
                    }
                )
        informative = self.mendel_counts["consistent"] + self.mendel_counts["inconsistent"]
        rate = self.mendel_counts["inconsistent"] / informative if informative else None
        reasons = []
        if informative < self.cfg["mendelian_min_informative_sites"]:
            reasons.append(
                f"mendelian_informative_sites_below_minimum:{informative}<{int(self.cfg['mendelian_min_informative_sites'])}"
            )
        elif rate is not None and rate > self.cfg["mendelian_max_error_rate"]:
            reasons.append(
                f"mendelian_error_rate_above_maximum:{rate:.6f}>{self.cfg['mendelian_max_error_rate']}"
                " (sample swap, misattributed parentage, contamination or poor calling are possible causes)"
            )
        metrics = {
            "high_quality_autosomal_informative_sites": informative,
            "high_quality_autosomal_inconsistent_sites": self.mendel_counts["inconsistent"],
            "mendelian_error_rate": None if rate is None else round(rate, 8),
            "max_error_rate": self.cfg["mendelian_max_error_rate"],
            "min_informative_sites": int(self.cfg["mendelian_min_informative_sites"]),
            "site_status_counts_all_sites": dict(sorted(self.site_status_counts.items())),
            "inconsistent_examples": self.mendel_inconsistent_examples,
            "inconsistent_examples_cap": MAX_LISTED_EXAMPLES,
        }
        return not reasons, reasons, metrics

    # Per-site observations ------------------------------------------------------------------------------------------------
    def scan(self) -> None:
        for key, calls in self.trio.sites.items():
            ctx = site_context(self.assembly, key[0], key[1])
            if ctx in (CTX_Y, CTX_MT):
                continue
            proband = calls[0]
            if proband is None or not proband.called or proband.alt_count == 0:
                continue
            hap = _ploidy(ctx, "proband", self.sex)
            if hap is None:
                continue
            pstate, palleles = _view(proband, hap)
            if pstate == "anomalous_ploidy":
                self.ploidy_anomalies.append(_locus(self.assembly, key, ctx))
            if pstate != "ok":
                continue
            parent_views = {r: _view(c, bool(_ploidy(ctx, r, self.sex))) for r, c in zip(ROLES[1:], calls[1:])}
            required_parents = [r for r in _required_roles(ctx, self.sex) if r != "proband"]
            child_het = palleles == (0, 1)
            child_hemi = hap and palleles == (1,)
            if child_het or child_hemi:
                self._de_novo(key, ctx, calls, parent_views, required_parents, hemizygous=bool(child_hemi))
            if palleles == (1, 1) and ctx in (CTX_AUTOSOMAL, CTX_X_PAR):
                if all(parent_views[r] == ("ok", (0, 1)) for r in ("father", "mother")):
                    self._inherited(
                        key,
                        ctx,
                        calls,
                        "recessive_homozygous_both_parents_heterozygous",
                        "Proband homozygous for the ALT allele; both parents heterozygous.",
                        "consistent with autosomal recessive inheritance (homozygous, both parents carriers)",
                        ("PM3",),
                    )
            if child_hemi and parent_views["mother"] == ("ok", (0, 1)):
                self._inherited(
                    key,
                    ctx,
                    calls,
                    "x_linked_hemizygous_maternal_carrier",
                    "Male proband hemizygous for the ALT allele outside the PARs; mother heterozygous.",
                    "consistent with X-linked inheritance from a heterozygous (carrier) mother",
                    (),
                )
            if child_het and (ctx != CTX_X_NONPAR or self.sex == SEX_FEMALE):
                self._collect_comphet(key, ctx, calls, parent_views)

    def _de_novo(
        self,
        key: SiteKey,
        ctx: str,
        calls: Sequence[Optional[Call]],
        views: Mapping[str, Tuple[str, Tuple[int, ...]]],
        required: Sequence[str],
        *,
        hemizygous: bool,
    ) -> None:
        def hom_ref(view: Tuple[str, Tuple[int, ...]]) -> bool:
            return view[0] == "ok" and all(a == 0 for a in view[1])

        known = [r for r in required if views[r][0] == "ok"]
        if any(not hom_ref(views[r]) for r in known):
            return  # a parent carries the ALT allele: inherited, not a de novo pattern
        if len(known) < len(required):
            self.undetermined_de_novo_count += 1
            if len(self.undetermined_de_novo) < MAX_LISTED_EXAMPLES:
                self.undetermined_de_novo.append(
                    {
                        "locus": _locus(self.assembly, key, ctx),
                        "unknown_parents": [r for r in required if r not in known],
                        "reason": "parental genotype unknown (absent from a variant-only VCF, no-call, or ploidy anomaly)",
                    }
                )
            return
        cfg = self.cfg
        proband = calls[0]
        assert proband is not None
        filters = _quality_filters("proband", proband, cfg, "de_novo_min_child_gq", "de_novo_min_child_dp")
        ab = proband.allele_balance
        if hemizygous:
            f = _ge("proband_allele_balance", None if ab is None else round(ab, 4), cfg["de_novo_hemizygous_min_ab"])
        else:
            lo, hi = cfg["de_novo_child_min_ab"], cfg["de_novo_child_max_ab"]
            f = _filter(
                "proband_allele_balance",
                None if ab is None else round(ab, 4),
                [lo, hi],
                "within",
                None if ab is None else lo <= ab <= hi,
            )
        if f["passed"] is None:
            f["passed"] = False
        filters.append(f)
        flags: List[str] = []
        for role in required[:]:
            idx = ROLES.index(role)
            call = calls[idx]
            assert call is not None
            filters += _quality_filters(role, call, cfg, "de_novo_min_parent_gq", "de_novo_min_parent_dp")
            pab = call.allele_balance
            filters.append(
                _filter(
                    f"{role}_allele_balance",
                    None if pab is None else round(pab, 4),
                    cfg["de_novo_max_parent_ab"],
                    "<=",
                    None if pab is None else pab <= cfg["de_novo_max_parent_ab"],
                )
            )
            if call.source == SOURCE_REF_BLOCK:
                flags.append(f"{role}_hom_ref_from_reference_block: per-allele read counts unavailable")
            elif pab is None:
                flags.append(f"{role}_alt_read_count_unavailable")
            if call.ad_alt is not None and call.ad_alt > 0:
                flags.append(
                    f"parental_alt_reads_present:{role}:{call.ad_alt} -- possible parental mosaicism, contamination or "
                    "sequencing error; review parental reads"
                )
        failed = [f["name"] for f in filters if f["passed"] is False]
        body = {
            "locus": _locus(self.assembly, key, ctx),
            "genotypes": _genotypes(self.ids, calls),
            "filters": filters,
            "filters_passed": [f["name"] for f in filters if f["passed"] is True],
            "filters_not_evaluable": [f["name"] for f in filters if f["passed"] is None],
            "flags": flags,
        }
        obs_type = "possible_de_novo_hemizygous" if hemizygous else "possible_de_novo"
        obs_id = f"family:de_novo:{key[0]}:{key[1]}:{key[2]}>{key[3]}"
        if failed:
            self.filtered.append({"candidate_id": obs_id, "type": obs_type, "failed_filters": failed, **body})
            return
        statement = (
            "Male proband hemizygous ALT outside the PARs; mother hom-ref at the configured quality thresholds."
            if hemizygous
            else "Proband heterozygous; both parents hom-ref at the configured quality thresholds."
        )
        self.observations.append(
            _observation(
                obs_id=obs_id,
                obs_type=obs_type,
                statement=statement + " Parental relationships are not confirmed by this engine.",
                consistency="consistent with a de novo variant (assumed maternity and paternity unconfirmed)",
                reviewer_criteria=("PS2", "PM6"),
                body=body,
            )
        )

    def _inherited(
        self,
        key: SiteKey,
        ctx: str,
        calls: Sequence[Optional[Call]],
        obs_type: str,
        statement: str,
        consistency: str,
        criteria: Sequence[str],
    ) -> None:
        roles = _required_roles(ctx, self.sex)
        filters: List[Dict[str, Any]] = []
        for role in roles:
            call = calls[ROLES.index(role)]
            assert call is not None
            filters += _quality_filters(role, call, self.cfg, "mendelian_min_gq", "mendelian_min_dp")
        failed = [f["name"] for f in filters if f["passed"] is False]
        obs_id = f"family:{obs_type}:{key[0]}:{key[1]}:{key[2]}>{key[3]}"
        body = {
            "locus": _locus(self.assembly, key, ctx),
            "genotypes": _genotypes(self.ids, calls),
            "filters": filters,
            "filters_passed": [f["name"] for f in filters if f["passed"] is True],
            "flags": [],
        }
        if failed:
            self.filtered.append({"candidate_id": obs_id, "type": obs_type, "failed_filters": failed, **body})
            return
        self.observations.append(
            _observation(
                obs_id=obs_id,
                obs_type=obs_type,
                statement=statement,
                consistency=consistency,
                reviewer_criteria=criteria,
                body=body,
            )
        )

    # Compound heterozygosity ----------------------------------------------------------------------------------------------
    def _genes_for(self, key: SiteKey) -> Set[str]:
        if self.results_genes is not None:
            if key not in self.results_genes:
                return set()
            out = set(self.results_genes[key])
            if self.intervals is not None:
                out |= self.intervals.genes_at(key[0], key[1])
            return out
        if self.intervals is not None:
            return self.intervals.genes_at(key[0], key[1])
        return set()

    def _collect_comphet(
        self,
        key: SiteKey,
        ctx: str,
        calls: Sequence[Optional[Call]],
        views: Mapping[str, Tuple[str, Tuple[int, ...]]],
    ) -> None:
        if not _is_hq(calls[0], self.cfg, "mendelian_min_gq", "mendelian_min_dp"):
            return
        gene_set = self._genes_for(key)
        if not gene_set:
            return
        status, _ = mendelian_status(ctx, self.sex, calls)
        hq = {r: _is_hq(calls[ROLES.index(r)], self.cfg, "mendelian_min_gq", "mendelian_min_dp") for r in ROLES[1:]}
        if status == "inconsistent":
            origin = "mendelian_inconsistent"
        elif not all(hq.values()) or any(views[r][0] != "ok" for r in ROLES[1:]):
            origin = "undetermined"
        else:
            f_alt = 1 in views["father"][1]
            m_alt = 1 in views["mother"][1]
            origin = {
                (True, False): "paternal",
                (False, True): "maternal",
                (False, False): "de_novo_pattern",
                (True, True): "ambiguous_both_parents_carry",
            }[(f_alt, m_alt)]
        for g in gene_set:
            self.comphet_variants.setdefault(g, []).append((key, origin))

    def comphet(self) -> None:
        cap = int(self.cfg["comphet_max_variants_per_gene"])
        for gene in sorted(self.comphet_variants):
            variants = self.comphet_variants[gene]
            if len(variants) < 2:
                continue
            if len(variants) > cap:
                self.unanalysed.append(
                    {
                        "id": f"compound_heterozygosity:{gene}",
                        "reason": f"{len(variants)} heterozygous variants exceed comphet_max_variants_per_gene={cap}",
                    }
                )
                continue
            pairs = []
            for i in range(len(variants)):
                for j in range(i + 1, len(variants)):
                    pairs.append(self._pair(variants[i], variants[j]))
            in_trans = [p for p in pairs if p["phase"] == "in_trans"]
            in_cis = [p for p in pairs if p["phase"] == "in_cis"]
            if in_trans:
                consistency = "consistent with compound heterozygosity: at least one pair is in trans with evidence"
                criteria: Tuple[str, ...] = ("PM3",)
            else:
                consistency = "compound heterozygosity NOT established: no pair has evidence of being in trans"
                criteria = ("BP2",) if in_cis else ()
            chrom = variants[0][0][0]
            self.observations.append(
                _observation(
                    obs_id=f"family:compound_heterozygosity:{gene}",
                    obs_type="compound_heterozygous_candidate",
                    statement=(
                        f"{len(variants)} heterozygous variants in {gene}: {len(in_trans)} pair(s) in trans, "
                        f"{len(in_cis)} in cis, {len(pairs) - len(in_trans) - len(in_cis)} phase unknown or conflicting."
                    ),
                    consistency=consistency,
                    reviewer_criteria=criteria,
                    body={
                        "gene": gene,
                        "locus": {"chrom": chrom, "assembly": self.assembly, "gene": gene},
                        "variants": [
                            {
                                "locus": _locus(self.assembly, k, site_context(self.assembly, k[0], k[1])),
                                "parental_origin": origin,
                                "genotypes": _genotypes(self.ids, self.trio.sites[k]),
                            }
                            for k, origin in variants
                        ],
                        "pairs": pairs,
                        "flags": [],
                    },
                )
            )

    def _pair(self, a: Tuple[SiteKey, str], b: Tuple[SiteKey, str]) -> Dict[str, Any]:
        (ka, oa), (kb, ob) = a, b
        transmission: Optional[str] = None
        if {oa, ob} == {"paternal", "maternal"}:
            transmission = "in_trans"
        elif oa == ob and oa in ("paternal", "maternal"):
            transmission = "in_cis"
        read_backed: Optional[str] = None
        ca, cb = self.trio.sites[ka][0], self.trio.sites[kb][0]
        if (
            ca is not None
            and cb is not None
            and ca.phased
            and cb.phased
            and ca.ps is not None
            and ca.ps == cb.ps
            and len(ca.alleles) == 2
            and len(cb.alleles) == 2
            and ca.alt_count == 1
            and cb.alt_count == 1
        ):
            read_backed = "in_cis" if ca.alleles.index(1) == cb.alleles.index(1) else "in_trans"
        evidence = []
        if transmission:
            evidence.append(f"parental_transmission:{transmission}")
        if read_backed:
            evidence.append(f"read_backed_phase_set:{read_backed}")
        if transmission and read_backed and transmission != read_backed:
            phase = "conflicting_evidence"
        else:
            phase = transmission or read_backed or "phase_unknown"
        return {
            "variant_a": f"{ka[0]}:{ka[1]}:{ka[2]}>{ka[3]}",
            "variant_b": f"{kb[0]}:{kb[1]}:{kb[2]}>{kb[3]}",
            "transmission_phase": transmission or "undetermined",
            "read_backed_phase": read_backed or "not_available",
            "phase": phase,
            "evidence": evidence,
        }


# ── entry point ──────────────────────────────────────────────────────────────────────────────────────────────────────────


def _finding(obs: Mapping[str, Any]) -> Dict[str, Any]:
    finding = common.observation_finding(
        finding_id=str(obs["observation_id"]),
        locus=obs["locus"],
        classification=f"{obs['type']} (family observation; {ACMG_NOTE})",
        category="unclassified",
        scheme="family segregation observation (geper/engines/family)",
        raw_record={"observation_id": obs["observation_id"], "type": obs["type"]},
        confirm_with="reviewer assessment; confirm parental genotypes (e.g. Sanger) and biological relationships",
    )
    finding["interpretation"]["ruleset"] = f"{ENGINE_NAME} {ENGINE_VERSION}"
    return finding


def _section(
    *,
    status: str,
    status_reasons: List[str],
    assembly: str,
    proband_id: str,
    pedigree: Optional[Pedigree],
    cfg: FamilyConfig,
    inputs: List[Dict[str, Any]],
    qc: Dict[str, Any],
    observations: List[Dict[str, Any]],
    filtered: List[Dict[str, Any]],
    unanalysed: List[Dict[str, Any]],
    input_description: Dict[str, Any],
) -> Dict[str, Any]:
    by_type: Dict[str, int] = {}
    for o in observations:
        by_type[o["type"]] = by_type.get(o["type"], 0) + 1
    if status == STATUS_UNAVAILABLE:
        statement = (
            "Family analysis unavailable: " + "; ".join(status_reasons) + ". This is NOT a finding of no de novo or "
            "segregating variants."
        )
    elif not any(t.startswith("possible_de_novo") for t in by_type):
        statement = (
            "No de novo candidate passed the configured filters among the analysed sites. This is not evidence that the "
            "proband has no de novo variant (see unanalysed and limitations)."
        )
    else:
        statement = f"{len(observations)} observation(s) for reviewer assessment; none is applied to classification."
    return {
        "analysis": SECTION,
        "section": SECTION,
        "schema": SCHEMA,
        "engine": {"name": ENGINE_NAME, "version": ENGINE_VERSION},
        "registry_status": common.REGISTRY_STATUS,
        "status": status,
        "status_reasons": status_reasons,
        "statement": statement,
        "acmg_note": ACMG_NOTE,
        "applied_to_acmg_classification": False,
        "assembly": assembly,
        "proband_id": proband_id,
        "pedigree": pedigree.to_dict() if pedigree is not None else None,
        "input": input_description,
        "qc": qc,
        "summary": {"observations_by_type": dict(sorted(by_type.items())), "filtered_candidates": len(filtered)},
        "observations": observations,
        "filtered_candidates": filtered,
        "findings": [_finding(o) for o in observations],
        "unanalysed": unanalysed,
        "limitations": list(LIMITATIONS),
        "inputs": inputs,
        "config": cfg.to_dict(),
        "par_source": pars.PAR_SOURCE,
    }


def analyse_family(
    *,
    ped_path: str,
    proband_id: str,
    vcf_paths: Union[str, Sequence[str], Mapping[str, str]],
    assembly: str,
    config: Mapping[str, Any],
    gene_intervals_path: Optional[str] = None,
    results_json_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Family segregation observations as a supplementary section for
    ``geper.engines.small_variant.attach_supplementary_sections``.

    ``vcf_paths``: one multi-sample VCF (a path, a one-element sequence, or a mapping whose values are all the same path) with
    sample columns named by PED IDs; or a mapping ``{PED individual ID: single-sample VCF}`` for proband, father and mother.

    Raises (refusals; nothing is repaired): ``FamilyRefusal`` (assembly, VCF, gene-source problems, proband not in PED),
    ``PedRefusal`` (pedigree), ``ConfigRefusal`` (thresholds). A missing parent, a missing parental VCF or failed trio QC is
    NOT raised: it returns a section with status ``unavailable``.
    """
    try:
        common.check_assembly(assembly)
    except common.GenomeWideRefusal as exc:
        raise FamilyRefusal(exc.reasons) from exc
    cfg = load_config(config)
    pedigree = parse_ped(ped_path)
    inputs = [_file_entry("pedigree", ped_path)]
    if proband_id not in pedigree.individuals:
        raise FamilyRefusal([f"proband_not_in_pedigree:{proband_id}"])
    father_id, mother_id = pedigree.parents_of(proband_id)
    proband_sex = pedigree.individuals[proband_id].sex

    intervals = genes_mod.load_gene_intervals(gene_intervals_path, assembly) if gene_intervals_path else None
    results_genes = genes_mod.load_results_genes(results_json_path, assembly) if results_json_path else None
    if gene_intervals_path:
        inputs.append(_file_entry("gene_intervals", gene_intervals_path))
    if results_json_path:
        inputs.append(_file_entry("geper_results_json", results_json_path))

    multi_path: Optional[str] = None
    single: Dict[str, str] = {}
    if isinstance(vcf_paths, str):
        multi_path = vcf_paths
    elif isinstance(vcf_paths, Mapping):
        if len(set(vcf_paths.values())) == 1:
            multi_path = next(iter(vcf_paths.values()))
        else:
            single = dict(vcf_paths)
    elif isinstance(vcf_paths, Sequence) and len(vcf_paths) == 1:
        multi_path = vcf_paths[0]
    else:
        raise FamilyRefusal(
            ["vcf_paths_shape_invalid: a path, a one-element sequence or a mapping of PED IDs to paths"]
        )
    for p in [multi_path] if multi_path else sorted(set(single.values())):
        if p is not None:
            role = (
                "vcf:multi_sample" if multi_path else "vcf:" + ",".join(sorted(k for k, v in single.items() if v == p))
            )
            inputs.append(_file_entry(role, p))
    if single:
        unknown = [k for k in single if k not in pedigree.individuals]
        if unknown:
            raise FamilyRefusal(["vcf_paths_key_not_in_pedigree:" + ",".join(sorted(unknown))])

    def unavailable(reasons: List[str], qc: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return _section(
            status=STATUS_UNAVAILABLE,
            status_reasons=reasons,
            assembly=assembly,
            proband_id=proband_id,
            pedigree=pedigree,
            cfg=cfg,
            inputs=inputs,
            qc=qc or {"verdict": "not_run", "reasons": reasons},
            observations=[],
            filtered=[],
            unanalysed=[{"id": "family_analysis", "reason": "; ".join(reasons)}],
            input_description={"mode": "multi_sample" if multi_path else "single_sample_vcfs"},
        )

    missing_parents = [r for r, pid in (("father", father_id), ("mother", mother_id)) if pid is None]
    if missing_parents:
        return unavailable([f"parent_missing_from_pedigree:{r}" for r in missing_parents])
    assert father_id is not None and mother_id is not None
    ids = {"proband": proband_id, "father": father_id, "mother": mother_id}

    if multi_path:
        samples = vcf_samples(multi_path, assembly)
        absent = [f"sample_missing_from_vcf:{r}:{i}" for r, i in ids.items() if i not in samples]
        if absent:
            return unavailable(absent)
        trio = ingest_multi_sample(multi_path, [ids[r] for r in ROLES], assembly)
    else:
        absent = [f"vcf_missing_for:{r}:{i}" for r, i in ids.items() if i not in single]
        if absent:
            return unavailable(absent)
        trio = ingest_single_sample_vcfs({r: single[ids[r]] for r in ROLES}, assembly)

    analysis = _Analysis(
        trio=trio,
        ids=ids,
        proband_sex=proband_sex,
        assembly=assembly,
        cfg=cfg,
        intervals=intervals,
        results_genes=results_genes,
    )
    passed, qc_reasons, metrics = analysis.mendelian_qc()
    qc = {"verdict": "pass" if passed else "fail", "reasons": qc_reasons, "metrics": metrics}
    if not passed:
        out = unavailable(["trio_qc_failed"] + qc_reasons, qc)
        out["input"] = _input_description(trio)
        return out
    analysis.scan()
    analysis.comphet()

    unanalysed = list(analysis.unanalysed)
    unanalysed += [
        {"id": "Y", "reason": "chromosome Y is not analysed"},
        {"id": "MT", "reason": "the mitochondrial genome is not analysed (maternal inheritance, heteroplasmy)"},
    ]
    if proband_sex not in (SEX_MALE, SEX_FEMALE):
        unanalysed.append({"id": "X_nonPAR", "reason": "proband sex unknown in the PED; non-PAR X not analysed"})
    if analysis.ploidy_anomalies:
        unanalysed.append(
            {
                "id": "proband_ploidy_anomalies",
                "count": len(analysis.ploidy_anomalies),
                "reason": "proband genotype ploidy contradicts the PED sex (e.g. heterozygous call on non-PAR X in a male): "
                "possible PAR-boundary or mapping artefact, mosaicism or sex-chromosome aneuploidy; not analysed",
                "examples": analysis.ploidy_anomalies[:MAX_LISTED_EXAMPLES],
            }
        )
    for reason, count in sorted(trio.skipped.items()):
        unanalysed.append({"id": f"records:{reason}", "count": count, "reason": "records not analysed: " + reason})
    if analysis.undetermined_de_novo_count:
        unanalysed.append(
            {
                "id": "de_novo_status_undetermined",
                "count": analysis.undetermined_de_novo_count,
                "reason": "proband carries the ALT allele, no parent is known to carry it, but a parental genotype is "
                "unknown: de novo status cannot be assessed (NOT treated as hom-ref)",
                "examples": analysis.undetermined_de_novo,
                "examples_cap": MAX_LISTED_EXAMPLES,
            }
        )
    for role, mode in trio.coverage.items():
        if mode == "variant_only":
            unanalysed.append(
                {
                    "id": f"{role}_absent_sites",
                    "reason": f"{role} input is a variant-only VCF: sites absent from it have an UNKNOWN genotype",
                }
            )
    if intervals is None and results_genes is None:
        unanalysed.append(
            {"id": "compound_heterozygosity", "reason": "no gene assignment supplied (gene intervals or results JSON)"}
        )
    return _section(
        status=STATUS_COMPLETED,
        status_reasons=[],
        assembly=assembly,
        proband_id=proband_id,
        pedigree=pedigree,
        cfg=cfg,
        inputs=inputs,
        qc=qc,
        observations=analysis.observations,
        filtered=analysis.filtered,
        unanalysed=unanalysed,
        input_description=_input_description(trio),
    )


def _input_description(trio: TrioSites) -> Dict[str, Any]:
    return {
        "mode": trio.input_mode,
        "coverage": dict(trio.coverage),
        "vcf_sample_names": dict(trio.vcf_sample_names),
        "sites_with_alt_in_any_member": len(trio.sites),
    }
