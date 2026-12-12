"""Trio genotype ingestion, streaming, from plain or gzip VCF.

Two input forms
  * ONE multi-sample VCF whose sample columns are named by the PED individual IDs (joint or multi-sample calling). A parent
    with ``./.`` at a site is a no-call (unknown).
  * THREE single-sample VCFs (proband, father, mother), joined by normalised (chrom, pos, ref, alt). A site absent from a
    parent's VCF is UNKNOWN, never hom-ref, unless that parent's file is a gVCF or an all-sites VCF (detected from the header
    -- ``##GVCFBlock``, ``##ALT=<ID=NON_REF`` / ``<ID=*`` -- or from reference records in the body) AND a called hom-ref
    reference record covers the whole REF span of the site. Only then is the parent hom-ref, with the block's GQ and depth
    (``MIN_DP`` when present, else ``DP``); a block has no per-allele depths, so parental alt reads stay unknown.

Normalisation (no reference sequence is read): chromosome names are canonicalised (``chr1`` -> ``1``), alleles upper-cased,
and a shared suffix and then a shared prefix are trimmed (POS advanced) down to one anchor base. Left-alignment of indels in
repeats needs the reference and is NOT done: inputs should be normalised with ``bcftools norm -f ref.fa -m-`` first.

Not analysed (counted, reported as unanalysed): multi-allelic records (decompose them first), symbolic ALTs (``<DEL>``, ``*``,
breakends), contigs other than 1-22/X/Y/MT, records failing nothing else. Malformed records are refused with the line number.

The VCF header reader, chromosome canonicalisation, file opening and assembly check are reused from
``geper.engines.genome_wide.common``; that module's genotype iterator is single-sample and GT-only, so the per-sample FORMAT
parsing (GT, GQ, DP, AD, PS) the trio needs lives here.
"""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass, field
from typing import Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

from ..genome_wide import common

ROLES: Tuple[str, str, str] = ("proband", "father", "mother")
PRIMARY_CHROMS = frozenset(common.AUTOSOMES + common.SEX_CHROMOSOMES + common.MITOCHONDRIAL)
_BASES = re.compile(r"^[ACGTN]+$")
_GT_SPLIT = re.compile(r"[/|]")
_REFERENCE_ALTS = frozenset({"<NON_REF>", "<*>"})
SOURCE_RECORD = "variant_record"
SOURCE_REF_BLOCK = "reference_block"

SiteKey = Tuple[str, int, str, str]


class FamilyRefusal(common.GenomeWideRefusal):
    """The family analysis cannot run on this input (malformed VCF, assembly contradiction, wrong sample layout)."""


@dataclass(frozen=True)
class Call:
    """One individual's genotype at one site, in terms of the site's single ALT allele (1) and REF (0). ``None`` allele =
    no-call or an allele other than this site's ALT (e.g. ``<NON_REF>``)."""

    alleles: Tuple[Optional[int], ...]
    phased: bool
    gq: Optional[int]
    dp: Optional[int]
    ad_ref: Optional[int]
    ad_alt: Optional[int]
    ps: Optional[str]
    filter: str
    source: str
    raw_gt: str

    @property
    def called(self) -> bool:
        return bool(self.alleles) and all(a is not None for a in self.alleles)

    @property
    def alt_count(self) -> int:
        return sum(1 for a in self.alleles if a == 1)

    @property
    def allele_balance(self) -> Optional[float]:
        if self.ad_ref is None or self.ad_alt is None or self.ad_ref + self.ad_alt == 0:
            return None
        return self.ad_alt / (self.ad_ref + self.ad_alt)

    @property
    def filter_pass(self) -> bool:
        return self.filter in ("PASS", ".")

    def to_dict(self) -> Dict[str, object]:
        ab = self.allele_balance
        return {
            "gt": self.raw_gt,
            "phased": self.phased,
            "phase_set": self.ps,
            "gq": self.gq,
            "dp": self.dp,
            "ad_ref": self.ad_ref,
            "ad_alt": self.ad_alt,
            "allele_balance": None if ab is None else round(ab, 4),
            "filter": self.filter,
            "source": self.source,
        }


