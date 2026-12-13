"""
QA round 5: the small-variant parser must not turn an ALT allele the sample does not carry into a variant.

Before this check the parser ignored FORMAT/GT, so the second ALT of a `0/1` multi-allelic record, or every ALT of a
`0/0` row, was classified and could be reported as a pathogenic finding for a patient who does not carry it. A
genotype that does not settle the question (no GT, a malformed record, several samples) keeps every ALT. A single-sample
no-call (`./.`, `./1`) is now "not assessed" and never a variant: see test_rule_not_assessed_and_zygosity.py.
"""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline.vcf_parser import VCFParser  # noqa: E402

HEADER = (
    "##fileformat=VCFv4.2\n##reference=GRCh38\n"
    '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
    '##FORMAT=<ID=AD,Number=R,Type=Integer,Description="Allelic depths">\n'
    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\n"
)


def _parse(body):
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "t.vcf")
        with open(p, "w") as fh:
            fh.write(HEADER + body)
        parser = VCFParser(p)
        variants = list(parser.iter_variants())
    return parser, [(v.pos, v.ref, v.alt) for v in variants]


class TestOnlyCarriedAllelesBecomeVariants(unittest.TestCase):
    def test_the_second_alt_of_a_het_multiallelic_record_is_not_a_variant(self):
        parser, variants = _parse("17\t43045712\t.\tG\tA,T\t50\tPASS\t.\tGT:AD\t0/1:10,9,0\n")
        self.assertEqual(variants, [(43045712, "G", "A")])
        self.assertEqual(parser.not_carried_count, 1)

    def test_a_compound_alt_genotype_keeps_both(self):
        _, variants = _parse("17\t43045712\t.\tG\tA,T\t50\tPASS\t.\tGT:AD\t1|2:0,9,8\n")
        self.assertEqual(variants, [(43045712, "G", "A"), (43045712, "G", "T")])

    def test_a_homozygous_reference_row_yields_nothing(self):
        parser, variants = _parse("17\t43045800\t.\tC\tT\t30\tPASS\t.\tGT:AD\t0/0:20,0\n")
        self.assertEqual(variants, [])
        self.assertEqual(parser.not_carried_count, 1)
        self.assertIsNone(parser.unanalysed_summary(), "a not-carried allele is not an analysis gap")

    def test_a_homozygous_alt_and_a_haploid_call_are_kept(self):
        _, variants = _parse(
            "17\t43045900\t.\tC\tT\t30\tPASS\t.\tGT\t1/1\n"
            "X\t153000000\t.\tA\tG\t30\tPASS\t.\tGT\t1\n"
        )
        self.assertEqual(variants, [(43045900, "C", "T"), (153000000, "A", "G")])

    def test_an_alt_only_in_the_second_position_of_a_haploid_call_is_dropped(self):
        _, variants = _parse("X\t153000000\t.\tA\tG,C\t30\tPASS\t.\tGT\t2\n")
        self.assertEqual(variants, [(153000000, "A", "C")])


class TestAnUnsettledGenotypeKeepsEveryAlt(unittest.TestCase):
    def test_no_calls_are_not_assessed(self):
        parser, variants = _parse(
            "17\t1000\t.\tG\tA\t30\tPASS\t.\tGT\t./.\n"
            "17\t2000\t.\tG\tA,T\t30\tPASS\t.\tGT\t./1\n"
        )
        self.assertEqual(variants, [])
        self.assertEqual(parser.not_assessed_summary()["total"], 2)

    def test_no_gt_field_is_unchanged(self):
        _, variants = _parse("17\t1000\t.\tG\tA,T\t30\tPASS\t.\tAD\t10,9,0\n")
        self.assertEqual(variants, [(1000, "G", "A"), (1000, "G", "T")])

    def test_a_sites_only_vcf_is_unchanged(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "t.vcf")
            with open(p, "w") as fh:
                fh.write("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n17\t1000\t.\tG\tA,T\t30\tPASS\t.\n")
            self.assertEqual(len(list(VCFParser(p).iter_variants())), 2)


if __name__ == "__main__":
    unittest.main()
