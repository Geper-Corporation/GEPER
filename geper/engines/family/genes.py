"""Gene assignment for compound-heterozygosity grouping.

Two sources, either or both:
  * a gene-interval file: tab-separated ``chrom  start  end  gene`` with BED coordinates (0-based start, end exclusive), and a
    mandatory ``#assembly=GRCh37`` / ``#assembly=GRCh38`` line before the first interval that must equal the declared
    assembly. Other ``#`` lines are ignored. A variant is assigned to every interval overlapping its first REF base.
  * ``geper_results.json`` (geper/report/json_builder.py): ``variants[]`` each holding ``variant.{chrom,pos,ref,alt}``; the gene
    symbol is read with the same precedence the small-variant adapter uses (``interpretation.gene``, then
    ``interpretation_result.gene_symbol``, then ``variant.gene``). Only variants present there are grouped. A top-level
    ``assembly`` that contradicts the declared assembly is refused.
When both are given, the results JSON restricts WHICH variants are grouped and the gene symbols of both sources are united.
"""

from __future__ import annotations

import bisect
import json
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

from ..genome_wide import common
from .genotypes import FamilyRefusal, SiteKey, normalise


def _m(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


class GeneIntervals:
    def __init__(self, by_chrom: Dict[str, List[Tuple[int, int, str]]]) -> None:
        self._starts: Dict[str, List[int]] = {}
        self._iv: Dict[str, List[Tuple[int, int, str]]] = {}
        self._max_len: Dict[str, int] = {}
        for chrom, ivs in by_chrom.items():
            ivs.sort()
            self._iv[chrom] = ivs
            self._starts[chrom] = [s for s, _, _ in ivs]
            self._max_len[chrom] = max(e - s for s, e, _ in ivs)

    def genes_at(self, chrom: str, pos: int) -> Set[str]:
        """Genes whose interval contains 1-based ``pos`` (BED: start < pos <= end)."""
        starts = self._starts.get(chrom)
        if not starts:
            return set()
        ivs = self._iv[chrom]
        out: Set[str] = set()
        i = bisect.bisect_left(starts, pos) - 1
        floor = pos - self._max_len[chrom] - 1
        while i >= 0 and starts[i] >= floor:
            s, e, g = ivs[i]
            if s < pos <= e:
                out.add(g)
            i -= 1
        return out


def load_gene_intervals(path: str, assembly: str) -> GeneIntervals:
    declared: Optional[str] = None
    by_chrom: Dict[str, List[Tuple[int, int, str]]] = {}
    with open(path, "r", encoding="utf-8") as fh:
        for line_no, raw in enumerate(fh, start=1):
            line = raw.rstrip("\n").rstrip("\r")
            if not line.strip():
                continue
            if line.startswith("#"):
                if line.startswith("#assembly="):
                    declared = line.split("=", 1)[1].strip()
                continue
            if declared is None:
                raise FamilyRefusal(["gene_intervals_assembly_line_missing"])
            cols = line.split("\t")
            if len(cols) < 4 or not cols[1].isdigit() or not cols[2].isdigit() or not cols[3].strip():
                raise FamilyRefusal([f"gene_intervals_malformed:line{line_no}"])
            start, end = int(cols[1]), int(cols[2])
            if start >= end:
                raise FamilyRefusal([f"gene_intervals_empty_interval:line{line_no}"])
            by_chrom.setdefault(common.canonical_chrom(cols[0]), []).append((start, end, cols[3].strip()))
    if declared is None:
        raise FamilyRefusal(["gene_intervals_assembly_line_missing"])
    if declared != assembly:
        raise FamilyRefusal([f"gene_intervals_assembly_contradicts:{declared}!={assembly}"])
    if not by_chrom:
        raise FamilyRefusal(["gene_intervals_empty"])
    return GeneIntervals(by_chrom)


def load_results_genes(path: str, assembly: str) -> Dict[SiteKey, Set[str]]:
    """normalised site key -> gene symbols ({} for a variant without one) from geper_results.json."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            results = json.load(fh)
    except (OSError, ValueError) as exc:
        raise FamilyRefusal(["results_json_unreadable"]) from exc
    if not isinstance(results, Mapping) or not isinstance(results.get("variants"), list):
        raise FamilyRefusal(["results_json_has_no_variants_list"])
    declared = results.get("assembly")
    if declared in ("GRCh37", "GRCh38") and declared != assembly:
        raise FamilyRefusal([f"results_json_assembly_contradicts:{declared}!={assembly}"])
    out: Dict[SiteKey, Set[str]] = {}
    for index, variant in enumerate(results["variants"]):
        vd = _m(_m(variant).get("variant"))
        try:
            key = normalise(str(vd["chrom"]), int(vd["pos"]), str(vd["ref"]), str(vd["alt"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise FamilyRefusal([f"results_json_variant_malformed:{index}"]) from exc
        # Same precedence as geper/engines/small_variant/adapter.py (findings[].locus.gene).
        gene = (
            _m(_m(variant).get("interpretation")).get("gene")
            or _m(_m(variant).get("interpretation_result")).get("gene_symbol")
            or vd.get("gene")
        )
        genes = out.setdefault(key, set())
        if isinstance(gene, str) and gene.strip():
            genes.add(gene.strip())
    return out