@dataclass
class TrioSites:
    """Union of sites at which any trio member carries the ALT allele. ``sites[key][i]`` is the call of ``ROLES[i]``; None means
    the site is absent from that member's input and not covered by a called reference block (UNKNOWN)."""

    sites: Dict[SiteKey, List[Optional[Call]]]
    input_mode: str  # "multi_sample" | "single_sample_vcfs"
    coverage: Dict[str, str]  # role -> "joint_multi_sample" | "all_sites_or_gvcf" | "variant_only"
    vcf_sample_names: Dict[str, str]
    skipped: Dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class _Record:
    line_no: int
    chrom: str
    pos: int
    ref: str
    alts: Tuple[str, ...]
    filter: str
    info: str
    format_keys: Tuple[str, ...]
    samples: Tuple[str, ...]


def normalise(chrom: str, pos: int, ref: str, alt: str) -> SiteKey:
    ref, alt = ref.upper(), alt.upper()
    while len(ref) > 1 and len(alt) > 1 and ref[-1] == alt[-1]:
        ref, alt = ref[:-1], alt[:-1]
    while len(ref) > 1 and len(alt) > 1 and ref[0] == alt[0]:
        ref, alt = ref[1:], alt[1:]
        pos += 1
    return common.canonical_chrom(chrom), pos, ref, alt


def _records(path: str, n_samples: int) -> Iterator[_Record]:
    with common._open_text(path) as fh:
        for line_no, line in enumerate(fh, start=1):
            if line.startswith("#") or not line.strip():
                continue
            cols = line.rstrip("\n").rstrip("\r").split("\t")
            if len(cols) != 9 + n_samples:
                raise FamilyRefusal([f"vcf_record_column_count:{_name(path)}:line{line_no}"])
            try:
                pos = int(cols[1])
            except ValueError as exc:
                raise FamilyRefusal([f"vcf_position_invalid:{_name(path)}:line{line_no}"]) from exc
            if pos < 1 or not _BASES.match(cols[3].upper()):
                raise FamilyRefusal([f"vcf_record_malformed:{_name(path)}:line{line_no}"])
            yield _Record(
                line_no=line_no,
                chrom=cols[0],
                pos=pos,
                ref=cols[3],
                alts=tuple(cols[4].split(",")),
                filter=cols[6],
                info=cols[7],
                format_keys=tuple(cols[8].split(":")),
                samples=tuple(cols[9:]),
            )


def _name(path: str) -> str:
    return path.rsplit("/", 1)[-1]


def _classify(rec: _Record) -> Tuple[str, int]:
    """("reference", 0) | ("variant", alt_index) | ("skip:<reason>", 0)."""
    if rec.alts == (".",) or all(a.upper() in _REFERENCE_ALTS for a in rec.alts):
        return "reference", 0
    real = [i for i, a in enumerate(rec.alts, start=1) if _BASES.match(a.upper())]
    other = [a for a in rec.alts if not _BASES.match(a.upper()) and a.upper() not in _REFERENCE_ALTS]
    if not real:
        return "skip:symbolic_alt_not_analysed", 0
    if len(real) > 1 or other:
        return "skip:multiallelic_not_decomposed", 0
    return "variant", real[0]


def _int(value: Optional[str]) -> Optional[int]:
    if value is None or value in ("", "."):
        return None
    try:
        return int(float(value))
    except ValueError:
        return None


def _info_end(info: str) -> Optional[int]:
    for part in info.split(";"):
        if part.startswith("END="):
            return _int(part[4:])
    return None


