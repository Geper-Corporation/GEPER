"""Gene-overlap and breakpoint-in-gene annotation of CNV and SV records (call-set document records of structural_vcf/1).

What it reports, per record: the genes the event overlaps (wholly / partially), the genes in which a breakpoint falls
(taking each breakpoint's confidence interval into account: a gene counts if any position the breakpoint may lie at is
inside it), whether each breakpoint is imprecise, and a plain event label.

What it never does:
  * label a breakend pair a translocation: only a record the SOURCE called TRA is labelled one (the existing rule of
    clinical/genome_analysis/structural.py); an interchromosomal BND is described as a breakend joining two chromosomes;
  * classify pathogenicity (that is riggs2020.py, for copy-number losses and gains only);
  * infer a karyotype, phase, or resolve complex rearrangements.

Coordinates. VCF symbolic records put the base PRECEDING the event at POS (the parser keeps it verbatim), so the
affected interval of a symbolic DEL/DUP/INV/CNV is [POS + 1, END]; see ``affected_interval``.
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .reference_data import GeneInterval, ReferenceBundle

PRECISE = "precise"
UNQUANTIFIED = "imprecise_unquantified"


def affected_interval(start: int, end: int) -> Tuple[int, int]:
    """[POS + 1, END] for a symbolic record with END > POS; [POS, END] otherwise (a 1-bp event keeps its base)."""
    return (start + 1, end) if end > start else (start, end)


def _bp(d: Optional[Mapping[str, Any]], chrom: str, pos: int) -> Dict[str, Any]:
    if d is None:
        return {"chrom": chrom, "chrom_raw": chrom, "pos": pos, "ci_low": pos, "ci_high": pos, "precision": PRECISE}
    return dict(d)


def cnv_breakpoints(record: Mapping[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Start and end breakpoints of a CNV-class record or a two-breakpoint SV (DEL/DUP/INV)."""
    if record.get("kind") == "cnv":
        return (
            _bp(record.get("start_breakpoint"), record["chrom"], record["start"]),
            _bp(record.get("end_breakpoint"), record["chrom"], record["end"]),
        )
    bps = record["breakpoints"]
    return dict(bps[0]), dict(bps[1])


def alternative_intervals(start_bp: Mapping[str, Any], end_bp: Mapping[str, Any]) -> Dict[str, Tuple[int, int]]:
    """The affected interval at the called positions, and at the outer / inner limits of the breakpoint confidence
    intervals (inner only when it is still a valid interval)."""
    out = {"called": affected_interval(int(start_bp["pos"]), int(end_bp["pos"]))}
    if (start_bp["ci_low"], end_bp["ci_high"]) != (start_bp["pos"], end_bp["pos"]):
        out["outer"] = affected_interval(int(start_bp["ci_low"]), int(end_bp["ci_high"]))
    if (start_bp["ci_high"], end_bp["ci_low"]) != (start_bp["pos"], end_bp["pos"]):
        inner = affected_interval(int(start_bp["ci_high"]), int(end_bp["ci_low"]))
        if inner[0] <= inner[1]:
            out["inner"] = inner
    return out


def _symbols(genes: Sequence[GeneInterval]) -> List[str]:
    return sorted({g.symbol for g in genes})


def _breakpoint_entry(ref: ReferenceBundle, role: str, bp: Mapping[str, Any]) -> Dict[str, Any]:
    entry: Dict[str, Any] = {
        "role": role,
        "chrom": bp.get("chrom"),
        "chrom_raw": bp.get("chrom_raw"),
        "pos": bp.get("pos"),
        "ci_low": bp.get("ci_low"),
        "ci_high": bp.get("ci_high"),
        "precision": bp.get("precision", PRECISE),
        "imprecise": bp.get("precision", PRECISE) != PRECISE,
        "notation": bp.get("notation"),
    }
    if bp.get("chrom") is None:
        entry["genes"] = None
        entry["note"] = "breakpoint on a contig outside the primary chromosomes: not annotated"
        return entry
    genes = ref.genes_overlapping(bp["chrom"], int(bp["ci_low"]), int(bp["ci_high"]))
    entry["genes"] = None if genes is None else _symbols(genes)
    return entry


def _label(record: Mapping[str, Any]) -> str:
    if record.get("kind") == "cnv":
        return {"deletion": "copy-number loss", "duplication": "copy-number gain"}.get(
            record.get("cnv_type", ""), "copy-number change, direction not stated by the source"
        )
    sv_type = record.get("sv_type")
    if sv_type == "TRA":
        return "translocation (as called by the source)"
    if sv_type == "BND":
        if record.get("is_interchromosomal") is True:
            return "breakend joining two chromosomes (not labelled a translocation: the source did not call TRA)"
        return "breakend"
    return {"DEL": "deletion", "DUP": "duplication", "INV": "inversion", "INS": "insertion"}.get(
        str(sv_type), str(sv_type)
    )


def annotate_record(record: Mapping[str, Any], ref: ReferenceBundle) -> Dict[str, Any]:
    """Gene annotation of one CNV or SV record. ``genes_*`` are None when gene annotation was not supplied."""
    out: Dict[str, Any] = {"event_label": _label(record), "gene_annotation_supplied": ref.genes is not None}
    two_ended = record.get("kind") == "cnv" or record.get("sv_type") in ("DEL", "DUP", "INV")
    if two_ended:
        start_bp, end_bp = cnv_breakpoints(record)
        chrom = str(start_bp["chrom"])
        s, e = affected_interval(int(start_bp["pos"]), int(end_bp["pos"]))
        bps = [_breakpoint_entry(ref, "start", start_bp), _breakpoint_entry(ref, "end", end_bp)]
        genes = ref.genes_overlapping(chrom, s, e)
        out["span"] = {"chrom": chrom, "start": s, "end": e, "length_bp": e - s + 1}
        if genes is None:
            out.update(genes_overlapped=None, genes_wholly_contained=None, genes_partially_overlapped=None)
        else:
            whole = [g for g in genes if s <= g.start and e >= g.end]
            out["genes_overlapped"] = _symbols(genes)
            out["genes_wholly_contained"] = _symbols(whole)
            out["genes_partially_overlapped"] = sorted(set(out["genes_overlapped"]) - set(_symbols(whole)))
            out["protein_coding_genes_overlapped"] = _symbols([g for g in genes if g.protein_coding])
    else:
        bps_raw = list(record.get("breakpoints") or [])
        roles = ["own", "partner"]
        bps = [_breakpoint_entry(ref, roles[i] if i < 2 else f"bp{i}", bp) for i, bp in enumerate(bps_raw)]
        out["partner_status"] = record.get("partner_status")
        out["is_interchromosomal"] = record.get("is_interchromosomal")
    out["breakpoints"] = bps
    if ref.genes is None:
        out["genes_with_breakpoint_inside"] = None
    else:
        inside: set[str] = set()
        for bp in bps:
            for sym in bp.get("genes") or []:
                inside.add(sym)
        if two_ended and out.get("genes_wholly_contained"):
            inside -= set(out["genes_wholly_contained"])  # a wholly contained gene has no breakpoint inside it
        out["genes_with_breakpoint_inside"] = sorted(inside)
    out["any_breakpoint_imprecise"] = any(bp["imprecise"] for bp in bps)
    out["any_breakpoint_unquantified"] = any(bp["precision"] == UNQUANTIFIED for bp in bps)
    return out
