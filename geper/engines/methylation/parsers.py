"""Parsers for methylation call files. Each yields :class:`CpGSite` records and counts what it could not use.

A malformed data line is counted as ``invalid`` (never repaired, never silently dropped). Lines that are valid but not CpG
data for this analysis (comments, headers, non-CG contexts, other modification codes, array no-calls) are counted as
``skipped`` with a reason. A file whose layout does not match the declared format at all is refused with
:class:`MethylationInputError`.

Formats
  bismark_cov         Bismark ``bismark_methylation_extractor --bedGraph`` / ``coverage2cytosine`` coverage file:
                      chrom, start, end, methylation_percentage, count_methylated, count_unmethylated (1-based; start==end,
                      or end==start+1 for ``--merge_CpG`` output). The strand is not in the file, so no merging is possible.
  bismark_cpg_report  Bismark ``coverage2cytosine`` CpG report: chrom, pos (1-based), strand, count_methylated,
                      count_unmethylated, C-context, trinucleotide context. Only context ``CG`` is used.
  modkit_bedmethyl    ``modkit pileup`` bedMethyl, 18 columns (layout from the modkit documentation, "intro_pileup"): chrom,
                      start (0-based), end, mod code[,motif,offset], score, strand, start, end, color, Nvalid_cov,
                      percent modified, Nmod, Ncanonical, Nother_mod, Ndelete, Nfail, Ndiff, Nnocall. Columns may be
                      separated by tabs or (older modkit releases) partly by spaces; fields never contain whitespace.
  array_beta          probe_id <TAB> beta, with a separately supplied probe->coordinate manifest (never bundled).
"""

from __future__ import annotations

from typing import Dict, Iterable, Iterator, List, Optional, Tuple

from .model import (
    FORMAT_ARRAY_BETA,
    FORMAT_BISMARK_COV,
    FORMAT_BISMARK_CPG_REPORT,
    FORMAT_MODKIT_BEDMETHYL,
    CpGSite,
    MethylationInputError,
    ParseStats,
    iter_lines,
    read_header_directives,
)

_PCT_TOLERANCE = 0.01  # percentage points; Bismark and modkit print the percentage rounded


def _int(s: str) -> Optional[int]:
    try:
        v = int(s)
    except ValueError:
        return None
    return v


def _float(s: str) -> Optional[float]:
    try:
        v = float(s)
    except ValueError:
        return None
    if v != v or v in (float("inf"), float("-inf")):
        return None
    return v


def _skip_line(line: str) -> bool:
    return line == "" or line.startswith("#") or line.startswith("track ") or line.startswith("browser ")


# ── Bismark coverage ───────────────────────────────────────────────────────────────────────────────────────────────────────
def parse_bismark_cov(path: str, stats: ParseStats) -> Iterator[CpGSite]:
    for lineno, line in iter_lines(path):
        stats.lines_total += 1
        if _skip_line(line):
            stats.skipped("comment_or_track_line")
            continue
        f = line.split("\t")
        if len(f) != 6:
            stats.invalid(lineno, f"expected 6 tab-separated columns, found {len(f)}")
            continue
        chrom = f[0]
        start, end, m, u = _int(f[1]), _int(f[2]), _int(f[4]), _int(f[5])
        pct = _float(f[3])
        if chrom == "" or start is None or end is None or m is None or u is None or pct is None:
            stats.invalid(lineno, "non-numeric or empty field")
            continue
        if start < 1 or end < start or end - start > 1 or m < 0 or u < 0 or not 0.0 <= pct <= 100.0:
            stats.invalid(lineno, "coordinate or count out of range")
            continue
        if m + u > 0 and abs(pct - 100.0 * m / (m + u)) > _PCT_TOLERANCE:
            stats.invalid(lineno, "methylation_percentage contradicts counts")
            continue
        stats.records_valid += 1
        stats.seen(chrom, end)
        yield CpGSite(chrom, start - 1, ".", m, u)


