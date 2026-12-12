"""Fusion transcripts from Arriba ``fusions.tsv`` (and optionally STAR-Fusion ``star-fusion.fusion_predictions.tsv``).

Both are parsed BY HEADER NAME, never by column position, so added or reordered columns do not shift values.

Arriba columns (Arriba documentation, "Output files", checked against the upstream repository on 2026-12-08): #gene1,
gene2, strand1(gene/fusion), strand2(gene/fusion), breakpoint1, breakpoint2, site1, site2, type, split_reads1,
split_reads2, discordant_mates, coverage1, coverage2, confidence, reading_frame, tags, retained_protein_domains,
closest_genomic_breakpoint1, closest_genomic_breakpoint2, gene_id1, gene_id2, transcript_id1, transcript_id2,
direction1, direction2, filters, fusion_transcript, peptide_sequence, read_identifiers.
Required here: gene1, gene2, breakpoint1, breakpoint2, split_reads1, split_reads2, discordant_mates, confidence.
``confidence`` is one of low / medium / high (Arriba documentation). Mapping: high -> detected; medium, low -> uncertain;
anything else -> invalid record.

STAR-Fusion has no confidence tier. Required columns: #FusionName, JunctionReadCount, SpanningFragCount, LeftBreakpoint,
RightBreakpoint. A prediction is ``detected`` when JunctionReadCount >= star_fusion_min_junction_reads and (when the column
exists) LargeAnchorSupport is YES_LDAS; otherwise ``uncertain``.

Interpretation is always ``unclassified``: germline diagnostic interpretation of fusions is out of scope (fusions are
mainly an oncology finding).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .common import FUSION_SCHEME, RULESET_VERSION, ParseIssues, RnaInputError, canonical_contig, iter_lines, parse_int
from .config import RnaConfig

ARRIBA_REQUIRED = (
    "gene1",
    "gene2",
    "breakpoint1",
    "breakpoint2",
    "split_reads1",
    "split_reads2",
    "discordant_mates",
    "confidence",
)
ARRIBA_CONFIDENCE = {"high": "detected", "medium": "uncertain", "low": "uncertain"}
STAR_FUSION_REQUIRED = ("FusionName", "JunctionReadCount", "SpanningFragCount", "LeftBreakpoint", "RightBreakpoint")


@dataclass
class FusionCall:
    caller: str
    gene1: str
    gene2: str
    breakpoint1: str
    breakpoint2: str
    call_status: str
    support: Dict[str, Any]
    line_no: int
    fields: Dict[str, str]


@dataclass
class FusionParse:
    caller: str
    calls: List[FusionCall] = field(default_factory=list)
    issues: ParseIssues = field(default_factory=ParseIssues)
    data_lines: int = 0


def _header(cols: Sequence[str]) -> List[str]:
    return [c.lstrip("#").strip() for c in cols]


def _breakpoint(text: str) -> Optional[Tuple[str, int]]:
    """Arriba ``chr:pos``; STAR-Fusion ``chr:pos:strand``."""
    parts = text.split(":")
    if len(parts) not in (2, 3) or not parts[0]:
        return None
    pos = parse_int(parts[1])
    if pos is None or pos < 1:
        return None
    return parts[0], pos


def _read_table(path: Path, required: Sequence[str], caller: str) -> Tuple[List[str], List[Tuple[int, List[str]]]]:
    header: Optional[List[str]] = None
    rows: List[Tuple[int, List[str]]] = []
    for n, line in iter_lines(path):
        if not line.strip():
            continue
        cols = line.split("\t")
        if header is None:
            if not line.startswith("#"):
                raise RnaInputError(f"{caller}: first line is not a '#'-prefixed header")
            header = _header(cols)
            missing = [c for c in required if c not in header]
            if missing:
                raise RnaInputError(f"{caller}: required columns missing from header: {', '.join(missing)}")
            continue
        rows.append((n, cols))
    if header is None:
        raise RnaInputError(f"{caller}: empty file (no header)")
    return header, rows


def parse_arriba(path: Path) -> FusionParse:
    header, rows = _read_table(path, ARRIBA_REQUIRED, "arriba")
    res = FusionParse("arriba")
    for n, cols in rows:
        res.data_lines += 1
        if len(cols) != len(header):
            res.issues.add(n, f"expected {len(header)} columns, found {len(cols)}")
            continue
        f = dict(zip(header, cols))
        status = ARRIBA_CONFIDENCE.get(f["confidence"].strip())
        if status is None:
            res.issues.add(n, f"confidence {f['confidence']!r} not low/medium/high")
            continue
        nums = {k: parse_int(f[k]) for k in ("split_reads1", "split_reads2", "discordant_mates")}
        if any(v is None or v < 0 for v in nums.values()):
            res.issues.add(n, "read support not a non-negative integer")
            continue
        b1, b2 = _breakpoint(f["breakpoint1"]), _breakpoint(f["breakpoint2"])
        if b1 is None or b2 is None:
            res.issues.add(n, "breakpoint not chrom:pos")
            continue
        support: Dict[str, Any] = dict(nums)
        support["confidence"] = f["confidence"].strip()
        for k in ("type", "reading_frame", "site1", "site2", "coverage1", "coverage2", "filters"):
            if k in f:
                support[k] = f[k]
        res.calls.append(
            FusionCall("arriba", f["gene1"], f["gene2"], f["breakpoint1"], f["breakpoint2"], status, support, n, f)
        )
    return res


def parse_star_fusion(path: Path, cfg: RnaConfig) -> FusionParse:
    header, rows = _read_table(path, STAR_FUSION_REQUIRED, "star-fusion")
    res = FusionParse("star-fusion")
    min_jr = cfg.star_fusion_min_junction_reads.value
    for n, cols in rows:
        res.data_lines += 1
        if len(cols) != len(header):
            res.issues.add(n, f"expected {len(header)} columns, found {len(cols)}")
            continue
        f = dict(zip(header, cols))
        jr, sf = parse_int(f["JunctionReadCount"]), parse_int(f["SpanningFragCount"])
        if jr is None or sf is None or jr < 0 or sf < 0:
            res.issues.add(n, "read support not a non-negative integer")
            continue
        b1, b2 = _breakpoint(f["LeftBreakpoint"]), _breakpoint(f["RightBreakpoint"])
        name = f["FusionName"]
        if b1 is None or b2 is None or "--" not in name:
            res.issues.add(n, "breakpoint not chrom:pos[:strand] or FusionName not GENE1--GENE2")
            continue
        g1, _, g2 = name.partition("--")
        lda = f.get("LargeAnchorSupport")
        ok = jr >= min_jr and (lda is None or lda.strip() == "YES_LDAS")
        support: Dict[str, Any] = {"JunctionReadCount": jr, "SpanningFragCount": sf}
        for k in ("SpliceType", "LargeAnchorSupport", "FFPM"):
            if k in f:
                support[k] = f[k]
        res.calls.append(
            FusionCall(
                "star-fusion",
                g1,
                g2,
                f["LeftBreakpoint"],
                f["RightBreakpoint"],
                "detected" if ok else "uncertain",
                support,
                n,
                f,
            )
        )
    return res


def fusion_record_counts(p: FusionParse) -> Dict[str, int]:
    det = sum(1 for c in p.calls if c.call_status == "detected")
    return {"detected": det, "uncertain": len(p.calls) - det, "unsupported": 0, "invalid": p.issues.invalid}


def fusion_findings(
    p: FusionParse, cfg: RnaConfig, *, tissue: str, evidence: Sequence[Mapping[str, Any]] = ()
) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen: Dict[str, int] = {}
    for c in p.calls:
        b1 = _breakpoint(c.breakpoint1)
        b2 = _breakpoint(c.breakpoint2)
        assert b1 is not None and b2 is not None  # validated by the parser
        base = f"rna:fusion:{p.caller}:{c.gene1}--{c.gene2}:{canonical_contig(b1[0])}:{b1[1]}-{canonical_contig(b2[0])}:{b2[1]}"
        k = seen.get(base, 0)
        seen[base] = k + 1
        fid = base if k == 0 else f"{base}#{k + 1}"
        thresholds: Dict[str, Any] = {}
        if p.caller == "star-fusion":
            thresholds["star_fusion_min_junction_reads"] = cfg.star_fusion_min_junction_reads.to_dict()
        else:
            thresholds["confidence_mapping"] = "Arriba confidence high -> detected; medium/low -> uncertain"
        out.append(
            {
                "finding_id": fid,
                "locus": {
                    "breakpoint1": c.breakpoint1,
                    "breakpoint2": c.breakpoint2,
                    "gene1": c.gene1,
                    "gene2": c.gene2,
                },
                "call_status": c.call_status,
                "interpretation": {
                    "scheme": FUSION_SCHEME,
                    "classification": "fusion transcript observation",
                    "category": "unclassified",
                    "ruleset": RULESET_VERSION,
                },
                "evidence": [dict(e) for e in evidence],
                "raw_record": {
                    "sub_analysis": "fusions",
                    "caller": p.caller,
                    "source_line": c.line_no,
                    "support": c.support,
                    "fields": {k: v for k, v in c.fields.items() if k not in ("read_identifiers",)},
                    "tissue": tissue,
                    "thresholds": thresholds,
                },
            }
        )
    return out
