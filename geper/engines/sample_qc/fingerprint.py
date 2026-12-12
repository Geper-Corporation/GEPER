"""Sample identity fingerprint: genotypes at a laboratory-supplied SNP panel, compared with an expected fingerprint.

Panel file (TSV, SYNTHETIC or laboratory-designed)::

    #assembly=GRCh38
    #chrom  pos  ref  alt          <- optional column header (any line starting with '#' other than #assembly= is a comment)
    chr1    1000 A    G

Fingerprint file (``make_fingerprint`` writes it; an orthogonal assay can be converted to it)::

    ##geper-fingerprint/1
    #assembly=GRCh38
    #sample_id=S1
    #panel_sha256=<sha256 of the panel file, or "unknown">
    #chrom  pos  ref  alt  genotype      <- genotype = alternate-allele dosage 0/1/2, or '.' for no call
    chr1    1000 A    G    1

Genotypes are taken only from biallelic records whose REF/ALT match the panel and that pass the filter policy. A panel
site ABSENT from the VCF is a no-call unless the laboratory configures ``absent_site_policy: hom_ref`` (only correct when the
VCF is a gVCF-derived or forced-genotyping call set at the panel sites). Comparison uses sites called in BOTH fingerprints
(informative sites); fewer than ``min_sites`` -> not_assessed; concordance below ``min_concordance`` -> FAIL.

The panel's discriminating power (number of sites, allele frequencies, independence) is the laboratory's design
responsibility; the engine does not compute a random-match probability.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from ..genome_wide import common as gw
from .config import ABSENT_HOM_REF, ABSENT_MISSING, ABSENT_SITE_POLICIES, MetricConfig
from .metrics import FAIL, NOT_ASSESSED, PASS, metric_record
from .vcf import FILTER_PASS_ONLY, SNV, Record, SampleQcRefusal, header_samples, scan

FINGERPRINT_MAGIC = "##geper-fingerprint/1"
_BASES = frozenset("ACGT")
MAX_LISTED_DISCORDANT = 200

SiteKey = Tuple[str, int]


@dataclass(frozen=True)
class PanelSite:
    chrom: str  # canonical
    raw_chrom: str
    pos: int
    ref: str
    alt: str


@dataclass(frozen=True)
class Panel:
    assembly: str
    sites: Tuple[PanelSite, ...]
    sha256: str

    def index(self) -> Dict[SiteKey, PanelSite]:
        return {(s.chrom, s.pos): s for s in self.sites}


@dataclass(frozen=True)
class Fingerprint:
    assembly: str
    sample_id: str
    panel_sha256: str
    genotypes: Dict[Tuple[str, int, str, str], Optional[int]]  # (canonical chrom, pos, ref, alt) -> dosage or None


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _parse_rows(text: str, what: str, want_genotype: bool) -> Tuple[Dict[str, str], List[Tuple[int, List[str]]]]:
    meta: Dict[str, str] = {}
    rows: List[Tuple[int, List[str]]] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        if line.startswith("#"):
            body = line.lstrip("#")
            if "=" in body and "\t" not in body:
                k, _, v = body.partition("=")
                meta[k.strip()] = v.strip()
            continue
        cols = line.split("\t")
        expected = 5 if want_genotype else 4
        if len(cols) != expected:
            raise SampleQcRefusal([f"{what}_malformed:line{line_no}:columns={len(cols)}!={expected}"])
        rows.append((line_no, cols))
    return meta, rows


def _site(cols: List[str], line_no: int, what: str) -> PanelSite:
    raw_chrom, pos_s, ref, alt = cols[0], cols[1], cols[2].upper(), cols[3].upper()
    try:
        pos = int(pos_s)
    except ValueError:
        raise SampleQcRefusal([f"{what}_position_invalid:line{line_no}"]) from None
    if pos < 1:
        raise SampleQcRefusal([f"{what}_position_invalid:line{line_no}"])
    if ref not in _BASES or alt not in _BASES or ref == alt:
        raise SampleQcRefusal([f"{what}_site_not_a_biallelic_snv:line{line_no}"])
    return PanelSite(gw.canonical_chrom(raw_chrom), raw_chrom, pos, ref, alt)


def parse_panel(text: str) -> Panel:
    meta, rows = _parse_rows(text, "panel", False)
    assembly = meta.get("assembly")
    if assembly not in gw.ASSEMBLIES:
        raise SampleQcRefusal([f"panel_assembly_missing_or_unsupported:{assembly}"])
    sites: List[PanelSite] = []
    seen: set[SiteKey] = set()
    for line_no, cols in rows:
        s = _site(cols, line_no, "panel")
        if (s.chrom, s.pos) in seen:
            raise SampleQcRefusal([f"panel_site_duplicated:line{line_no}"])
        seen.add((s.chrom, s.pos))
        sites.append(s)
    if not sites:
        raise SampleQcRefusal(["panel_empty"])
    return Panel(assembly=str(assembly), sites=tuple(sites), sha256=_sha256_text(text))


def parse_fingerprint(text: str) -> Fingerprint:
    if not text.startswith(FINGERPRINT_MAGIC):
        raise SampleQcRefusal(["fingerprint_magic_line_missing"])
    meta, rows = _parse_rows(text, "fingerprint", True)
    assembly = meta.get("assembly")
    if assembly not in gw.ASSEMBLIES:
        raise SampleQcRefusal([f"fingerprint_assembly_missing_or_unsupported:{assembly}"])
    genotypes: Dict[Tuple[str, int, str, str], Optional[int]] = {}
    for line_no, cols in rows:
        s = _site(cols, line_no, "fingerprint")
        g = cols[4].strip()
        if g not in ("0", "1", "2", "."):
            raise SampleQcRefusal([f"fingerprint_genotype_invalid:line{line_no}"])
        key = (s.chrom, s.pos, s.ref, s.alt)
        if key in genotypes:
            raise SampleQcRefusal([f"fingerprint_site_duplicated:line{line_no}"])
        genotypes[key] = None if g == "." else int(g)
    return Fingerprint(
        assembly=str(assembly),
        sample_id=meta.get("sample_id", ""),
        panel_sha256=meta.get("panel_sha256", "unknown"),
        genotypes=genotypes,
    )


class PanelGenotyper:
    """Consumer: the sample's dosage at each panel site (REF/ALT must match; filter policy applied)."""

    def __init__(self, panel: Panel, absent_site_policy: str = ABSENT_MISSING, sample_index: int = 0) -> None:
        if absent_site_policy not in ABSENT_SITE_POLICIES:
            raise SampleQcRefusal([f"absent_site_policy_unknown:{absent_site_policy}"])
        self.panel = panel
        self.index = panel.index()
        self.policy = absent_site_policy
        self.idx = sample_index
        self.observed: Dict[SiteKey, Optional[int]] = {}
        self.counts: Dict[str, int] = {
            "allele_mismatch_records": 0,
            "multiallelic_records": 0,
            "filtered_records": 0,
            "duplicate_matching_records": 0,
        }

    def consume(self, rec: Record) -> None:
        key = (rec.chrom, rec.pos)
        site = self.index.get(key)
        if site is None:
            return
        if "," in rec.alt:
            self.counts["multiallelic_records"] += 1
            self.observed.setdefault(key, None)
            return
        if rec.vtype != SNV or rec.ref != site.ref or rec.alt != site.alt:
            self.counts["allele_mismatch_records"] += 1
            return
        if key in self.observed:
            self.counts["duplicate_matching_records"] += 1
            self.observed[key] = None
            return
        if not rec.filter_ok:
            self.counts["filtered_records"] += 1
            self.observed[key] = None
            return
        self.observed[key] = rec.calls[self.idx].dosage

    def fingerprint(self, sample_id: str) -> Fingerprint:
        gts: Dict[Tuple[str, int, str, str], Optional[int]] = {}
        for s in self.panel.sites:
            k = (s.chrom, s.pos)
            if k in self.observed:
                gts[(s.chrom, s.pos, s.ref, s.alt)] = self.observed[k]
            else:
                gts[(s.chrom, s.pos, s.ref, s.alt)] = 0 if self.policy == ABSENT_HOM_REF else None
        return Fingerprint(self.panel.assembly, sample_id, self.panel.sha256, gts)


