"""Audit 2026-12-17, Step 3: VCF input handling (geper/pipeline/vcf_parser.py).

  V1  robustness: any corruption of a valid VCF (truncation at any byte, a deleted or duplicated character, a mangled
      line) either parses or raises VCFParsingError. Never another exception type, which callers would treat as an
      engine fault rather than bad input;
  V2  accounting: every ALT allele of every record is accounted for exactly once, as analysed, skipped (with a reason),
      not carried by the sample's GT, or not assessed (no-call / failed FILTER). Nothing disappears silently;
  V3  multi-allelic splitting reads FORMAT/AD at the ALT's ORIGINAL index, even when an earlier ALT is skipped;
  V4  a FOUND allele fraction is a finite number in [0, 1];
  V5  empty, header-only, truncated-gzip and missing-column files fail (or succeed) in the documented way;
  V6  determinism: two parses of the same file give identical records.
All files are synthetic and written to pytest's tmp_path.
"""

from __future__ import annotations

import gzip
import math

import pytest
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

from pipeline.vcf_parser import VCFParser, VCFParsingError

HEADER = (
    "##fileformat=VCFv4.2\n"
    "##contig=<ID=chr1,length=248956422>\n"
    '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
    '##FORMAT=<ID=AD,Number=R,Type=Integer,Description="Allelic depths">\n'
    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tSAMPLE1\n"
)

ALLELES = st.sampled_from(["A", "C", "G", "T", "AC", "GTT", "<DEL>", "*", "N", "R", "G]1:100]", "."])


def _write(tmp_path, text: str, name: str = "in.vcf") -> str:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return str(path)


@st.composite
def records(draw):
    n_alt = draw(st.integers(1, 3))
    alts = [draw(ALLELES) for _ in range(n_alt)]
    pos = draw(st.integers(-1, 10_000))
    gt = draw(st.sampled_from(["0/1", "1/1", "0/0", "1/2", "./.", "0/.", "1", "2/3", "0|1"]))
    ad = ",".join(str(draw(st.integers(0, 60))) for _ in range(n_alt + 1))
    filt = draw(st.sampled_from(["PASS", ".", "LowQual"]))
    return f"chr1\t{pos}\t.\tA\t{','.join(alts)}\t50\t{filt}\t.\tGT:AD\t{gt}:{ad}\n", n_alt, pos


def _parse_all(path: str):
    parser = VCFParser(path)
    return parser, list(parser.iter_variants())


