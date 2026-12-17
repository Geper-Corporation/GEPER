"""Audit 2026-12-17, Step 3: HGVS generation (geper/pipeline/hgvs_utils.py) as the orchestrator uses it: normalize the
VCF record first (variant_normalization.normalize_variant), then describe it.

  H1  every g. description GEPER writes means the same sequence change as the VCF record (checked by applying the HGVS
      description independently, qa/property/_genomics.py::apply_hgvs_g);
  H2  every g. string parses with biocommons/hgvs, and its edit type agrees with GEPER's own text;
  H3  HGVS 3' rule and dup-over-ins (HGVS nomenclature, varnomen.hgvs.org): an indel in a repeat is described at its most
      3' position, an insertion copying the adjacent 5' bases is a dup. The expectation comes from
      _genomics.hgvs_g_expected and, where available, from biocommons/hgvs's own 3' normalizer;
  H4  mitochondrial variants use the m. prefix (HGVS: "m." for the mitochondrial genome);
  H5  c. notation on a MINUS-strand transcript describes a deletion as del and an insertion as ins/dup, as on the plus
      strand;
  H6  coordinates: a substitution at VCF POS p is g.p, a deletion's first deleted base is the base AFTER the anchor.

Tests marked xfail(strict=True) document a confirmed defect (QA_REPORT.md finding ID in the reason). strict=True means a
fix makes the test XPASS and fail, so the marker has to be removed together with the fix.
"""

from __future__ import annotations

import re

import pytest
from hypothesis import assume, given
from hypothesis import strategies as st

from _genomics import BASES, apply_hgvs_g, hgvs_g_expected, revcomp
from pipeline.hgvs_utils import is_mitochondrial_chrom, to_hgvs_c, to_hgvs_g
from pipeline.pvs1.models import ExonSpan, TranscriptContext
from pipeline.variant_normalization import normalize_variant
from test_prop_normalization import indel_cases

try:
    import hgvs.parser

    _PARSER = hgvs.parser.Parser()
except Exception:  # pragma: no cover - reported as a skip
    _PARSER = None

ACC = "NC_000001.11"  # what to_hgvs_g maps chromosome "1" to on GRCh38


def _normalized_g(ref_seq: str, pos: int, ref: str, alt: str) -> str:
    n = normalize_variant("1", pos, ref, alt, fetch_sequence=lambda c, s, e: ref_seq[s - 1 : e])
    out = to_hgvs_g("1", n.pos, n.ref, n.alt, assembly="GRCh38")
    assert out is not None and out.startswith(ACC + ":g.")
    return out.split(":g.", 1)[1]


@given(indel_cases())
def test_H1_g_description_is_the_same_sequence_change(case):
    ref_seq, haplotype, _leftmost, record = case
    assert apply_hgvs_g(ref_seq, _normalized_g(ref_seq, *record)) == haplotype


@pytest.mark.skipif(_PARSER is None, reason="biocommons hgvs is not installed")
@given(indel_cases())
def test_H2_biocommons_hgvs_parses_every_g_string_with_the_same_edit_type(case):
    ref_seq, _h, _l, record = case
    desc = _normalized_g(ref_seq, *record)
    var = _PARSER.parse_hgvs_variant(f"{ACC}:g.{desc}")
    edit_type = type(var.posedit.edit).__name__  # NARefAlt (sub/del/delins/ins) or Dup
    assert (edit_type == "Dup") == desc.endswith("dup")
    assert var.posedit.pos.start.base == int(re.match(r"\d+", desc).group())
    assert str(var) == f"{ACC}:g.{desc}", "biocommons/hgvs re-formats the string differently"


@pytest.mark.xfail(
    strict=True,
    reason="QA-F04: indels are described at the VCF left-aligned (5') position and insertions of a repeat unit as ins, "
    "not at the HGVS 3' position / as dup",
)
@given(indel_cases())
def test_H3_indel_description_follows_hgvs_3prime_rule_and_dup(case):
    ref_seq, haplotype, leftmost, record = case
    kind = "del" if len(haplotype) < len(ref_seq) else "ins"
    size = abs(len(ref_seq) - len(haplotype))
    assert _normalized_g(ref_seq, *record) == hgvs_g_expected(ref_seq, haplotype, kind, size)


def test_H3_concrete_example_deletion_in_a_dinucleotide_repeat():
    """A worked example for the report: deleting one CA unit from ...G CACACA T... A VCF caller emits POS=1 'GCA'>'G'
    (left-aligned). HGVS describes the most 3' copy: g.6_7del. GEPER writes g.2_3del. Both mean the same haplotype."""
    ref_seq = "GCACACAT"
    assert _normalized_g(ref_seq, 1, "GCA", "G") == "2_3del"
    assert hgvs_g_expected(ref_seq, apply_hgvs_g(ref_seq, "2_3del"), "del", 2) == "6_7del"