def _call(rec: _Record, sample_value: str, alt_index: int, source: str, path: str) -> Call:
    values = sample_value.split(":")
    if len(values) > len(rec.format_keys):
        raise FamilyRefusal([f"vcf_sample_more_values_than_format:{_name(path)}:line{rec.line_no}"])
    fmt = dict(zip(rec.format_keys, values))
    gt = fmt.get("GT", "")
    alleles: List[Optional[int]] = []
    if gt and gt != ".":
        for part in _GT_SPLIT.split(gt):
            if part == ".":
                alleles.append(None)
                continue
            if not part.isdigit():
                raise FamilyRefusal([f"vcf_genotype_invalid:{_name(path)}:line{rec.line_no}"])
            idx = int(part)
            if idx > len(rec.alts):
                raise FamilyRefusal([f"vcf_genotype_allele_out_of_range:{_name(path)}:line{rec.line_no}"])
            alleles.append(0 if idx == 0 else (1 if idx == alt_index else None))
    elif gt == ".":
        alleles.append(None)
    phased = "|" in gt and "/" not in gt
    ad_ref = ad_alt = None
    ad = fmt.get("AD")
    if ad and ad != ".":
        parts = ad.split(",")
        ad_ref = _int(parts[0])
        if source == SOURCE_RECORD and len(parts) > alt_index:
            ad_alt = _int(parts[alt_index])
    dp = _int(fmt.get("MIN_DP")) if source == SOURCE_REF_BLOCK and "MIN_DP" in fmt else _int(fmt.get("DP"))
    ps = fmt.get("PS")
    return Call(
        alleles=tuple(alleles),
        phased=phased,
        gq=_int(fmt.get("GQ")),
        dp=dp,
        ad_ref=ad_ref,
        ad_alt=ad_alt if source == SOURCE_RECORD else None,
        ps=None if ps in (None, "", ".") else ps,
        filter=rec.filter,
        source=source,
        raw_gt=gt,
    )


def _header(path: str, assembly: str) -> Tuple[List[str], List[str]]:
    try:
        meta, samples = common.read_vcf_header(path)
    except common.GenomeWideRefusal as exc:
        raise FamilyRefusal([f"{r}:{_name(path)}" for r in exc.reasons]) from exc
    problems = common.check_header_assembly(meta, assembly)
    if problems:
        raise FamilyRefusal(problems)
    if not samples:
        raise FamilyRefusal([f"vcf_has_no_sample_columns:{_name(path)}"])
    return meta, samples


def vcf_samples(path: str, assembly: str) -> List[str]:
    """Sample column names of a VCF, after the header and assembly checks (refusals as for ingestion)."""
    return _header(path, assembly)[1]


def _header_declares_all_sites(meta: Sequence[str]) -> bool:
    return any(
        m.startswith("##GVCFBlock") or m.startswith("##ALT=<ID=NON_REF") or m.startswith("##ALT=<ID=*,") for m in meta
    )


def _bump(counter: Dict[str, int], key: str) -> None:
    counter[key] = counter.get(key, 0) + 1


def _primary_key(rec: _Record, alt_index: int, skipped: Dict[str, int], prefix: str) -> Optional[SiteKey]:
    key = normalise(rec.chrom, rec.pos, rec.ref, rec.alts[alt_index - 1])
    if key[0] not in PRIMARY_CHROMS:
        _bump(skipped, f"{prefix}non_primary_contig")
        return None
    return key


def ingest_multi_sample(path: str, sample_ids: Sequence[str], assembly: str) -> TrioSites:
    """``sample_ids`` = (proband, father, mother) PED IDs, each of which must be a sample column of ``path``."""
    _, samples = _header(path, assembly)
    missing = [s for s in sample_ids if s not in samples]
    if missing:
        raise FamilyRefusal(["vcf_sample_missing:" + ",".join(missing)])
    idx = [samples.index(s) for s in sample_ids]
    sites: Dict[SiteKey, List[Optional[Call]]] = {}
    skipped: Dict[str, int] = {}
    for rec in _records(path, len(samples)):
        kind, alt_index = _classify(rec)
        if kind == "reference":
            continue
        if kind != "variant":
            _bump(skipped, kind[5:])
            continue
        key = _primary_key(rec, alt_index, skipped, "")
        if key is None:
            continue
        calls: List[Optional[Call]] = [_call(rec, rec.samples[i], alt_index, SOURCE_RECORD, path) for i in idx]
        if not any(c is not None and c.alt_count > 0 for c in calls):
            continue
        if key in sites:
            _bump(skipped, "duplicate_site")
            continue
        sites[key] = calls
    return TrioSites(
        sites=sites,
        input_mode="multi_sample",
        coverage={r: "joint_multi_sample" for r in ROLES},
        vcf_sample_names=dict(zip(ROLES, sample_ids)),
        skipped=skipped,
    )