@settings(suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(st.lists(records(), min_size=1, max_size=25))
def test_V2_every_alt_allele_is_accounted_for_exactly_once(tmp_path, recs):
    path = _write(tmp_path, HEADER + "".join(r[0] for r in recs))
    parser, variants = _parse_all(path)
    invalid_pos_records = sum(1 for _, _, pos in recs if pos < 1)
    assessed_alts = sum(n for _, n, pos in recs if pos >= 1) - 0
    skipped = sum(v for k, v in parser.skip_counts.items() if k != "invalid_position")
    assert parser.skip_counts.get("invalid_position", 0) == invalid_pos_records
    # Records that reached the not-assessed rule were removed whole; their ALTs are not in the per-ALT ledger.
    not_assessed_alts = sum(
        n for (line, n, pos) in recs if pos >= 1 and (("./." in line) or ("0/." in line) or ("LowQual" in line))
    )
    assert parser.not_assessed_total == sum(
        1 for (line, n, pos) in recs if pos >= 1 and (("./." in line) or ("0/." in line) or ("LowQual" in line))
    )
    assert len(variants) + skipped + parser.not_carried_count == assessed_alts - not_assessed_alts


@settings(suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(st.lists(records(), min_size=1, max_size=10), st.data())
def test_V1_any_corruption_parses_or_raises_vcfparsingerror(tmp_path, recs, data):
    text = HEADER + "".join(r[0] for r in recs)
    op = data.draw(st.sampled_from(["truncate", "delete", "duplicate", "tab_to_space", "insert_junk"]))
    i = data.draw(st.integers(0, len(text) - 1))
    if op == "truncate":
        text = text[:i]
    elif op == "delete":
        text = text[:i] + text[i + 1 :]
    elif op == "duplicate":
        text = text[:i] + text[i] + text[i:]
    elif op == "tab_to_space":
        text = text.replace("\t", " ", data.draw(st.integers(1, 5)))
    else:
        text = text[:i] + data.draw(st.sampled_from(["\t", ",", ":", "=", ";", "\x00", "é", "-"])) + text[i:]
    path = _write(tmp_path, text)
    try:
        _parse_all(path)
    except VCFParsingError:
        pass


@settings(suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(st.binary(min_size=1, max_size=4000))
def test_V1_truncated_or_corrupt_gzip_raises_vcfparsingerror(tmp_path, junk):
    good = gzip.compress((HEADER + "chr1\t10\t.\tA\tG\t50\tPASS\t.\tGT:AD\t0/1:10,10\n" * 50).encode())
    cut = good[: max(1, len(good) // 2)]
    for name, payload in (("cut.vcf.gz", cut), ("junk.vcf.gz", junk)):
        path = tmp_path / name
        path.write_bytes(payload)
        try:
            _parse_all(str(path))
        except VCFParsingError:
            pass


def test_V3_multiallelic_ad_is_indexed_by_original_alt_position(tmp_path):
    # ALT1 is symbolic (skipped). ALT2 must read AD[2]=30, not AD[1]=5.
    path = _write(tmp_path, HEADER + "chr1\t100\t.\tA\t<DEL>,G\t50\tPASS\t.\tGT:AD\t1/2:15,5,30\n")
    _, variants = _parse_all(path)
    assert [v.alt for v in variants] == ["G"]
    vaf = variants[0].allele_fractions["SAMPLE1"]
    assert (vaf["alt_depth"], vaf["depth"]) == (30, 50)


@pytest.mark.xfail(strict=True, reason="QA-F06: negative AD / out-of-range or non-finite AF reported as a FOUND VAF")
@settings(suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(st.lists(st.integers(-5, 50), min_size=2, max_size=4), st.sampled_from(["AD", "AF"]), st.data())
def test_V4_found_allele_fraction_is_a_number_in_0_1(tmp_path, depths, key, data):
    n_alt = len(depths) - 1
    alts = ",".join(["C", "G", "T"][:n_alt])
    if key == "AD":
        value = ",".join(map(str, depths))
    else:
        value = ",".join(
            data.draw(st.sampled_from(["0.5", "1.7", "-0.2", "nan", "inf", "0", "1"])) for _ in range(n_alt)
        )
    gt = "/".join(str(i) for i in range(1, min(n_alt, 2) + 1)) if n_alt > 1 else "0/1"
    path = _write(tmp_path, HEADER + f"chr1\t100\t.\tA\t{alts}\t50\tPASS\t.\tGT:{key}\t{gt}:{value}\n")
    _, variants = _parse_all(path)
    for v in variants:
        state = v.allele_fractions["SAMPLE1"]
        if state["status"] == "found":
            assert state["value"] is not None and math.isfinite(state["value"]), state
            assert 0.0 <= state["value"] <= 1.0, state


def test_V5_empty_file_raises(tmp_path):
    with pytest.raises(VCFParsingError):
        _parse_all(_write(tmp_path, ""))


def test_V5_header_only_file_yields_nothing(tmp_path):
    _, variants = _parse_all(_write(tmp_path, HEADER))
    assert variants == []


def test_V5_data_line_with_missing_columns_raises(tmp_path):
    with pytest.raises(VCFParsingError):
        _parse_all(_write(tmp_path, HEADER + "chr1\t100\t.\tA\tG\n"))


def test_V5_data_before_header_raises(tmp_path):
    with pytest.raises(VCFParsingError):
        _parse_all(_write(tmp_path, "chr1\t100\t.\tA\tG\t50\tPASS\t.\n"))


def test_V5_non_integer_pos_raises(tmp_path):
    with pytest.raises(VCFParsingError):
        _parse_all(_write(tmp_path, HEADER + "chr1\t1e3\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\n"))


def test_V5_crlf_line_endings_parse_like_lf(tmp_path):
    body = "chr1\t100\t.\tA\tG\t50\tPASS\t.\tGT:AD\t0/1:10,12\n"
    lf = _parse_all(_write(tmp_path, HEADER + body, "lf.vcf"))[1]
    path = tmp_path / "crlf.vcf"
    path.write_bytes((HEADER + body).replace("\n", "\r\n").encode())
    crlf = _parse_all(str(path))[1]
    assert [v.to_dict() for v in crlf] == [v.to_dict() for v in lf]


@settings(suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(st.lists(records(), min_size=1, max_size=15))
def test_V6_deterministic(tmp_path, recs):
    path = _write(tmp_path, HEADER + "".join(r[0] for r in recs))
    first = [v.to_dict() for v in _parse_all(path)[1]]
    second = [v.to_dict() for v in _parse_all(path)[1]]
    assume(True)
    assert first == second