def format_fingerprint(fp: Fingerprint, panel: Panel) -> str:
    lines = [
        FINGERPRINT_MAGIC,
        f"#assembly={fp.assembly}",
        f"#sample_id={fp.sample_id}",
        f"#panel_sha256={fp.panel_sha256}",
        "#chrom\tpos\tref\talt\tgenotype",
    ]
    for s in panel.sites:
        g = fp.genotypes.get((s.chrom, s.pos, s.ref, s.alt))
        lines.append(f"{s.raw_chrom}\t{s.pos}\t{s.ref}\t{s.alt}\t{'.' if g is None else g}")
    return "\n".join(lines) + "\n"


def make_fingerprint(
    *,
    vcf_path: str,
    panel_path: str,
    sample_id: str,
    assembly: str,
    vcf_sample: Optional[str] = None,
    absent_site_policy: str = ABSENT_MISSING,
    filter_policy: str = FILTER_PASS_ONLY,
    out_path: Optional[str] = None,
) -> str:
    """Genotype ``vcf_path`` at the panel and return (and optionally write) a fingerprint file. ``vcf_sample`` selects a
    column of a multi-sample VCF (default: the only column)."""
    with open(panel_path, "r", encoding="utf-8") as fh:
        panel = parse_panel(fh.read())
    if panel.assembly != assembly:
        raise SampleQcRefusal([f"panel_assembly_mismatch:{panel.assembly}!={assembly}"])
    genotyper = PanelGenotyper(panel, absent_site_policy)
    scan(
        vcf_path,
        assembly=assembly,
        filter_policy=filter_policy,
        consumers=[genotyper],
        samples=[vcf_sample] if vcf_sample is not None else _single_sample(vcf_path, assembly),
    )
    text = format_fingerprint(genotyper.fingerprint(sample_id), panel)
    if out_path is not None:
        tmp = out_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, out_path)
    return text


