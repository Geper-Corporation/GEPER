"""Repeat-expansion engine: ExpansionHunter VCF and generic TSV parsers. Every input here is SYNTHETIC."""

from __future__ import annotations

import gzip
import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

from engines.repeat_expansion.parsers import RepeatInputError, parse_expansionhunter_vcf, parse_generic_tsv

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "engine_repeat_expansion"


def _builder() -> ModuleType:
    spec = importlib.util.spec_from_file_location("repeat_synthetic_vcf", FIXTURES / "synthetic_vcf.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


B = _builder()

EH_LINE = (
    "synthetic_contig_1\t1000\t.\tC\t<STR40>\t.\tPASS\tEND=1057;REF=19;RL=57;RU=CAG;VARID=HTT;REPID=HTT\t"
    "GT:SO:REPCN:REPCI:ADSP:ADFL:ADIR:LC\t0/1:SPANNING/INREPEAT:19/40:19-19/38-43:12/0:4/2:0/9:31.25"
)


def _vcf(*records: str) -> bytes:
    return B.vcf(list(records)).encode()


def test_every_expansionhunter_field_is_read() -> None:
    p = parse_expansionhunter_vcf(_vcf(EH_LINE))
    assert p.invalid == []
    (r,) = p.records
    assert (r.chrom, r.pos, r.end) == ("synthetic_contig_1", 1000, 1057)
    assert r.reference_units == 19 and r.reference_length_bp == 57
    assert r.repeat_unit == "CAG" and r.varid == "HTT" and r.repid == "HTT" and r.caller_locus_id == "HTT"
    assert r.genotype == "0/1"
    assert r.coverage == 31.25
    assert r.read_counts == {"ADSP": "12/0", "ADFL": "4/2", "ADIR": "0/9"}
    a0, a1 = r.alleles
    assert (a0.repeat_units, a0.ci_low, a0.ci_high, a0.support, a0.gt_index) == (19, 19, 19, "SPANNING", 0)
    assert (a1.repeat_units, a1.ci_low, a1.ci_high, a1.support, a1.gt_index) == (40, 38, 43, "INREPEAT", 1)
    assert r.raw == EH_LINE
    assert p.sample_name == "SYNTHETIC_SAMPLE"


def test_varid_absent_falls_back_to_repid() -> None:
    line = EH_LINE.replace("VARID=HTT;", "")
    (r,) = parse_expansionhunter_vcf(_vcf(line)).records
    assert r.varid is None and r.caller_locus_id == "HTT"


def test_varid_preferred_over_repid_for_adjacent_variants() -> None:
    line = EH_LINE.replace("VARID=HTT", "VARID=HTT_CCG")
    (r,) = parse_expansionhunter_vcf(_vcf(line)).records
    assert r.caller_locus_id == "HTT_CCG" and r.repid == "HTT"


def test_single_allele_genotype_is_read_as_one_allele() -> None:
    line = B.record("FMR1", [B.S(29)])
    (r,) = parse_expansionhunter_vcf(_vcf(line)).records
    assert len(r.alleles) == 1 and r.genotype == "1"


def test_no_call_is_not_an_error_and_not_a_genotype() -> None:
    line = EH_LINE.split("\t")
    line[4] = "."
    line[9] = "./.:.:.:.:.:.:.:3.10"
    (r,) = parse_expansionhunter_vcf(_vcf("\t".join(line))).records
    assert r.no_call and r.alleles == () and r.coverage == 3.1


@pytest.mark.parametrize(
    "mutate,reason",
    [
        (lambda c: c.__setitem__(9, c[9].replace("19/40", "19/abc")), "FORMAT_REPCN_not_a_non_negative_integer"),
        (lambda c: c.__setitem__(9, c[9].replace("38-43", "43-38")), "FORMAT_REPCI_low_above_high"),
        (lambda c: c.__setitem__(9, c[9].replace("38-43", "38_43")), "FORMAT_REPCI_malformed"),
        (lambda c: c.__setitem__(9, c[9].replace("INREPEAT", "SOMETIMES")), "FORMAT_SO_unknown_support_type"),
        (lambda c: c.__setitem__(9, c[9].replace("19/40", "19")), "FORMAT_per_allele_field_count_mismatch"),
        (lambda c: c.__setitem__(9, c[9].replace("19/40", "19/41")), "FORMAT_REPCN_contradicts_GT_allele"),
        (lambda c: c.__setitem__(9, c[9].replace("0/1:", "0/2:")), "FORMAT_GT_index_beyond_ALT"),
        (lambda c: c.__setitem__(9, c[9].replace(":31.25", ":lots")), "FORMAT_LC_malformed"),
        (lambda c: c.__setitem__(9, c[9].replace(":31.25", ":.")), "FORMAT_LC_missing"),
        (lambda c: c.__setitem__(9, c[9].replace("0/9", "0/x")), "FORMAT_ADIR_malformed"),
        (lambda c: c.__setitem__(7, c[7].replace("END=1057;", "")), "INFO_END_missing"),
        (lambda c: c.__setitem__(7, c[7].replace("END=1057", "END=999")), "INFO_END_before_POS"),
        (lambda c: c.__setitem__(7, c[7].replace("REF=19;", "")), "INFO_REF_missing"),
        (lambda c: c.__setitem__(7, c[7].replace("RU=CAG", "RU=C4G")), "INFO_RU_not_a_nucleotide_sequence"),
        (lambda c: c.__setitem__(7, c[7].replace(";REPID=HTT", "")), "INFO_REPID_missing"),
        (lambda c: c.__setitem__(4, "<DEL>"), "ALT_not_STRn"),
        (lambda c: c.__setitem__(1, "x"), "POS_not_a_non_negative_integer"),
        (lambda c: c.pop(), "expected_10_columns_got_9"),
    ],
)
def test_malformed_record_is_invalid_with_reason_and_raw_text_kept(mutate, reason) -> None:  # type: ignore[no-untyped-def]
    cols = EH_LINE.split("\t")
    mutate(cols)
    bad = "\t".join(cols)
    p = parse_expansionhunter_vcf(_vcf(bad, B.record("FXN", [B.S(8), B.S(9)])))
    assert len(p.records) == 1 and len(p.invalid) == 1
    assert p.invalid[0].reason == reason
    assert p.invalid[0].raw == bad


def test_whole_file_problems_raise() -> None:
    with pytest.raises(RepeatInputError, match="fileformat"):
        parse_expansionhunter_vcf(b"#CHROM\tPOS\n")
    with pytest.raises(RepeatInputError, match="no #CHROM"):
        parse_expansionhunter_vcf(b"##fileformat=VCFv4.1\n")
    two = B.vcf([]).replace("SYNTHETIC_SAMPLE", "S_A\tS_B").encode()
    with pytest.raises(RepeatInputError, match="exactly one sample"):
        parse_expansionhunter_vcf(two)
    with pytest.raises(RepeatInputError, match="UTF-8"):
        parse_expansionhunter_vcf(b"##fileformat=VCFv4.1\n\xff\xfe")


def test_gzip_input_is_read() -> None:
    p = parse_expansionhunter_vcf(gzip.compress(_vcf(EH_LINE)))
    assert len(p.records) == 1


# ── generic TSV ────────────────────────────────────────────────────────────────────────────────────────────────────────

TSV = (
    "# SYNTHETIC generic repeat TSV (e.g. converted from GangSTR/TRGT); no patient data\n"
    "locus_id\tallele1\tallele2\tci1\tci2\tcoverage\tsupport1\tsupport2\trepeat_unit\n"
    "HTT\t17\t42\t17-17\t41-43\t35.5\tSPANNING\tSPANNING\tCAG\n"
    "FMR1\t30\t.\t29-31\t.\t22\t.\t.\tCGG\n"
)


def test_generic_tsv_rows_are_read() -> None:
    p = parse_generic_tsv(TSV.encode())
    assert p.invalid == []
    htt, fmr1 = p.records
    assert htt.caller_locus_id == "HTT" and htt.coverage == 35.5 and htt.repeat_unit == "CAG"
    assert [(a.repeat_units, a.ci_low, a.ci_high, a.support) for a in htt.alleles] == [
        (17, 17, 17, "SPANNING"),
        (42, 41, 43, "SPANNING"),
    ]
    assert len(fmr1.alleles) == 1 and fmr1.alleles[0].support is None


def test_generic_tsv_minimal_columns() -> None:
    p = parse_generic_tsv(b"locus_id\tallele1\tallele2\tci1\tci2\nDMPK\t5\t12\t5-5\t11-13\n")
    (r,) = p.records
    assert r.coverage is None and r.repeat_unit is None


@pytest.mark.parametrize(
    "row,reason",
    [
        ("HTT\tx\t42\t17-17\t41-43", "allele1_not_a_non_negative_integer"),
        ("HTT\t17\t42\t17-17\t43-41", "ci2_low_above_high"),
        ("HTT\t17\t42\t17-17", "expected_5_columns_got_4"),
        ("HTT\t.\t.\t.\t.", "allele1_missing"),
        ("\t17\t42\t17-17\t41-43", "locus_id_empty"),
    ],
)
def test_generic_tsv_malformed_rows_are_invalid(row: str, reason: str) -> None:
    p = parse_generic_tsv(f"locus_id\tallele1\tallele2\tci1\tci2\n{row}\n".encode())
    assert [i.reason for i in p.invalid] == [reason]


def test_generic_tsv_header_problems_raise() -> None:
    with pytest.raises(RepeatInputError, match="required column"):
        parse_generic_tsv(b"locus\tallele1\n")
    with pytest.raises(RepeatInputError, match="unknown"):
        parse_generic_tsv(b"locus_id\tallele1\tallele2\tci1\tci2\tmood\n")
    with pytest.raises(RepeatInputError, match="no TSV header"):
        parse_generic_tsv(b"# only a comment\n")
