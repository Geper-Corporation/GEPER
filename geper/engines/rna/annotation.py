"""Minimal GTF reader for exon structures (GENCODE / Ensembl / RefSeq GTF): transcripts, genes, introns and splice sites.

Only ``exon`` features are read; a transcript's introns are the gaps between its consecutive exons. Coordinates are GTF's
1-based, fully closed coordinates, which match STAR's ``SJ.out.tab`` intron coordinates (first and last INTRONIC base):
intron = (exon_i.end + 1, exon_{i+1}.start - 1).

Written for this engine rather than importing kim_pipeline/pipeline/rna/transcript.py, whose class reads its file path from
a pipeline config dict and logs instead of counting malformed lines; the attribute parsing follows the same GTF convention.

The genome build a GTF declares in its header (Ensembl ``#!genome-build GRCh38.p14``; GENCODE ``##description: ... (GRCh38)``)
is read and compared with the declared assembly by the adapter: a mismatch is refused.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from .common import ContigStyles, ParseIssues, RnaInputError, canonical_contig, iter_lines

GENE_BIN = 1_000_000
_ATTR = re.compile(r'(\S+)\s+"([^"]*)"')
_BUILD = re.compile(r"\b(GRCh3[78]|hg19|hg38)\b", re.IGNORECASE)
_BUILD_ALIASES = {"grch37": "GRCh37", "hg19": "GRCh37", "grch38": "GRCh38", "hg38": "GRCh38"}


@dataclass
class Transcript:
    transcript_id: str
    gene_id: str
    gene_name: str
    chrom: str  # canonical contig key
    strand: str  # "+" or "-"
    exons: List[Tuple[int, int]] = field(default_factory=list)  # sorted by start after finalise()

    def exon_number(self, index: int) -> int:
        """Transcriptional exon number (1-based) of the exon at genomic-order ``index``."""
        return index + 1 if self.strand == "+" else len(self.exons) - index


@dataclass
class Gene:
    gene_id: str
    gene_name: str
    chrom: str
    strand: str
    start: int
    end: int
    transcript_ids: List[str] = field(default_factory=list)


@dataclass
class Annotation:
    transcripts: Dict[str, Transcript]
    genes: Dict[str, Gene]
    introns: Dict[
        Tuple[str, int, int], List[Tuple[str, int]]
    ]  # (chrom, start, end) -> [(transcript, exon index before)]
    left_sites: Dict[Tuple[str, int], List[Tuple[str, int]]]  # intron first base -> [(transcript, exon index before)]
    right_sites: Dict[Tuple[str, int], List[Tuple[str, int]]]  # intron last base -> [(transcript, exon index after)]
    gene_bins: Dict[Tuple[str, int], List[str]]
    contigs: Set[str]
    contig_styles: ContigStyles
    declared_build: Optional[str]
    issues: ParseIssues
    exon_lines: int

    def genes_containing(self, chrom: str, start: int, end: int) -> List[Gene]:
        """Genes whose span contains [start, end] (both canonical-contig coordinates)."""
        out = []
        for gid in self.gene_bins.get((chrom, start // GENE_BIN), ()):
            g = self.genes[gid]
            if g.start <= start and g.end >= end:
                out.append(g)
        return out

    def genes_overlapping_point(self, chrom: str, pos: int) -> List[Gene]:
        return self.genes_containing(chrom, pos, pos)

    def gene_by_name_or_id(self, key: str) -> Optional[Gene]:
        if key in self.genes:
            return self.genes[key]
        for g in self.genes.values():
            if g.gene_name == key:
                return g
        return None


def _attributes(text: str) -> Dict[str, str]:
    return {m.group(1): m.group(2) for m in _ATTR.finditer(text)}


def parse_gtf(path: Path) -> Annotation:
    issues = ParseIssues()
    styles = ContigStyles()
    declared: Optional[str] = None
    transcripts: Dict[str, Transcript] = {}
    exon_lines = 0
    for n, line in iter_lines(path):
        if not line.strip():
            continue
        if line.startswith("#"):
            if line.startswith("##gff-version"):
                raise RnaInputError("annotation: GFF3 is not supported; supply the GTF release of the same annotation")
            m = _BUILD.search(line)
            if m and declared is None:
                declared = _BUILD_ALIASES[m.group(1).lower()]
            continue
        cols = line.split("\t")
        if len(cols) != 9:
            issues.add(n, f"expected 9 tab-separated columns, found {len(cols)}")
            continue
        if cols[2] != "exon":
            continue
        exon_lines += 1
        try:
            start, end = int(cols[3]), int(cols[4])
        except ValueError:
            issues.add(n, "non-integer exon coordinates")
            continue
        if start < 1 or end < start:
            issues.add(n, "exon coordinates out of order")
            continue
        strand = cols[6]
        if strand not in ("+", "-"):
            issues.add(n, f"exon strand {strand!r} not + or -")
            continue
        attrs = _attributes(cols[8])
        tid, gid = attrs.get("transcript_id"), attrs.get("gene_id")
        if not tid or not gid:
            issues.add(n, "exon without transcript_id or gene_id")
            continue
        styles.add(cols[0])
        chrom = canonical_contig(cols[0])
        t = transcripts.get(tid)
        if t is None:
            t = Transcript(tid, gid, attrs.get("gene_name", gid), chrom, strand)
            transcripts[tid] = t
        elif t.chrom != chrom or t.strand != strand or t.gene_id != gid:
            issues.add(n, f"transcript {tid} changes contig, strand or gene")
            continue
        t.exons.append((start, end))
    return _index(transcripts, styles, declared, issues, exon_lines)


def _index(
    transcripts: Dict[str, Transcript],
    styles: ContigStyles,
    declared: Optional[str],
    issues: ParseIssues,
    exon_lines: int,
) -> Annotation:
    genes: Dict[str, Gene] = {}
    introns: Dict[Tuple[str, int, int], List[Tuple[str, int]]] = {}
    left: Dict[Tuple[str, int], List[Tuple[str, int]]] = {}
    right: Dict[Tuple[str, int], List[Tuple[str, int]]] = {}
    for t in transcripts.values():
        t.exons.sort()
        for i in range(len(t.exons) - 1):
            a, b = t.exons[i][1] + 1, t.exons[i + 1][0] - 1
            if b < a:  # overlapping/abutting exons: no intron
                continue
            introns.setdefault((t.chrom, a, b), []).append((t.transcript_id, i))
            left.setdefault((t.chrom, a), []).append((t.transcript_id, i))
            right.setdefault((t.chrom, b), []).append((t.transcript_id, i + 1))
        g = genes.get(t.gene_id)
        if g is None:
            g = Gene(t.gene_id, t.gene_name, t.chrom, t.strand, t.exons[0][0], t.exons[-1][1])
            genes[t.gene_id] = g
        g.start = min(g.start, t.exons[0][0])
        g.end = max(g.end, t.exons[-1][1])
        g.transcript_ids.append(t.transcript_id)
    bins: Dict[Tuple[str, int], List[str]] = {}
    for g in genes.values():
        for b in range(g.start // GENE_BIN, g.end // GENE_BIN + 1):
            bins.setdefault((g.chrom, b), []).append(g.gene_id)
    return Annotation(
        transcripts=transcripts,
        genes=genes,
        introns=introns,
        left_sites=left,
        right_sites=right,
        gene_bins=bins,
        contigs={t.chrom for t in transcripts.values()},
        contig_styles=styles,
        declared_build=declared,
        issues=issues,
        exon_lines=exon_lines,
    )
