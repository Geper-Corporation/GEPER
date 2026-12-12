"""Pileup and counts-TSV parsing for the mitochondrial engine: every samtools mpileup token type, and every refusal.

Synthetic, hand-written inputs only (fixtures/engine_mitochondrial/mpileup_tokens.pileup); no patient data.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from engines.mitochondrial.pileup import PileupParseError, iter_counts_tsv, iter_mpileup, parse_bases  # noqa: E402
from engines.mitochondrial.reference import grch38_chrm, reference_from_fasta  # noqa: E402
from engines.mitochondrial.synthetic import SiteSpec, parse_rendered, render_line  # noqa: E402

FIX = Path(__file__).parent / "fixtures" / "engine_mitochondrial"
RCRS_FASTA = Path(__file__).resolve().parents[2] / "test_data" / "rcrs_raw.fasta"
REF = grch38_chrm()


def _counts(pc):
    return (
        {k: v for k, v in pc.fwd.items() if v},
        {k: v for k, v in pc.rev.items() if v},
    )


@pytest.fixture(scope="module")
def parsed():
    with open(FIX / "mpileup_tokens.pileup", encoding="ascii") as fh:
        return {pc.pos: pc for pc in iter_mpileup(fh, REF)}


class TestTokens:
    def test_zero_depth_line(self, parsed):
        assert parsed[1].depth == 0 and parsed[1].reported_depth == 0

    def test_matches_read_start_with_mapq_and_read_end(self, parsed):
        # '..,,^~.$,' : '^~' is a read start with mapping quality '~'; '$' a read end; 3 forward + 3 reverse matches
        assert _counts(parsed[2]) == ({"A": 3}, {"A": 3})

    def test_mismatches_upper_forward_lower_reverse(self, parsed):
        assert _counts(parsed[3]) == ({"T": 1, "C": 1, "G": 1}, {"C": 1, "G": 1})

    def test_insertions_and_deletions(self, parsed):
        pc = parsed[4]
        assert pc.indels == {("ins", "AG"): [1, 1], ("del", "T"): [1, 0]}
        # the indel sequence letters are NOT counted as base observations
        assert _counts(pc) == ({"C": 2}, {"C": 2})

    def test_deleted_base_placeholders(self, parsed):
        assert _counts(parsed[5]) == ({"T": 1, "DEL": 1}, {"T": 1, "DEL": 1})
        assert parsed[5].depth == 4

    def test_reference_skips_are_not_coverage(self, parsed):
        assert parsed[6].ref_skips == 2 and parsed[6].depth == 1

    def test_mapq_characters_that_look_like_tokens(self, parsed):
        # '^+' '^-' '^$' '^^' are read starts whose mapping-quality char is + - $ ^; none is an indel or read end
        assert parsed[7].indels == {}
        assert _counts(parsed[7]) == ({"G": 2}, {"G": 2})

    def test_n_bases_excluded_from_depth(self, parsed):
        assert parsed[8].fwd["N"] == 1 and parsed[8].rev["N"] == 1 and parsed[8].depth == 1

    def test_letter_equal_to_reference_is_a_match(self, parsed):
        assert _counts(parsed[9]) == ({"C": 1}, {"C": 1})


class TestRefusals:
    @pytest.mark.parametrize(
        "line, fragment",
        [
            ("chrM\t10\tA\t2\t.,\tI", "quality characters"),
            ("chrM\t10\tA\t2\t.Q\tII", "unknown base symbol"),
            ("chrM\t10\tA\t2\t.+3AG,\tII", "malformed indel"),
            ("chrM\t10\tA\t2\t.+0,\tII", "malformed indel"),
            ("chrM\t10\tA\t2\t.+2Ag,\tII", "mixes strands"),
            ("chrM\t10\tA\t1\t.^\tI", "read-start"),
            ("chrM\t10\tA\t1\t.", "6 tab-separated"),
            ("chr1\t10\tA\t1\t.\tI", "not the declared mitochondrial contig"),
            ("chrM\t16570\tA\t1\t.\tI", "outside chrM"),
            ("chrM\t0\tA\t1\t.\tI", "outside chrM"),
            ("chrM\tten\tA\t1\t.\tI", "not an integer"),
            ("chrM\t10\tR\t1\t.\tI", "not one of ACGTN"),
            ("chrM\t3107\tN\t1\t.\tI", "non-ACGT reference"),
        ],
    )
    def test_malformed_line_is_an_error(self, line, fragment):
        with pytest.raises(PileupParseError, match=fragment):
            list(iter_mpileup([line], REF))

    def test_positions_must_increase(self):
        with pytest.raises(PileupParseError, match="not after"):
            list(iter_mpileup(["chrM\t10\tA\t1\t.\tI", "chrM\t10\tA\t1\t.\tI"], REF))

    def test_reference_base_must_match_declared_fasta(self):
        ref = reference_from_fasta(RCRS_FASTA)
        assert ref.base_at(3243) == "A"
        with pytest.raises(PileupParseError, match="different reference"):
            list(iter_mpileup(["chrM\t3243\tG\t1\t.\tI"], ref))

    def test_multi_sample_mpileup_refused(self):
        with pytest.raises(PileupParseError, match="6 tab-separated"):
            list(iter_mpileup(["chrM\t10\tA\t1\t.\tI\t1\t,\tI"], REF))


class TestCountsTsv:
    HEADER = "pos\tref\tA_fwd\tA_rev\tC_fwd\tC_rev\tG_fwd\tG_rev\tT_fwd\tT_rev"

    def test_parses_counts(self):
        rows = list(iter_counts_tsv(["# synthetic", self.HEADER, "3243\tA\t350\t350\t0\t0\t150\t150\t0\t0"], REF))
        assert rows[0].fwd["G"] == 150 and rows[0].rev["A"] == 350 and rows[0].depth == 1000

    def test_optional_deletion_columns(self):
        rows = list(iter_counts_tsv([self.HEADER + "\tDEL_fwd\tDEL_rev", "5\tT\t0\t0\t0\t0\t0\t0\t5\t5\t1\t2"], REF))
        assert rows[0].fwd["DEL"] == 1 and rows[0].rev["DEL"] == 2 and rows[0].depth == 13

    @pytest.mark.parametrize(
        "lines, fragment",
        [
            (["pos\tref\tA\tC"], "header"),
            ([], "no header"),
            ([HEADER, "1\tG\t1\t1\t1\t1\t1\t1\t1"], "expected 10 columns"),
            ([HEADER, "1\tG\t1\t1\t1\t1\t1\t1\t1\t-1"], "negative"),
            ([HEADER, "1\tG\t1\t1\t1\t1\t1\t1\t1\tx"], "non-integer"),
            ([HEADER, "20000\tG\t1\t1\t1\t1\t1\t1\t1\t1"], "outside chrM"),
            ([HEADER, "2\tG\t1\t1\t1\t1\t1\t1\t1\t1", "1\tG\t1\t1\t1\t1\t1\t1\t1\t1"], "not after"),
        ],
    )
    def test_refusals(self, lines, fragment):
        with pytest.raises(PileupParseError, match=fragment):
            list(iter_counts_tsv(lines, REF))


def test_synthetic_renderer_round_trips_through_the_real_parser():
    site = SiteSpec(
        alleles={"A": (40, 38), "G": (11, 9)}, deleted=(1, 1), indels={("ins", "CC"): (3, 2), ("del", "T"): (1, 0)}
    )
    line = render_line("chrM", 3243, "A", site)
    pc = parse_rendered(line)
    assert (pc.fwd["A"], pc.rev["A"], pc.fwd["G"], pc.rev["G"]) == (40, 38, 11, 9)
    assert (pc.fwd["DEL"], pc.rev["DEL"]) == (1, 1)
    assert pc.indels == {("ins", "CC"): [3, 2], ("del", "T"): [1, 0]}
    assert "^]" in line and "$" in line


def test_parse_bases_directly():
    pc = parse_bases(10, "a", ".,^]ACt$+2AG-1c*#><a", "I" * 10)
    assert pc.ref == "A" and pc.depth == 8 and pc.ref_skips == 2