def ingest_single_sample_vcfs(paths: Mapping[str, str], assembly: str) -> TrioSites:
    """``paths`` maps each of ROLES to a single-sample VCF. Two streaming passes per gVCF/all-sites file, one otherwise."""
    per_role: Dict[str, Dict[SiteKey, Call]] = {}
    all_sites: Dict[str, bool] = {}
    names: Dict[str, str] = {}
    skipped: Dict[str, int] = {}
    for role in ROLES:
        path = paths[role]
        meta, samples = _header(path, assembly)
        if len(samples) != 1:
            raise FamilyRefusal([f"single_sample_vcf_expected:{role}:{len(samples)}_samples"])
        names[role] = samples[0]
        declared = _header_declares_all_sites(meta)
        seen_reference = False
        calls: Dict[SiteKey, Call] = {}
        for rec in _records(path, 1):
            kind, alt_index = _classify(rec)
            if kind == "reference":
                seen_reference = True
                continue
            if kind != "variant":
                _bump(skipped, f"{role}:{kind[5:]}")
                continue
            key = _primary_key(rec, alt_index, skipped, f"{role}:")
            if key is None:
                continue
            if key in calls:
                _bump(skipped, f"{role}:duplicate_site")
                continue
            calls[key] = _call(rec, rec.samples[0], alt_index, SOURCE_RECORD, path)
        per_role[role] = calls
        all_sites[role] = declared or seen_reference

    union = sorted(
        {k for calls in per_role.values() for k, c in calls.items() if c.alt_count > 0},
        key=lambda k: (k[0], k[1], k[2], k[3]),
    )
    sites: Dict[SiteKey, List[Optional[Call]]] = {k: [per_role[r].get(k) for r in ROLES] for k in union}

    for i, role in enumerate(ROLES):
        if all_sites[role]:
            _fill_from_reference_blocks(paths[role], i, sites, union)

    return TrioSites(
        sites=sites,
        input_mode="single_sample_vcfs",
        coverage={r: ("all_sites_or_gvcf" if all_sites[r] else "variant_only") for r in ROLES},
        vcf_sample_names=names,
        skipped=skipped,
    )


def _fill_from_reference_blocks(
    path: str, role_index: int, sites: Dict[SiteKey, List[Optional[Call]]], keys: Sequence[SiteKey]
) -> None:
    """Second pass over a gVCF/all-sites file: a called hom-ref reference record covering a site's whole REF span makes this
    member hom-ref there. Sites already holding a call from a variant record are left as they are."""
    by_chrom: Dict[str, Tuple[List[int], List[SiteKey]]] = {}
    for key in keys:
        if sites[key][role_index] is None:
            pos_list, key_list = by_chrom.setdefault(key[0], ([], []))
            pos_list.append(key[1])
            key_list.append(key)
    if not by_chrom:
        return
    for rec in _records(path, 1):
        kind, _ = _classify(rec)
        if kind != "reference":
            continue
        chrom = common.canonical_chrom(rec.chrom)
        target = by_chrom.get(chrom)
        if target is None:
            continue
        start = rec.pos
        end = _info_end(rec.info) or (rec.pos + len(rec.ref) - 1)
        pos_list, key_list = target
        i = bisect.bisect_left(pos_list, start)
        if i >= len(pos_list) or pos_list[i] > end:
            continue
        call = _call(rec, rec.samples[0], 0, SOURCE_REF_BLOCK, path)
        if not call.called or call.alt_count != 0:
            continue
        while i < len(pos_list) and pos_list[i] <= end:
            key = key_list[i]
            if key[1] + len(key[2]) - 1 <= end and sites[key][role_index] is None:
                sites[key][role_index] = call
            i += 1