def test_H3_concrete_example_insertion_that_is_a_duplication():
    """Inserting one extra CA into ...G CACA T...: HGVS says g.4_5dup (the 3'-most CA, duplicated). GEPER writes an
    insertion at the left end."""
    ref_seq = "GCACAT"
    assert _normalized_g(ref_seq, 1, "G", "GCA") == "1_2insCA"
    assert hgvs_g_expected(ref_seq, "GCACACAT", "ins", 2) == "4_5dup"


@pytest.mark.xfail(strict=True, reason="QA-F07: mitochondrial variants are written as NC_012920.1:g., HGVS requires m.")
@pytest.mark.parametrize("chrom", ["MT", "chrM", "M"])
def test_H4_mitochondrial_variants_use_m_prefix(chrom):
    assert is_mitochondrial_chrom(chrom)
    assert to_hgvs_g(chrom, 8993, "T", "G", assembly="GRCh38") == "NC_012920.1:m.8993T>G"


@given(st.integers(1, 10**8), st.sampled_from(BASES), st.sampled_from(BASES))
def test_H6_substitution_position_is_the_vcf_position(pos, ref, alt):
    assume(ref != alt)
    assert to_hgvs_g("17", pos, ref, alt, assembly="GRCh38") == f"NC_000017.11:g.{pos}{ref}>{alt}"


@given(st.integers(2, 10**8), st.integers(1, 20))
def test_H6_deletion_starts_after_the_anchor_base(pos, k):
    ref = "A" + "C" * k
    out = to_hgvs_g("17", pos, ref, "A", assembly="GRCh38")
    expected = f"{pos + 1}del" if k == 1 else f"{pos + 1}_{pos + k}del"
    assert out == f"NC_000017.11:g.{expected}"


# ---- H5: c. on a minus-strand transcript -------------------------------------------------------------------------


def _single_exon_transcript(strand: int, start: int = 1001, end: int = 1300) -> TranscriptContext:
    return TranscriptContext(
        transcript_id="NM_000000.1",
        chrom="1",
        strand=strand,
        exons=[ExonSpan(start=start, end=end, rank=1)],
        cds_genomic_start=start,
        cds_genomic_end=end,
    )


def test_H5_plus_strand_deletion_is_del():
    tx = _single_exon_transcript(+1)
    # genomic 1100 is c.100; VCF 1100 GAT>G deletes c.101_102.
    assert to_hgvs_c(tx, 1100, "GAT", "G") == "NM_000000.1:c.101_102del"


@pytest.mark.xfail(strict=True, reason="QA-F03: minus-strand deletions are written as delins")
def test_H5_minus_strand_deletion_is_del():
    tx = _single_exon_transcript(-1)
    # Minus strand: genomic 1300 is c.1, so genomic g is c.(1301-g). VCF 1100 GAT>G deletes genomic 1101-1102,
    # i.e. c.200 and c.199 -> c.199_200del (the bases deleted, read on the coding strand, are revcomp('AT') = 'AT').
    assert to_hgvs_c(tx, 1100, "GAT", "G") == "NM_000000.1:c.199_200del"


@pytest.mark.xfail(strict=True, reason="QA-F03: minus-strand insertions are written as delins")
def test_H5_minus_strand_insertion_is_ins():
    tx = _single_exon_transcript(-1)
    # Insertion of 'AC' between genomic 1100 and 1101 = between c.200 and c.201 on the coding strand, inserting
    # revcomp('AC') = 'GT'.
    assert to_hgvs_c(tx, 1100, "G", "GAC") == "NM_000000.1:c.200_201insGT"


@given(st.integers(1010, 1280), st.integers(1, 5), st.data())
def test_H5_minus_strand_c_description_is_at_least_sequence_equivalent(gpos, k, data):
    """Whatever form GEPER writes on the minus strand, it must still describe the right bases. Build the coding-strand
    sequence of a synthetic single-exon transcript, apply the VCF deletion on the genome, and compare with the c.
    description applied to the coding sequence."""
    genome = "".join(data.draw(st.lists(st.sampled_from(BASES), min_size=1400, max_size=1400)))
    tx = _single_exon_transcript(-1)
    ref, alt = genome[gpos - 1 : gpos + k], genome[gpos - 1]
    out = to_hgvs_c(tx, gpos, ref, alt)
    assert out is not None
    desc = out.split(":c.", 1)[1]
    coding = revcomp(genome[1000:1300])  # c.1..c.300
    mutated_genome = genome[: gpos - 1] + alt + genome[gpos - 1 + len(ref) :]
    expected_coding = revcomp(mutated_genome[1000 : 1300 - k])
    assert apply_hgvs_g(coding, desc) == expected_coding
