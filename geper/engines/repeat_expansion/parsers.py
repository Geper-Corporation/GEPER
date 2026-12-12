"""Parsers for repeat-genotype inputs: ExpansionHunter VCF (v3-v5 layout) and a simple generic TSV.

Both produce the same ``LocusRecord`` objects. A record that cannot be read is never repaired: it is kept as an
``InvalidRecord`` with a reason code and its raw text, and counted as ``invalid`` by the engine. Whole-file problems (no
header, not exactly one sample column) raise ``RepeatInputError``.

ExpansionHunter VCF fields read
  REF column / ALT ``<STRn>``     reference base; ALT n = repeat count of that alternative allele
  INFO  END, REF (reference repeat count), RL (reference length, bp), RU (repeat unit), REPID, VARID (v3+)
  FORMAT GT, SO (SPANNING/FLANKING/INREPEAT per allele), REPCN (e.g. 17/40), REPCI (e.g. 17-17/38-43), LC (locus
         coverage), ADSP/ADFL/ADIR (spanning/flanking/in-repeat read counts per allele; optional)

Generic TSV (for GangSTR, TRGT or any caller after conversion): tab-separated, ``#`` comment lines allowed, one header row.
  required columns  locus_id, allele1, allele2, ci1, ci2      (allele2/ci2 may be ``.`` for a single reported allele;
                                                               a CI is ``low-high``)
  optional columns  coverage, support1, support2, repeat_unit, chrom, start, end
"""

from __future__ import annotations

import gzip
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

SUPPORT_TYPES = frozenset({"SPANNING", "FLANKING", "INREPEAT"})
_STR_ALT = re.compile(r"^<STR(\d+)>$")
_CI = re.compile(r"^(\d+)-(\d+)$")


class RepeatInputError(ValueError):
    """The input file as a whole cannot be read (as opposed to one malformed record)."""


class _RecordError(ValueError):
    pass


@dataclass(frozen=True)
class AlleleCall:
    repeat_units: int  # caller's point estimate
    ci_low: int
    ci_high: int
    support: Optional[str]  # SPANNING / FLANKING / INREPEAT, None when the input does not say
    gt_index: Optional[int] = None  # VCF GT allele index (0 = reference)


@dataclass(frozen=True)
class LocusRecord:
    line_no: int
    caller_locus_id: str  # VARID when present, else REPID (VCF); locus_id (TSV)
    repid: Optional[str]
    varid: Optional[str]
    repeat_unit: Optional[str]
    chrom: Optional[str]
    pos: Optional[int]
    end: Optional[int]
    reference_units: Optional[int]
    reference_length_bp: Optional[int]
    coverage: Optional[float]
    genotype: Optional[str]
    alleles: Tuple[AlleleCall, ...]
    no_call: bool
    read_counts: Dict[str, str]
    raw: str


@dataclass(frozen=True)
class InvalidRecord:
    line_no: int
    reason: str
    raw: str
    caller_locus_id: Optional[str] = None


@dataclass
class ParsedInput:
    input_format: str
    records: List[LocusRecord] = field(default_factory=list)
    invalid: List[InvalidRecord] = field(default_factory=list)
    header_lines: List[str] = field(default_factory=list)
    sample_name: Optional[str] = None


def _read_text(data: bytes, name: str) -> str:
    if data[:2] == b"\x1f\x8b":
        try:
            data = gzip.decompress(data)
        except (OSError, EOFError) as exc:
            raise RepeatInputError(f"{name}: gzip stream is damaged: {exc}") from exc
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RepeatInputError(f"{name}: not UTF-8 text: {exc}") from exc


def _int(value: str, what: str) -> int:
    if not value.isdigit():
        raise _RecordError(f"{what}_not_a_non_negative_integer")
    return int(value)


def _parse_ci(text: str, what: str) -> Tuple[int, int]:
    m = _CI.match(text)
    if not m:
        raise _RecordError(f"{what}_malformed")
    lo, hi = int(m.group(1)), int(m.group(2))
    if lo > hi:
        raise _RecordError(f"{what}_low_above_high")
    return lo, hi