# ── Bismark CpG report ─────────────────────────────────────────────────────────────────────────────────────────────────────
def parse_bismark_cpg_report(path: str, stats: ParseStats, *, merge_strands: bool) -> Iterator[CpGSite]:
    """With ``merge_strands`` the reverse-strand C (at the G of the forward CpG) is moved to the forward C position and given
    strand ``.``; summing the two observations is done by the consumer (:func:`merge_sites` or the region aggregator)."""
    for lineno, line in iter_lines(path):
        stats.lines_total += 1
        if _skip_line(line):
            stats.skipped("comment_or_track_line")
            continue
        f = line.split("\t")
        if len(f) != 7:
            stats.invalid(lineno, f"expected 7 tab-separated columns, found {len(f)}")
            continue
        chrom, strand, context = f[0], f[2], f[5]
        pos, m, u = _int(f[1]), _int(f[3]), _int(f[4])
        if chrom == "" or pos is None or m is None or u is None:
            stats.invalid(lineno, "non-numeric or empty field")
            continue
        if pos < 1 or m < 0 or u < 0 or strand not in ("+", "-") or context not in ("CG", "CHG", "CHH"):
            stats.invalid(lineno, "coordinate, count, strand or context out of range")
            continue
        if context != "CG":
            stats.skipped(f"context_{context}")
            continue
        stats.records_valid += 1
        stats.seen(chrom, pos)
        pos0 = pos - 1
        if merge_strands and strand == "-":
            if pos0 < 1:
                stats.records_valid -= 1
                stats.invalid(lineno, "reverse-strand CpG at position 1 cannot be merged")
                continue
            yield CpGSite(chrom, pos0 - 1, ".", m, u)
        else:
            yield CpGSite(chrom, pos0, "." if merge_strands else strand, m, u)


# ── modkit pileup bedMethyl ────────────────────────────────────────────────────────────────────────────────────────────────
MODKIT_COLUMNS = 18


def _modkit_fields(line: str) -> List[str]:
    return line.split()


def check_modkit_layout(fields: List[str]) -> Optional[str]:
    """Why a split line is not a modkit pileup bedMethyl record, or None."""
    if len(fields) != MODKIT_COLUMNS:
        return f"expected {MODKIT_COLUMNS} columns, found {len(fields)}"
    ints = [fields[i] for i in (1, 2, 4, 6, 7, 9, 11, 12, 13, 14, 15, 16, 17)]
    if any(_int(x) is None for x in ints):
        return "integer column not an integer"
    if fields[5] not in ("+", "-", "."):
        return "strand column not +, - or ."
    if _float(fields[10]) is None:
        return "percent-modified column not a number"
    if fields[9] != fields[4]:
        return "score (column 5) differs from Nvalid_cov (column 10)"
    if len(fields[8].split(",")) != 3:
        return "colour column (9) is not an R,G,B triple"
    return None


def parse_modkit_bedmethyl(
    path: str, stats: ParseStats, *, merge_strands: bool, mod_code: str = "m"
) -> Iterator[CpGSite]:
    """``methylated`` = Nmod of ``mod_code``; ``unmethylated`` = Nvalid_cov - Nmod (canonical plus other modifications).

    The FIRST data record must match the 18-column layout, otherwise the whole file is refused. Later non-matching lines are
    counted invalid. A motif other than CG in column 4 is skipped; a bare mod code is accepted (the pileup is assumed to have
    been restricted to CpG, e.g. ``--cpg``: see the engine limitations).
    """
    first = True
    for lineno, line in iter_lines(path):
        stats.lines_total += 1
        if _skip_line(line):
            stats.skipped("comment_or_track_line")
            continue
        f = _modkit_fields(line)
        problem = check_modkit_layout(f)
        if first:
            first = False
            if problem is not None:
                raise MethylationInputError(f"not_modkit_pileup_bedmethyl:{problem} (line {lineno})")
        if problem is not None:
            stats.invalid(lineno, problem)
            continue
        chrom = f[0]
        start, end = int(f[1]), int(f[2])
        nvalid, nmod, ncanon, nother = int(f[9]), int(f[11]), int(f[12]), int(f[13])
        pct = float(f[10])
        if start < 0 or end != start + 1 or min(nvalid, nmod, ncanon, nother) < 0:
            stats.invalid(lineno, "coordinate or count out of range")
            continue
        if nvalid != nmod + ncanon + nother:
            stats.invalid(lineno, "Nvalid_cov != Nmod + Ncanonical + Nother_mod")
            continue
        if nvalid > 0 and abs(pct - 100.0 * nmod / nvalid) > _PCT_TOLERANCE:
            stats.invalid(lineno, "percent modified contradicts counts")
            continue
        code_parts = f[3].split(",")
        if code_parts[0] != mod_code:
            stats.skipped(f"mod_code_{code_parts[0]}")
            continue
        if len(code_parts) > 1 and code_parts[1] != "CG":
            stats.skipped(f"motif_{code_parts[1]}")
            continue
        strand = f[5]
        stats.records_valid += 1
        stats.seen(chrom, end)
        if merge_strands and strand == "-":
            if start < 1:
                stats.records_valid -= 1
                stats.invalid(lineno, "reverse-strand CpG at position 0 cannot be merged")
                continue
            yield CpGSite(chrom, start - 1, ".", nmod, nvalid - nmod)
        else:
            yield CpGSite(chrom, start, "." if merge_strands else strand, nmod, nvalid - nmod)