def _single_sample(vcf_path: str, assembly: str) -> List[str]:
    samples = header_samples(vcf_path, assembly)
    if len(samples) != 1:
        raise SampleQcRefusal(["multi_sample_vcf_requires_vcf_sample" if samples else "vcf_has_no_sample_columns"])
    return samples


def compare_fingerprints(observed: Fingerprint, expected: Fingerprint) -> Dict[str, Any]:
    if observed.assembly != expected.assembly:
        raise SampleQcRefusal([f"fingerprint_assembly_mismatch:{observed.assembly}!={expected.assembly}"])
    shared = [k for k in observed.genotypes if k in expected.genotypes]
    informative = [k for k in shared if observed.genotypes[k] is not None and expected.genotypes[k] is not None]
    discordant = [k for k in informative if observed.genotypes[k] != expected.genotypes[k]]
    return {
        "sites_observed": len(observed.genotypes),
        "sites_expected": len(expected.genotypes),
        "sites_in_both": len(shared),
        "sites_only_in_one": len(set(observed.genotypes) ^ set(expected.genotypes)),
        "informative_sites": len(informative),
        "concordant_sites": len(informative) - len(discordant),
        "discordant_sites": len(discordant),
        "concordance": round((len(informative) - len(discordant)) / len(informative), 6) if informative else None,
        "discordant_list": [
            {
                "chrom": k[0],
                "pos": k[1],
                "ref": k[2],
                "alt": k[3],
                "observed": observed.genotypes[k],
                "expected": expected.genotypes[k],
            }
            for k in discordant[:MAX_LISTED_DISCORDANT]
        ],  # fmt: skip
        "panel_sha256_observed": observed.panel_sha256,
        "panel_sha256_expected": expected.panel_sha256,
        "expected_sample_id": expected.sample_id,
    }


def fingerprint_metric(
    observed: Optional[Fingerprint], expected: Optional[Fingerprint], config: Optional[MetricConfig]
) -> Dict[str, Any]:
    method = "genotype concordance at panel SNVs called in both the observed and the expected fingerprint"
    reasons: List[str] = []
    detail: Dict[str, Any] = {}
    if observed is None:
        reasons.append("fingerprint_panel_not_supplied")
    else:
        detail["observed_called_sites"] = sum(1 for g in observed.genotypes.values() if g is not None)
        detail["observed_panel_sites"] = len(observed.genotypes)
    if expected is None:
        reasons.append("expected_fingerprint_not_supplied")
    comparison: Optional[Dict[str, Any]] = None
    if observed is not None and expected is not None:
        comparison = compare_fingerprints(observed, expected)
        detail.update(comparison)
    if config is None:
        reasons.append("metric_not_configured")
    value = comparison["concordance"] if comparison else None
    threshold = config.get("min_concordance") if config is not None else None
    if config is not None:
        detail["min_sites"] = config.get("min_sites")
        detail["absent_site_policy"] = config.get("absent_site_policy") or ABSENT_MISSING
        if threshold is None:
            reasons.append("no_threshold_configured")
        if comparison is not None and comparison["informative_sites"] < int(config.get("min_sites")):
            reasons.append(f"too_few_informative_sites:{comparison['informative_sites']}<{config.get('min_sites')}")
    if reasons or value is None or threshold is None:
        if value is None and comparison is not None:
            reasons.append("no_informative_sites")
        verdict = NOT_ASSESSED
    elif value < threshold:
        verdict = FAIL
        reasons.append(f"fingerprint_concordance_below_min:{value}<{threshold}:possible_sample_swap_or_mix_up")
    else:
        verdict = PASS
    return metric_record(
        name="fingerprint",
        value=value,
        verdict=verdict,
        method=method,
        threshold=threshold,
        comparison="concordance >= min_concordance with informative_sites >= min_sites",
        config=config,
        reasons=reasons,
        detail=detail,
    )