def _parse_info(text: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    if text in ("", "."):
        return out
    for item in text.split(";"):
        if "=" in item:
            k, v = item.split("=", 1)
            out[k] = v
        else:
            out[item] = ""
    return out


def _vcf_record(line_no: int, line: str) -> LocusRecord:
    cols = line.split("\t")
    if len(cols) != 10:
        raise _RecordError(f"expected_10_columns_got_{len(cols)}")
    chrom, pos_s, _id, _ref, alt, _qual, _filt, info_s, fmt_s, sample_s = cols
    pos = _int(pos_s, "POS")
    info = _parse_info(info_s)
    for key in ("END", "REF", "RL", "RU", "REPID"):
        if not info.get(key):
            raise _RecordError(f"INFO_{key}_missing")
    end = _int(info["END"], "INFO_END")
    if end < pos:
        raise _RecordError("INFO_END_before_POS")
    ref_units = _int(info["REF"], "INFO_REF")
    ref_len = _int(info["RL"], "INFO_RL")
    ru = info["RU"].upper()
    if not re.fullmatch(r"[ACGTN]+", ru):
        raise _RecordError("INFO_RU_not_a_nucleotide_sequence")
    repid = info["REPID"]
    varid = info.get("VARID") or None
    caller_id = varid or repid

    alt_units: List[int] = []
    if alt != ".":
        for a in alt.split(","):
            m = _STR_ALT.match(a)
            if not m:
                raise _RecordError("ALT_not_STRn")
            alt_units.append(int(m.group(1)))

    keys = fmt_s.split(":")
    vals = sample_s.split(":")
    if len(vals) > len(keys):
        raise _RecordError("FORMAT_sample_field_count_mismatch")
    fmt = dict(zip(keys, vals + ["."] * (len(keys) - len(vals))))
    gt = fmt.get("GT")
    if gt is None:
        raise _RecordError("FORMAT_GT_missing")
    gt_parts = re.split(r"[/|]", gt)
    if all(p == "." for p in gt_parts):
        # No call: the caller could not genotype this locus. Not an error, and never a normal result.
        lc = fmt.get("LC", ".")
        coverage = float(lc) if re.fullmatch(r"\d+(\.\d+)?", lc) else None
        return LocusRecord(
            line_no, caller_id, repid, varid, ru, chrom, pos, end, ref_units, ref_len, coverage, gt, (), True, {}, line
        )
    if any(p == "." for p in gt_parts) or not all(p.isdigit() for p in gt_parts):
        raise _RecordError("FORMAT_GT_malformed")
    if len(gt_parts) not in (1, 2):
        raise _RecordError("FORMAT_GT_ploidy_unsupported")
    for key in ("REPCN", "REPCI", "SO", "LC"):
        if fmt.get(key) in (None, "", "."):
            raise _RecordError(f"FORMAT_{key}_missing")
    repcn = fmt["REPCN"].split("/")
    repci = fmt["REPCI"].split("/")
    so = fmt["SO"].split("/")
    n = len(gt_parts)
    if not (len(repcn) == len(repci) == len(so) == n):
        raise _RecordError("FORMAT_per_allele_field_count_mismatch")
    lc_s = fmt["LC"]
    if not re.fullmatch(r"\d+(\.\d+)?", lc_s):
        raise _RecordError("FORMAT_LC_malformed")
    read_counts: Dict[str, str] = {}
    for key in ("ADSP", "ADFL", "ADIR"):
        v = fmt.get(key)
        if v not in (None, "", "."):
            assert v is not None
            parts = v.split("/")
            if len(parts) != n or not all(p.isdigit() for p in parts):
                raise _RecordError(f"FORMAT_{key}_malformed")
            read_counts[key] = v

    alleles: List[AlleleCall] = []
    for i in range(n):
        gi = int(gt_parts[i])
        units = _int(repcn[i], "FORMAT_REPCN")
        lo, hi = _parse_ci(repci[i], "FORMAT_REPCI")
        if so[i] not in SUPPORT_TYPES:
            raise _RecordError("FORMAT_SO_unknown_support_type")
        if gi == 0:
            expected = ref_units
        elif gi <= len(alt_units):
            expected = alt_units[gi - 1]
        else:
            raise _RecordError("FORMAT_GT_index_beyond_ALT")
        if units != expected:
            raise _RecordError("FORMAT_REPCN_contradicts_GT_allele")
        alleles.append(AlleleCall(units, lo, hi, so[i], gi))
    return LocusRecord(
        line_no,
        caller_id,
        repid,
        varid,
        ru,
        chrom,
        pos,
        end,
        ref_units,
        ref_len,
        float(lc_s),
        gt,
        tuple(alleles),
        False,
        read_counts,
        line,
    )


def _caller_id_of(line: str) -> Optional[str]:
    cols = line.split("\t")
    if len(cols) < 8:
        return None
    info = _parse_info(cols[7])
    return info.get("VARID") or info.get("REPID") or None


def parse_expansionhunter_vcf(data: bytes, name: str = "<input>") -> ParsedInput:
    text = _read_text(data, name)
    out = ParsedInput(input_format="expansionhunter_vcf")
    lines = text.splitlines()
    if not lines or not lines[0].startswith("##fileformat=VCF"):
        raise RepeatInputError(f"{name}: first line is not ##fileformat=VCF...")
    saw_header = False
    for i, line in enumerate(lines, start=1):
        if line.startswith("##"):
            out.header_lines.append(line)
            continue
        if line.startswith("#CHROM"):
            cols = line.split("\t")
            if len(cols) != 10:
                raise RepeatInputError(
                    f"{name}: exactly one sample column required (ExpansionHunter writes one), found {max(len(cols) - 9, 0)}"
                )
            out.sample_name = cols[9]
            saw_header = True
            continue
        if not saw_header:
            raise RepeatInputError(f"{name}: data line {i} before the #CHROM header")
        if line.strip() == "":
            continue
        try:
            out.records.append(_vcf_record(i, line))
        except _RecordError as exc:
            out.invalid.append(InvalidRecord(i, str(exc), line, _caller_id_of(line)))
    if not saw_header:
        raise RepeatInputError(f"{name}: no #CHROM header line")
    return out


TSV_REQUIRED = ("locus_id", "allele1", "allele2", "ci1", "ci2")
TSV_OPTIONAL = ("coverage", "support1", "support2", "repeat_unit", "chrom", "start", "end")


def _tsv_record(line_no: int, line: str, cols: Sequence[str]) -> LocusRecord:
    vals = line.split("\t")
    if len(vals) != len(cols):
        raise _RecordError(f"expected_{len(cols)}_columns_got_{len(vals)}")
    row = dict(zip(cols, vals))
    locus_id = row["locus_id"].strip()
    if not locus_id:
        raise _RecordError("locus_id_empty")
    alleles: List[AlleleCall] = []
    for k in ("1", "2"):
        a, ci = row[f"allele{k}"].strip(), row[f"ci{k}"].strip()
        sup_raw = row.get(f"support{k}", "").strip()
        if a == "." and ci in (".", ""):
            if k == "1":
                raise _RecordError("allele1_missing")
            continue
        units = _int(a, f"allele{k}")
        lo, hi = _parse_ci(ci, f"ci{k}")
        support: Optional[str] = None
        if sup_raw not in ("", "."):
            if sup_raw.upper() not in SUPPORT_TYPES:
                raise _RecordError(f"support{k}_unknown")
            support = sup_raw.upper()
        alleles.append(AlleleCall(units, lo, hi, support))
    cov_s = row.get("coverage", "").strip()
    coverage: Optional[float] = None
    if cov_s not in ("", "."):
        if not re.fullmatch(r"\d+(\.\d+)?", cov_s):
            raise _RecordError("coverage_malformed")
        coverage = float(cov_s)
    ru_s = row.get("repeat_unit", "").strip().upper()
    if ru_s not in ("", ".") and not re.fullmatch(r"[ACGTN]+", ru_s):
        raise _RecordError("repeat_unit_not_a_nucleotide_sequence")
    start_s, end_s = row.get("start", "").strip(), row.get("end", "").strip()
    pos = _int(start_s, "start") if start_s not in ("", ".") else None
    end = _int(end_s, "end") if end_s not in ("", ".") else None
    chrom = row.get("chrom", "").strip() or None
    return LocusRecord(
        line_no,
        locus_id,
        None,
        locus_id,
        ru_s if ru_s not in ("", ".") else None,
        chrom if chrom != "." else None,
        pos,
        end,
        None,
        None,
        coverage,
        None,
        tuple(alleles),
        False,
        {},
        line,
    )


def parse_generic_tsv(data: bytes, name: str = "<input>") -> ParsedInput:
    text = _read_text(data, name)
    out = ParsedInput(input_format="generic_tsv")
    cols: Optional[List[str]] = None
    for i, line in enumerate(text.splitlines(), start=1):
        if line.startswith("#") or line.strip() == "":
            if line.startswith("#"):
                out.header_lines.append(line)
            continue
        if cols is None:
            cols = [c.strip() for c in line.split("\t")]
            missing = [c for c in TSV_REQUIRED if c not in cols]
            if missing:
                raise RepeatInputError(f"{name}: TSV header lacks required column(s) {missing}")
            unknown = [c for c in cols if c not in TSV_REQUIRED + TSV_OPTIONAL]
            if unknown or len(set(cols)) != len(cols):
                raise RepeatInputError(f"{name}: TSV header has unknown or duplicate column(s) {unknown}")
            continue
        try:
            out.records.append(_tsv_record(i, line, cols))
        except _RecordError as exc:
            first = line.split("\t")[0].strip() if cols and cols[0] == "locus_id" else None
            out.invalid.append(InvalidRecord(i, str(exc), line, first or None))
    if cols is None:
        raise RepeatInputError(f"{name}: no TSV header row")
    return out
