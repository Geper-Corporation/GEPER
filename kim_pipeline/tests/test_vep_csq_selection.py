"""
Which VEP CSQ entry GEPER reports (pipeline/vep/csq.py), from the 2026-12-17 QA audit (QA_REPORT.md):

  QA-F11  the MANE Select transcript is reported, else the canonical one, else the most severe; the most severe stays available.
  QA-F19  a multi-allelic record's ALT is described by its own CSQ entries only (VEP's `Allele` field).
  QA-F21  every consequence term current VEP emits is ranked, in Ensembl's order.
"""

from __future__ import annotations

from pipeline.annotation.stage import (
    _extract_csq_consequence,
    _extract_csq_hgvs,
    _extract_csq_most_severe_consequence,
)
from pipeline.vep import csq
from pipeline.vep.stage import VEPAnnotationStage

FIELDS = [
    "Allele",
    "Consequence",
    "SYMBOL",
    "Feature",
    "HGVSc",
    "HGVSp",
    "CANONICAL",
    "MANE_SELECT",
    "CADD_PHRED",
]


def _entry(allele, consequence, feature, hgvsc, canonical="", mane="", cadd=""):
    return "|".join([allele, consequence, "GENE", feature, hgvsc, "", canonical, mane, cadd])


def _info(*entries):
    return "DP=30;CSQ=" + ",".join(entries)


# A variant that is missense on an alternative transcript and intronic on MANE Select (the shape the audit found on HG002).
MANE_INTRONIC = _info(
    _entry("T", "missense_variant", "ENST_ALT", "ENST_ALT:c.10C>T"),
    _entry(
        "T",
        "intron_variant",
        "ENST_MANE",
        "ENST_MANE:c.100+5C>T",
        canonical="YES",
        mane="NM_000001.1",
    ),
)


def test_mane_select_is_reported_and_the_most_severe_is_kept_apart():
    assert _extract_csq_hgvs(MANE_INTRONIC, FIELDS)[0] == "ENST_MANE:c.100+5C>T"
    assert _extract_csq_consequence(MANE_INTRONIC, FIELDS) == "intron_variant"
    assert _extract_csq_most_severe_consequence(MANE_INTRONIC, FIELDS) == "missense_variant"


def test_canonical_is_reported_when_there_is_no_mane_select():
    info = _info(
        _entry("T", "stop_gained", "ENST_A", "ENST_A:c.1C>T"),
        _entry("T", "synonymous_variant", "ENST_C", "ENST_C:c.3C>T", canonical="YES"),
    )
    entry, basis = csq.reported(csq.parse_entries(info, FIELDS))
    assert (entry["Feature"], basis) == ("ENST_C", csq.BASIS_CANONICAL)


def test_most_severe_is_reported_when_there_is_neither():
    info = _info(
        _entry("T", "intron_variant", "ENST_A", "a"), _entry("T", "missense_variant", "ENST_B", "b")
    )
    entry, basis = csq.reported(csq.parse_entries(info, FIELDS))
    assert (entry["Feature"], basis) == ("ENST_B", csq.BASIS_MOST_SEVERE)


def test_vep_allele_follows_vep_trimming():
    assert csq.vep_allele("A", ["T"], "T") == "T"
    assert csq.vep_allele("GAT", ["G"], "G") == "-"  # deletion: anchor dropped, empty becomes "-"
    assert csq.vep_allele("G", ["GAC"], "GAC") == "AC"  # insertion
    assert (
        csq.vep_allele("A", ["C", "AT"], "AT") == "AT"
    )  # C does not share the anchor, so nothing is trimmed
    assert csq.vep_allele("AC", ["AT", "GC"], "AT") == "AT"  # same lengths: never trimmed


def test_a_multi_allelic_alt_is_described_by_its_own_entries_only():
    info = _info(
        _entry("C", "synonymous_variant", "ENST_A", "ENST_A:c.3A>C", mane="NM_1"),
        _entry("G", "stop_gained", "ENST_A", "ENST_A:c.3A>G", mane="NM_1"),
    )
    assert _extract_csq_hgvs(info, FIELDS, "A", ["C", "G"], "C")[0] == "ENST_A:c.3A>C"
    assert (
        _extract_csq_most_severe_consequence(info, FIELDS, "A", ["C", "G"], "C")
        == "synonymous_variant"
    )
    assert _extract_csq_hgvs(info, FIELDS, "A", ["C", "G"], "G")[0] == "ENST_A:c.3A>G"


def test_entries_without_an_allele_field_are_never_borrowed_across_alleles():
    entries = [{"Consequence": "stop_gained", "Feature": "X"}]
    assert (
        csq.entries_for_allele(entries, "A", ["C"], "C") == entries
    )  # single ALT: they can only be about it
    assert csq.entries_for_allele(entries, "A", ["C", "G"], "C") == []


def test_current_vep_terms_are_ranked_in_ensembl_order():
    for term in (
        "splice_polypyrimidine_tract_variant",
        "splice_donor_5th_base_variant",
        "splice_donor_region_variant",
        "coding_transcript_variant",
        "sequence_variant",
    ):
        assert term in csq.SEVERITY_RANK, term
    rank = csq.SEVERITY_RANK
    assert (
        rank["splice_polypyrimidine_tract_variant"]
        < rank["intron_variant"]
        < rank["intergenic_variant"]
    )
    assert (
        rank["splice_donor_5th_base_variant"]
        < rank["splice_region_variant"]
        < rank["splice_donor_region_variant"]
    )
    assert len(set(csq.SEVERITY_ORDER)) == len(csq.SEVERITY_ORDER)


def test_the_vep_stage_reports_mane_select_and_records_why(tmp_path):
    vcf = tmp_path / "annotated.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n"
        f'##INFO=<ID=CSQ,Number=.,Type=String,Description="Consequence annotations from Ensembl VEP. Format: {"|".join(FIELDS)}">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        f"chr1\t100\t.\tC\tT\t50\tPASS\t{MANE_INTRONIC}\n",
        encoding="utf-8",
    )
    (ann,) = VEPAnnotationStage({})._parse_vep_vcf(str(vcf))
    assert (ann.transcript_id, ann.hgvs_c, ann.consequence) == (
        "ENST_MANE",
        "ENST_MANE:c.100+5C>T",
        "intron_variant",
    )
    assert ann.transcript_basis == csq.BASIS_MANE_SELECT
    assert (ann.most_severe_consequence, ann.most_severe_transcript_id) == (
        "missense_variant",
        "ENST_ALT",
    )
