"""Splice-junction analysis from STAR ``SJ.out.tab`` against a transcript annotation.

``SJ.out.tab`` columns (STAR manual, section "Output splice junctions"):
  1 chromosome, 2 first base of the intron (1-based), 3 last base of the intron (1-based), 4 strand (0 undefined, 1 +, 2 -),
  5 intron motif (0 non-canonical, 1 GT/AG, 2 CT/AC, 3 GC/AG, 4 CT/GC, 5 AT/AC, 6 GT/AT), 6 annotated (0/1),
  7 uniquely mapping reads, 8 multi-mapping reads, 9 maximum spliced alignment overhang.

Classification uses the SUPPLIED annotation, not column 6: in STAR two-pass mode, junctions discovered in the first pass are
reported as "annotated" (STAR manual), so column 6 cannot tell a novel junction from a known one. Column 6 is kept in the
raw record.

Event classes (per junction, strand-aware):
  annotated                both ends match one annotated intron
  exon_skipping            both ends are splice sites of the SAME transcript, joining exon i to exon j > i+1
  novel_exon_combination   both ends are annotated splice sites, but no transcript explains the pair
  cryptic_donor            the acceptor end is annotated, the donor end is not
  cryptic_acceptor         the donor end is annotated, the acceptor end is not
  cryptic_site_strand_unknown  one end annotated, strand undetermined (SJ strand 0 and no unambiguous gene strand)
  unannotated_both_ends    inside a gene, neither end annotated
  intergenic               not contained in any annotated gene (counted, never reported)

Usage (PSI-like, FRASER-style psi5/psi3 on split reads only): for junction J with donor D and acceptor A,
  donor_usage    = n(J) / sum of n over all junctions sharing D
  acceptor_usage = n(J) / sum of n over all junctions sharing A
with n = uniquely mapping reads. On the + strand the donor is the intron's first base; on the - strand its last base.
Intron-retention reads are not in SJ.out.tab, so retention is NOT assessed (stated as a limitation).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from .annotation import Annotation, Gene
from .common import (
    OBSERVATION_SCHEME,
    RULESET_VERSION,
    ContigStyles,
    ParseIssues,
    canonical_contig,
    iter_lines,
    parse_int,
)
from .config import RnaConfig

STAR_STRAND = {"0": ".", "1": "+", "2": "-"}
STAR_MOTIF = {0: "non-canonical", 1: "GT/AG", 2: "CT/AC", 3: "GC/AG", 4: "CT/GC", 5: "AT/AC", 6: "GT/AT"}

ANNOTATED = "annotated"
EXON_SKIPPING = "exon_skipping"
NOVEL_COMBINATION = "novel_exon_combination"
CRYPTIC_DONOR = "cryptic_donor"
CRYPTIC_ACCEPTOR = "cryptic_acceptor"
CRYPTIC_UNKNOWN = "cryptic_site_strand_unknown"
UNANNOTATED_BOTH = "unannotated_both_ends"
INTERGENIC = "intergenic"
ABERRANT_EVENTS = (EXON_SKIPPING, NOVEL_COMBINATION, CRYPTIC_DONOR, CRYPTIC_ACCEPTOR, CRYPTIC_UNKNOWN, UNANNOTATED_BOTH)

NOT_EXPRESSED_REASON = "not expressed in this tissue"


@dataclass(frozen=True)
class Junction:
    chrom: str  # canonical
    raw_chrom: str
    start: int  # first intronic base
    end: int  # last intronic base
    strand: str  # "+", "-" or "."
    motif: int
    star_annotated: int
    unique_reads: int
    multi_reads: int
    max_overhang: int
    line_no: int
    raw_line: str


@dataclass
class SjParse:
    junctions: List[Junction]
    issues: ParseIssues
    styles: ContigStyles
    data_lines: int


def parse_sj_out_tab(path: Path) -> SjParse:
    issues = ParseIssues()
    styles = ContigStyles()
    out: List[Junction] = []
    seen: Set[Tuple[str, int, int, str]] = set()
    data_lines = 0
    for n, line in iter_lines(path):
        if not line.strip():
            continue
        data_lines += 1
        cols = line.split("\t")
        if len(cols) != 9:
            issues.add(n, f"expected 9 tab-separated columns, found {len(cols)}")
            continue
        ints = [parse_int(c) for c in cols[1:]]
        if any(v is None for v in ints):
            issues.add(n, "non-integer field")
            continue
        start, end, strand_code, motif, annotated, uniq, multi, overhang = (int(v) for v in ints)  # type: ignore[arg-type]
        if start < 1 or end < start:
            issues.add(n, "intron coordinates out of order")
            continue
        if str(strand_code) not in STAR_STRAND:
            issues.add(n, f"strand code {strand_code} not 0/1/2")
            continue
        if motif not in STAR_MOTIF:
            issues.add(n, f"intron motif {motif} not 0-6")
            continue
        if annotated not in (0, 1):
            issues.add(n, f"annotated flag {annotated} not 0/1")
            continue
        if uniq < 0 or multi < 0 or overhang < 0:
            issues.add(n, "negative read count or overhang")
            continue
        chrom = canonical_contig(cols[0])
        strand = STAR_STRAND[str(strand_code)]
        key = (chrom, start, end, strand)
        if key in seen:
            issues.add(n, "duplicate junction")
            continue
        seen.add(key)
        styles.add(cols[0])
        out.append(Junction(chrom, cols[0], start, end, strand, motif, annotated, uniq, multi, overhang, n, line))
    return SjParse(out, issues, styles, data_lines)


@dataclass
class JunctionCall:
    junction: Junction
    event: str
    strand: str  # resolved strand ("." when unknown)
    gene_ids: List[str]
    left_usage: float
    right_usage: float
    donor_usage: Optional[float]
    acceptor_usage: Optional[float]
    detail: Dict[str, Any] = field(default_factory=dict)

    @property
    def max_usage(self) -> float:
        return max(self.left_usage, self.right_usage)


@dataclass
class FocusVariant:
    """A DNA finding to look at in RNA: an identifier, a position and optionally the gene it was annotated to."""

    variant_id: str
    chrom: str
    pos: int
    gene: Optional[str] = None

    @classmethod
    def from_mapping(cls, d: Mapping[str, Any]) -> "FocusVariant":
        vid, chrom, pos = d.get("variant_id"), d.get("chrom"), d.get("pos")
        if not isinstance(vid, str) or not vid or not isinstance(chrom, str) or not chrom:
            raise ValueError("focus variant needs variant_id and chrom")
        if isinstance(pos, bool) or not isinstance(pos, int) or pos < 1:
            raise ValueError(f"focus variant {vid}: pos must be a positive integer")
        gene = d.get("gene")
        return cls(vid, chrom, pos, gene if isinstance(gene, str) and gene else None)


@dataclass
class JunctionAnalysis:
    calls: List[JunctionCall]
    record_counts: Dict[str, int]
    out_of_scope_rows: Dict[str, int]  # raw contig -> rows outside analysed contigs
    unsupported_rows: Dict[str, int]  # raw contig -> rows on analysed contigs absent from the annotation
    gene_reads: Dict[str, int]
    expressed_genes: List[str]
    not_expressed_genes: List[str]
    single_exon_genes: List[str]
    findings: List[Dict[str, Any]]
    focus_findings: List[Dict[str, Any]]
    focus_unanalysed: List[Dict[str, Any]]
    focus_analysed: List[Dict[str, Any]]


def _resolve_strand(j: Junction, genes: Sequence[Gene]) -> str:
    if j.strand != ".":
        return j.strand
    strands = {g.strand for g in genes}
    return strands.pop() if len(strands) == 1 else "."


def classify_junction(j: Junction, ann: Annotation) -> Tuple[str, str, List[str], Dict[str, Any]]:
    """(event, resolved strand, gene ids, detail) of one junction against the annotation. Usage is computed separately."""
    genes = ann.genes_containing(j.chrom, j.start, j.end)
    if j.strand != ".":
        stranded = [g for g in genes if g.strand == j.strand]
        genes = stranded or genes
    strand = _resolve_strand(j, genes)
    gene_ids = sorted(g.gene_id for g in genes)
    if (j.chrom, j.start, j.end) in ann.introns:
        tx = sorted({t for t, _ in ann.introns[(j.chrom, j.start, j.end)]})
        return ANNOTATED, strand, gene_ids, {"annotated_in_transcripts": tx}
    left = ann.left_sites.get((j.chrom, j.start), [])
    right = ann.right_sites.get((j.chrom, j.end), [])
    if left and right:
        lmap: Dict[str, int] = {}
        for t, i in left:
            lmap[t] = i
        skips = []
        for t, jx in right:
            before = lmap.get(t)
            if before is not None and jx > before + 1:
                tr = ann.transcripts[t]
                skipped = [
                    {"exon_number": tr.exon_number(k), "start": tr.exons[k][0], "end": tr.exons[k][1]}
                    for k in range(before + 1, jx)
                ]
                skips.append({"transcript_id": t, "gene_id": tr.gene_id, "skipped_exons": skipped})
        if skips:
            skips.sort(key=lambda s: str(s["transcript_id"]))
            gids = sorted({str(s["gene_id"]) for s in skips})
            return EXON_SKIPPING, strand, gids, {"skipping": skips}
        return NOVEL_COMBINATION, strand, gene_ids, {}
    if not gene_ids and not left and not right:
        return INTERGENIC, strand, [], {}
    if left or right:
        annotated_end = "left" if left else "right"
        if strand == ".":
            return CRYPTIC_UNKNOWN, strand, gene_ids, {"annotated_end": annotated_end}
        # + strand: left end = donor side. A known donor with a new acceptor is a cryptic acceptor, and vice versa.
        donor_known = (annotated_end == "left") == (strand == "+")
        event = CRYPTIC_ACCEPTOR if donor_known else CRYPTIC_DONOR
        if not gene_ids:
            sites = left or right
            gene_ids = sorted({ann.transcripts[t].gene_id for t, _ in sites})
        return event, strand, gene_ids, {"annotated_end": annotated_end}
    return UNANNOTATED_BOTH, strand, gene_ids, {}


def _usage(junctions: Iterable[Junction]) -> Tuple[Dict[Tuple[str, int], int], Dict[Tuple[str, int], int]]:
    left: Dict[Tuple[str, int], int] = {}
    right: Dict[Tuple[str, int], int] = {}
    for j in junctions:
        left[(j.chrom, j.start)] = left.get((j.chrom, j.start), 0) + j.unique_reads
        right[(j.chrom, j.end)] = right.get((j.chrom, j.end), 0) + j.unique_reads
    return left, right


def usage_ratio(reads: int, total: int) -> float:
    return reads / total if total > 0 else 0.0


def analyse_junctions(
    sj: SjParse,
    ann: Annotation,
    cfg: RnaConfig,
    *,
    tissue: str,
    genes_of_interest: Optional[Sequence[str]] = None,
    focus_variants: Sequence[FocusVariant] = (),
    evidence: Sequence[Mapping[str, Any]] = (),
) -> JunctionAnalysis:
    min_reads = int(cfg.junction_min_unique_reads.value)
    min_usage = cfg.junction_min_usage.value
    analysed_contigs = {canonical_contig(c) for c in cfg.analysed_contigs}

    in_scope: List[Junction] = []
    out_of_scope: Dict[str, int] = {}
    unsupported: Dict[str, int] = {}
    for j in sj.junctions:
        if j.chrom not in analysed_contigs:
            out_of_scope[j.raw_chrom] = out_of_scope.get(j.raw_chrom, 0) + 1
        elif j.chrom not in ann.contigs:
            unsupported[j.raw_chrom] = unsupported.get(j.raw_chrom, 0) + 1
        else:
            in_scope.append(j)

    left_tot, right_tot = _usage(in_scope)
    calls: List[JunctionCall] = []
    gene_reads: Dict[str, int] = {}
    counts = {"detected": 0, "uncertain": 0, "unsupported": sum(unsupported.values()), "invalid": sj.issues.invalid}
    for j in in_scope:
        event, strand, gids, detail = classify_junction(j, ann)
        lu = usage_ratio(j.unique_reads, left_tot[(j.chrom, j.start)])
        ru = usage_ratio(j.unique_reads, right_tot[(j.chrom, j.end)])
        donor = lu if strand == "+" else ru if strand == "-" else None
        acceptor = ru if strand == "+" else lu if strand == "-" else None
        calls.append(JunctionCall(j, event, strand, gids, lu, ru, donor, acceptor, detail))
        counts["detected" if j.unique_reads >= min_reads else "uncertain"] += 1
        if event != INTERGENIC:
            for gene_id in gids:
                gene_reads[gene_id] = gene_reads.get(gene_id, 0) + j.unique_reads

    # gene scope
    if genes_of_interest is None:
        scope_genes = sorted(ann.genes)
    else:
        found = (ann.gene_by_name_or_id(key) for key in genes_of_interest)
        scope_genes = sorted({hit.gene_id for hit in found if hit is not None})
    min_gene = cfg.gene_min_junction_reads.value
    expressed: List[str] = []
    not_expressed: List[str] = []
    single_exon: List[str] = []
    for gid in scope_genes:
        g = ann.genes[gid]
        if g.chrom not in analysed_contigs:
            continue
        if not any(len(ann.transcripts[t].exons) > 1 for t in g.transcript_ids):
            single_exon.append(gid)
        elif gene_reads.get(gid, 0) >= min_gene:
            expressed.append(gid)
        else:
            not_expressed.append(gid)
    expressed_set = set(expressed)

    findings: List[Dict[str, Any]] = []
    reported: List[JunctionCall] = []
    for c in calls:
        if c.event not in ABERRANT_EVENTS or not any(g in expressed_set for g in c.gene_ids):
            continue
        if c.junction.unique_reads < min_reads or c.max_usage < min_usage:
            continue
        reported.append(c)
        findings.append(_junction_finding(c, ann, cfg, tissue, evidence))

    ff, fu, fa = _focus(focus_variants, ann, calls, reported, expressed_set, set(not_expressed), cfg, tissue, evidence)
    return JunctionAnalysis(
        calls=calls,
        record_counts=counts,
        out_of_scope_rows=out_of_scope,
        unsupported_rows=unsupported,
        gene_reads=gene_reads,
        expressed_genes=expressed,
        not_expressed_genes=not_expressed,
        single_exon_genes=single_exon,
        findings=findings,
        focus_findings=ff,
        focus_unanalysed=fu,
        focus_analysed=fa,
    )


def junction_finding_id(c: JunctionCall) -> str:
    j = c.junction
    return f"rna:junction:{j.chrom}:{j.start}-{j.end}:{c.strand}"


def _interpretation(classification: str) -> Dict[str, Any]:
    return {
        "scheme": OBSERVATION_SCHEME,
        "classification": classification,
        "category": "unclassified",
        "ruleset": RULESET_VERSION,
    }


def _junction_finding(
    c: JunctionCall, ann: Annotation, cfg: RnaConfig, tissue: str, evidence: Sequence[Mapping[str, Any]]
) -> Dict[str, Any]:
    j = c.junction
    names = sorted({ann.genes[g].gene_name for g in c.gene_ids if g in ann.genes})
    return {
        "finding_id": junction_finding_id(c),
        "locus": {"chrom": j.raw_chrom, "start": j.start, "end": j.end, "strand": c.strand, "genes": names},
        "call_status": "detected",
        "interpretation": _interpretation(f"aberrant splice junction observation: {c.event}"),
        "evidence": [dict(e) for e in evidence],
        "raw_record": {
            "sub_analysis": "splice_junctions",
            "source_line": j.line_no,
            "sj_out_tab": j.raw_line,
            "event": c.event,
            "gene_ids": c.gene_ids,
            "unique_reads": j.unique_reads,
            "multi_mapping_reads": j.multi_reads,
            "max_overhang": j.max_overhang,
            "intron_motif": STAR_MOTIF[j.motif],
            "star_annotated_flag": j.star_annotated,
            "left_usage": round(c.left_usage, 6),
            "right_usage": round(c.right_usage, 6),
            "donor_usage": None if c.donor_usage is None else round(c.donor_usage, 6),
            "acceptor_usage": None if c.acceptor_usage is None else round(c.acceptor_usage, 6),
            "detail": c.detail,
            "tissue": tissue,
            "thresholds": {
                "junction_min_unique_reads": cfg.junction_min_unique_reads.to_dict(),
                "junction_min_usage": cfg.junction_min_usage.to_dict(),
            },
        },
    }


def _near(c: JunctionCall, pos: int, window: int) -> bool:
    j = c.junction
    if min(abs(pos - (j.start - 1)), abs(pos - (j.end + 1))) <= window:
        return True
    for s in c.detail.get("skipping", []):
        for ex in s["skipped_exons"]:
            if ex["start"] - window <= pos <= ex["end"] + window:
                return True
    return False


def _focus(
    variants: Sequence[FocusVariant],
    ann: Annotation,
    calls: Sequence[JunctionCall],
    reported: Sequence[JunctionCall],
    expressed: Set[str],
    not_expressed: Set[str],
    cfg: RnaConfig,
    tissue: str,
    evidence: Sequence[Mapping[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    window = int(cfg.focus_window_bp.value)
    min_reads = int(cfg.junction_min_unique_reads.value)
    findings: List[Dict[str, Any]] = []
    unanalysed: List[Dict[str, Any]] = []
    analysed: List[Dict[str, Any]] = []
    for v in variants:
        chrom = canonical_contig(v.chrom)
        scope_id = f"{v.variant_id} ({v.chrom}:{v.pos})"
        if chrom not in ann.contigs:
            unanalysed.append(_scope_item("locus", scope_id, "variant contig absent from the transcript annotation"))
            continue
        if v.gene is not None:
            g = ann.gene_by_name_or_id(v.gene)
            genes = [g] if g is not None else []
        else:
            genes = ann.genes_overlapping_point(chrom, v.pos)
        if not genes:
            unanalysed.append(_scope_item("locus", scope_id, "variant not within an annotated multi-exon gene"))
            continue
        gids = {g.gene_id for g in genes}
        if not gids & expressed:
            reason = NOT_EXPRESSED_REASON if gids & not_expressed else "gene not assessable from junction reads"
            unanalysed.append(_scope_item("locus", scope_id, reason))
            continue
        events = [c for c in reported if set(c.gene_ids) & gids and _near(c, v.pos, window)]
        local = sum(
            c.junction.unique_reads
            for c in calls
            if set(c.gene_ids) & gids and min(abs(v.pos - c.junction.start), abs(v.pos - c.junction.end)) <= window
        )
        supporting = bool(events)
        status = "detected" if supporting or local >= min_reads else "uncertain"
        verb = "supporting" if supporting else "not supporting"
        analysed.append(_scope_item("locus", scope_id, None))
        findings.append(
            {
                "finding_id": f"rna:focus:{v.variant_id}",
                "locus": {"chrom": v.chrom, "start": v.pos, "end": v.pos, "variant_id": v.variant_id},
                "call_status": status,
                "interpretation": _interpretation(
                    f"RNA observation {verb} aberrant splicing near variant {v.variant_id}"
                ),
                "evidence": [dict(e) for e in evidence],
                "raw_record": {
                    "sub_analysis": "splice_junctions_focus",
                    "variant_id": v.variant_id,
                    "genes": sorted(ann.genes[g].gene_name for g in gids),
                    "supporting_events": [junction_finding_id(c) for c in events],
                    "local_junction_unique_reads": local,
                    "window_bp": cfg.focus_window_bp.to_dict(),
                    "insufficient_local_coverage": status == "uncertain",
                    "tissue": tissue,
                    "note": "Observation only. It does not set, change or weigh any ACMG/AMP criterion.",
                },
            }
        )
    return findings, unanalysed, analysed


def _scope_item(kind: str, ident: str, reason: Optional[str]) -> Dict[str, Any]:
    d: Dict[str, Any] = {"kind": kind, "id": ident, "sub_analysis": "splice_junctions_focus"}
    if reason is not None:
        d["reason"] = reason
    return d