# ── arrays ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def parse_array_manifest(path: str, stats: ParseStats) -> Tuple[Dict[str, Tuple[str, int]], Dict[str, str]]:
    """Laboratory-supplied probe manifest: ``#assembly=GRCh37|GRCh38`` header, then probe_id, chrom, pos (1-based C of the
    CpG). Returns ({probe_id: (chrom, pos0)}, header directives). Duplicate probe ids are invalid (first kept)."""
    header = read_header_directives(path)
    probes: Dict[str, Tuple[str, int]] = {}
    for lineno, line in iter_lines(path):
        stats.lines_total += 1
        if _skip_line(line):
            stats.skipped("comment_line")
            continue
        f = line.split("\t")
        if len(f) < 3:
            stats.invalid(lineno, f"expected >= 3 tab-separated columns, found {len(f)}")
            continue
        pos = _int(f[2])
        if pos is None:
            if f[0].lower() in ("probe_id", "probe", "ilmnid", "id"):
                stats.skipped("header_line")
            else:
                stats.invalid(lineno, "position not an integer")
            continue
        if f[0] == "" or f[1] == "" or pos < 1:
            stats.invalid(lineno, "empty probe id / chrom or position < 1")
            continue
        if f[0] in probes:
            stats.invalid(lineno, f"duplicate probe id {f[0]}")
            continue
        probes[f[0]] = (f[1], pos - 1)
        stats.records_valid += 1
        stats.seen(f[1], pos)
    return probes, header


_NO_CALL = ("", "NA", "NaN", "nan", "N/A", ".")


def parse_array_beta(path: str, stats: ParseStats, manifest: Dict[str, Tuple[str, int]]) -> Iterator[CpGSite]:
    seen: set[str] = set()
    first_data = True
    for lineno, line in iter_lines(path):
        stats.lines_total += 1
        if _skip_line(line):
            stats.skipped("comment_line")
            continue
        f = line.split("\t")
        if len(f) != 2:
            stats.invalid(lineno, f"expected 2 tab-separated columns, found {len(f)}")
            continue
        probe, raw = f[0].strip(), f[1].strip()
        was_first, first_data = first_data, False
        if was_first and _float(raw) is None and raw not in _NO_CALL:
            stats.skipped("header_line")
            continue
        if probe == "":
            stats.invalid(lineno, "empty probe id")
            continue
        if probe in seen:
            stats.invalid(lineno, f"duplicate probe id {probe}")
            continue
        seen.add(probe)
        if raw in _NO_CALL:
            stats.skipped("beta_no_call")
            continue
        beta = _float(raw)
        if beta is None or not 0.0 <= beta <= 1.0:
            stats.invalid(lineno, "beta not a number in [0, 1]")
            continue
        loc = manifest.get(probe)
        if loc is None:
            stats.skipped("probe_not_in_manifest")
            continue
        stats.records_valid += 1
        yield CpGSite(loc[0], loc[1], ".", beta=beta)


# ── helpers ────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def merge_sites(sites: Iterable[CpGSite]) -> List[CpGSite]:
    """Sum count-based observations that share (chrom, pos0, strand); used after strand-merging parsers. Order: first seen."""
    acc: Dict[Tuple[str, int, str], CpGSite] = {}
    for s in sites:
        if s.beta is not None:
            raise ValueError("array beta values cannot be merged by summing counts")
        key = (s.chrom, s.pos0, s.strand)
        cur = acc.get(key)
        if cur is None:
            acc[key] = CpGSite(s.chrom, s.pos0, s.strand, s.methylated, s.unmethylated)
        else:
            cur.methylated += s.methylated
            cur.unmethylated += s.unmethylated
    return list(acc.values())


def parse_calls(
    path: str,
    fmt: str,
    stats: ParseStats,
    *,
    merge_strands: bool = True,
    modkit_mod_code: str = "m",
    array_manifest: Optional[Dict[str, Tuple[str, int]]] = None,
) -> Iterator[CpGSite]:
    if fmt == FORMAT_BISMARK_COV:
        return parse_bismark_cov(path, stats)
    if fmt == FORMAT_BISMARK_CPG_REPORT:
        return parse_bismark_cpg_report(path, stats, merge_strands=merge_strands)
    if fmt == FORMAT_MODKIT_BEDMETHYL:
        return parse_modkit_bedmethyl(path, stats, merge_strands=merge_strands, mod_code=modkit_mod_code)
    if fmt == FORMAT_ARRAY_BETA:
        if array_manifest is None:
            raise MethylationInputError(
                "array_manifest_required: beta values need a laboratory-supplied probe manifest"
            )
        return parse_array_beta(path, stats, array_manifest)
    raise MethylationInputError(f"unknown_format:{fmt}")
