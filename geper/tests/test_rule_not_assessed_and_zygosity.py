"""
RULE (owner's decision): calls the sequencer could not make are "not assessed", and every reported variant states its
zygosity.

(1) A no-call genotype ('./.', '.', or a partial one such as '0/.') or a record whose FILTER is not PASS / '.' is never
analysed: it never becomes a Variant, so it can never be counted or interpreted as a finding, and it is never read as a
negative. It is listed, with its reason, in a separate "Not assessed" section of the run document, the Markdown report,
both PDFs and the LIMS JSON export.

BEFORE: a single-sample no-call kept every ALT and was analysed as if carried; a FILTER-failed record was analysed and
reported like a PASS call (only the platform adapter called it "uncertain"); nothing listed either as a gap, and a run of
only such calls could reach a negative category.

(2) Zygosity comes from GT only: heterozygous (one copy), homozygous (both copies), or not determined (no GT, several
samples, a one-allele GT). Never hemizygous: the platform does not know the patient's sex.
"""

import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline.vcf_parser import VCFParser  # noqa: E402
from report import findings_classification, negative_result  # noqa: E402
from report.clinical_report_builder import (  # noqa: E402
    not_assessed_call_rows,
    not_assessed_calls_caveat_text,
    zygosity_text,
)
from report.json_builder import JSONResultBuilder  # noqa: E402
from report.report_generator import ReportGenerator  # noqa: E402

HEADER = (
    "##fileformat=VCFv4.2\n##reference=GRCh38\n"
    '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
    '##FORMAT=<ID=AD,Number=R,Type=Integer,Description="Allelic depths">\n'
    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\n"
)


def _parse(body, header=HEADER):
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "t.vcf")
        with open(p, "w") as fh:
            fh.write(header + body)
        parser = VCFParser(p)
        variants = list(parser.iter_variants())
    return parser, variants


NO_CALL = "17\t1000\t.\tG\tA\t30\tPASS\t.\tGT:AD\t./.:0,0\n"
DOT_NO_CALL = "17\t1100\t.\tG\tA\t30\tPASS\t.\tGT\t.\n"
HALF_NO_CALL = "17\t2000\t.\tG\tA,T\t30\tPASS\t.\tGT:AD\t0/.:10,0,0\n"
FILTER_FAIL = "17\t3000\t.\tC\tT\t30\tLowQual\t.\tGT:AD\t0/1:10,9\n"
PASS_HET = "17\t4000\t.\tG\tA\t50\tPASS\t.\tGT:AD\t0/1:10,9\n"
HOM_ALT = "17\t5000\t.\tC\tT\t50\tPASS\t.\tGT:AD\t1/1:0,20\n"
MULTI_HET = "17\t6000\t.\tG\tA,T\t50\tPASS\t.\tGT:AD\t1|2:0,9,8\n"
MISSING_GT = "17\t7000\t.\tG\tA\t50\tPASS\t.\tAD\t10,9\n"


class TestNotAssessedCallsAreNeverVariants(unittest.TestCase):
    def test_a_no_call_is_not_assessed(self):
        parser, variants = _parse(NO_CALL + DOT_NO_CALL)
        self.assertEqual(variants, [])
        summary = parser.not_assessed_summary()
        self.assertEqual(summary["total"], 2)
        self.assertEqual(summary["by_reason"], {"no_call": 2})
        self.assertEqual([c["genotype"] for c in summary["calls"]], ["./.", "."])
        self.assertEqual(parser.not_carried_count, 0, "a no-call is not 'not carried': nothing is known")

    def test_a_half_no_call_is_not_assessed(self):
        parser, variants = _parse(HALF_NO_CALL + "17\t2100\t.\tG\tA\t30\tPASS\t.\tGT\t./1\n")
        self.assertEqual(variants, [])
        summary = parser.not_assessed_summary()
        self.assertEqual(summary["by_reason"], {"partial_no_call": 2})
        self.assertEqual(summary["calls"][0]["alt"], "A,T", "the record is listed once, with its whole ALT list")

    def test_a_failed_filter_is_not_assessed_even_with_a_called_genotype(self):
        parser, variants = _parse(FILTER_FAIL + "17\t3100\t.\tC\tT\t30\tLowQual\t.\tGT\t0/0\n")
        self.assertEqual(variants, [])
        summary = parser.not_assessed_summary()
        self.assertEqual(summary["by_reason"], {"failed_filter": 2})
        self.assertEqual(summary["calls"][0]["filter"], "LowQual")

    def test_a_no_call_that_also_failed_a_filter_names_both_reasons(self):
        parser, _ = _parse("17\t1200\t.\tG\tA\t30\tLowGQ\t.\tGT\t./.\n")
        self.assertEqual(parser.not_assessed_summary()["calls"][0]["reasons"], ["no_call", "failed_filter"])

    def test_a_sites_only_record_that_failed_a_filter_is_not_assessed(self):
        header = "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        parser, variants = _parse("17\t1300\t.\tG\tA\t30\tq10\t.\n17\t1400\t.\tG\tA\t30\t.\t.\n", header=header)
        self.assertEqual([v.pos for v in variants], [1400], "FILTER '.' is not a failed filter")
        self.assertEqual(parser.not_assessed_summary()["by_reason"], {"failed_filter": 1})

    def test_pass_calls_are_assessed_and_nothing_is_listed(self):
        parser, variants = _parse(PASS_HET + HOM_ALT + MULTI_HET + MISSING_GT)
        self.assertEqual(len(variants), 5)
        self.assertIsNone(parser.not_assessed_summary())
        self.assertIsNone(parser.unanalysed_summary(), "not assessed is kept apart from the unanalysed-record summary")

    def test_the_list_is_bounded_but_the_count_stays_exact(self):
        parser, _ = _parse("".join(f"1\t{n}\t.\tA\tG\t30\tLowQual\t.\tGT\t0/1\n" for n in range(1, 1006)))
        summary = parser.not_assessed_summary()
        self.assertEqual(summary["total"], 1005)
        self.assertEqual(len(summary["calls"]), VCFParser.MAX_NOT_ASSESSED_LISTED)
        self.assertTrue(summary["calls_truncated"])
        self.assertIn(
            "Only the first 1000 are listed", not_assessed_calls_caveat_text({"vcf_calls_not_assessed": summary})
        )


class TestZygosityFromGT(unittest.TestCase):
    def _zyg(self, body):
        _, variants = _parse(body)
        return [(v.alt, v.zygosity["status"], v.zygosity["genotype"]) for v in variants], variants

    def test_pass_het(self):
        zyg, variants = self._zyg(PASS_HET)
        self.assertEqual(zyg, [("A", "heterozygous", "0/1")])
        self.assertEqual(variants[0].zygosity["label"], "Heterozygous (one copy)")
        self.assertIsNone(variants[0].zygosity["reason"])

    def test_hom_alt(self):
        zyg, variants = self._zyg(HOM_ALT)
        self.assertEqual(zyg, [("T", "homozygous", "1/1")])
        self.assertEqual(variants[0].zygosity["label"], "Homozygous (both copies)")

    def test_multi_allelic_het_is_one_copy_of_each_alt(self):
        zyg, variants = self._zyg(MULTI_HET)
        self.assertEqual(zyg, [("A", "heterozygous", "1|2"), ("T", "heterozygous", "1|2")])
        self.assertIn("different variant at the same position", variants[0].zygosity["reason"])

    def test_multi_allelic_with_ref_keeps_only_the_carried_alt(self):
        zyg, _ = self._zyg("17\t6100\t.\tG\tA,T\t50\tPASS\t.\tGT\t0/2\n")
        self.assertEqual(zyg, [("T", "heterozygous", "0/2")])

    def test_missing_gt_is_not_determined(self):
        zyg, variants = self._zyg(MISSING_GT)
        self.assertEqual(zyg, [("A", "not_determined", None)])
        self.assertIn("no genotype (GT)", variants[0].zygosity["reason"])

    def test_a_one_allele_call_on_x_is_never_called_hemizygous(self):
        zyg, variants = self._zyg("X\t153000000\t.\tA\tG\t30\tPASS\t.\tGT\t1\n")
        self.assertEqual(zyg, [("G", "not_determined", "1")])
        self.assertIn("sex", variants[0].zygosity["reason"])

    def test_a_multi_sample_vcf_is_not_determined(self):
        header = HEADER.replace("FORMAT\tS1\n", "FORMAT\tS1\tS2\n")
        _, variants = _parse("17\t4000\t.\tG\tA\t50\tPASS\t.\tGT\t0/1\t1/1\n", header=header)
        self.assertEqual(variants[0].zygosity["status"], "not_determined")
        self.assertIn("more than one sample", variants[0].zygosity["reason"])

    def test_zygosity_reaches_the_variant_dict_and_the_report_text(self):
        _, variants = _parse(PASS_HET)
        vd = variants[0].to_dict()
        self.assertEqual(vd["zygosity"]["status"], "heterozygous")
        self.assertEqual(zygosity_text({"variant": vd}), "Heterozygous (one copy), GT 0/1")
        self.assertEqual(zygosity_text({"variant": {}}), "Not determined (no genotype recorded)")


SUMMARY = {
    "total": 3,
    "by_reason": {"failed_filter": 1, "no_call": 1, "partial_no_call": 1},
    "calls": [
        {
            "chrom": "17",
            "pos": 1000,
            "id": None,
            "ref": "G",
            "alt": "A",
            "genotype": "./.",
            "filter": "PASS",
            "reasons": ["no_call"],
            "line": 5,
        },
        {
            "chrom": "17",
            "pos": 2000,
            "id": None,
            "ref": "G",
            "alt": "A,T",
            "genotype": "0/.",
            "filter": "PASS",
            "reasons": ["partial_no_call"],
            "line": 6,
        },
        {
            "chrom": "17",
            "pos": 3000,
            "id": None,
            "ref": "C",
            "alt": "T",
            "genotype": "0/1",
            "filter": "LowQual",
            "reasons": ["failed_filter"],
            "line": 7,
        },
    ],
    "calls_truncated": False,
}


class TestNeverANegative(unittest.TestCase):
    def test_a_benign_only_run_with_not_assessed_calls_is_incomplete(self):
        benign = [{"interpretation": {"acmg_evaluation": {"classification": "Benign"}}}]
        plain = findings_classification.classify_findings(benign)
        self.assertTrue(plain["negative_eligible"])
        gated = findings_classification.classify_findings(benign, calls_not_assessed=SUMMARY)
        self.assertEqual(gated["category"], "analysis_incomplete")
        self.assertFalse(gated["negative_eligible"])

    def test_an_empty_run_with_not_assessed_calls_is_incomplete(self):
        gated = findings_classification.classify_findings([], calls_not_assessed=SUMMARY)
        self.assertEqual(gated["category"], "analysis_incomplete")

    def test_a_pathogenic_finding_is_not_hidden_by_the_gap(self):
        plp = [{"interpretation": {"acmg_evaluation": {"classification": "Pathogenic"}}}]
        gated = findings_classification.classify_findings(plp, calls_not_assessed=SUMMARY)
        self.assertEqual(gated["category"], "pathogenic_or_likely_pathogenic")

    def test_the_negative_result_pathway_reports_analysis_incomplete(self):
        doc = negative_result.build_negative_result_document(
            input_vcf="x.vcf",
            assembly="GRCh38",
            assembly_note=None,
            vcf_samples=["S1"],
            vcf_record_count=0,
            qc_metrics=None,
            variant_caller_completed=True,
            pipeline_version="t",
            calls_not_assessed=SUMMARY,
        )
        self.assertEqual(doc["negative_result"]["outcome"], "analysis_incomplete")
        self.assertIn("vcf_calls_not_assessed", doc["negative_result"]["reasons"])
        self.assertFalse(doc["run_complete"])
        self.assertEqual(doc["vcf_calls_not_assessed"]["total"], 3)
        md = negative_result.render_markdown(doc)
        self.assertIn("## Not Assessed", md)
        self.assertIn("| 17:1000 G>A | ./. |", md)

    def test_the_platform_adapter_counts_them_as_not_analysed(self):
        from engines.small_variant import adapter

        self.assertEqual(adapter._not_assessed_count(SUMMARY), (3, []))
        self.assertEqual(adapter._not_assessed_count({"total": "x"}), (0, ["vcf_calls_not_assessed_malformed"]))


def _texts(flowables):
    """Every piece of text in a ReportLab story: Paragraph text, table cells and KeepTogether contents."""
    out = []
    for f in flowables:
        if hasattr(f, "text") and isinstance(getattr(f, "text"), str):
            out.append(f.text)
        if hasattr(f, "_cellvalues"):
            for row in f._cellvalues:
                out.extend(_texts(row))
        if hasattr(f, "_content"):
            out.extend(_texts(f._content))
    return out


class TestEveryRenderedSurfaceListsThem(unittest.TestCase):
    def _doc(self, summary):
        from tests.test_disclaimer_consistency import _document as renderable

        document = JSONResultBuilder(
            input_vcf_path="x.vcf", assembly="GRCh38", vcf_samples=["S1"], vcf_calls_not_assessed=summary
        ).build()
        document["variants"] = renderable(1)["variants"]
        document["variants"][0]["variant"]["zygosity"] = {
            "status": "homozygous",
            "label": "Homozygous (both copies)",
            "genotype": "1/1",
            "reason": None,
        }
        document["variant_count"] = 1
        return document

    def test_the_run_document_carries_the_list_and_a_caveat(self):
        doc = JSONResultBuilder(input_vcf_path="x.vcf", vcf_calls_not_assessed=dict(SUMMARY)).build()
        self.assertEqual(doc["vcf_calls_not_assessed"]["total"], 3)
        self.assertTrue(any("NOT ASSESSED" in c and "does not mean normal" in c for c in doc["caveats"]))
        self.assertIsNone(JSONResultBuilder(input_vcf_path="x.vcf").build()["vcf_calls_not_assessed"])

    def test_the_rows_give_the_reason_in_plain_words(self):
        rows = not_assessed_call_rows({"vcf_calls_not_assessed": SUMMARY})
        self.assertEqual(
            [r["reason"] for r in rows],
            [
                "No call (the sequencer could not determine the genotype)",
                "Partial no call (only part of the genotype was determined)",
                "Failed quality filter LowQual",
            ],
        )

    def test_markdown_lists_them_and_shows_zygosity(self):
        md = ReportGenerator().generate(self._doc(dict(SUMMARY)))
        self.assertIn("## Not Assessed", md)
        self.assertIn("| 17:3000 C>T | 0/1 | Failed quality filter LowQual |", md)
        self.assertIn("**Zygosity:** Homozygous (both copies), GT 1/1", md)

    def _story(self, render, document):
        from reportlab.platypus import SimpleDocTemplate

        captured = []

        def fake_build(self_doc, story, *a, **k):
            captured.extend(story)

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(SimpleDocTemplate, "build", fake_build):
            render(document, os.path.join(tmp, "out.pdf"))
        return " ".join(_texts(captured))

    def test_both_pdfs_list_them_and_show_zygosity(self):
        from report.summary import generate_pdf
        from report.summary_short import generate_short_pdf

        document = self._doc(dict(SUMMARY))
        for name, render in (("full pdf", generate_pdf), ("short pdf", generate_short_pdf)):
            text = self._story(render, document)
            self.assertIn("Not Assessed", text, name)
            self.assertIn("17:2000 G&gt;A,T", text, name)
            self.assertIn("Partial no call", text, name)
            self.assertIn("Homozygous (both copies), GT 1/1", text, name)

    def test_no_pdf_has_the_section_when_every_call_was_assessed(self):
        from report.summary import generate_pdf
        from report.summary_short import generate_short_pdf

        document = self._doc(None)
        for render in (generate_pdf, generate_short_pdf):
            self.assertNotIn("Not Assessed", self._story(render, document))

    def test_the_short_pdf_caps_the_list_and_says_so(self):
        from report.summary_short import SHORT_NOT_ASSESSED_ROWS, generate_short_pdf

        calls = [dict(SUMMARY["calls"][2], pos=n) for n in range(SHORT_NOT_ASSESSED_ROWS + 5)]
        summary = {
            "total": len(calls),
            "by_reason": {"failed_filter": len(calls)},
            "calls": calls,
            "calls_truncated": False,
        }
        text = self._story(generate_short_pdf, self._doc(summary))
        self.assertIn("5 more listed call(s) are not shown here", text)

    def test_the_lims_json_export_carries_them_and_zygosity(self):
        from report.export_lims import build_lims_export

        document = self._doc(dict(SUMMARY))
        with mock.patch("report.export_lims._require_reviewed"):
            export = build_lims_export(document)
        self.assertEqual(export.calls_not_assessed.total, 3)
        self.assertEqual(export.calls_not_assessed.calls[2].reason_text, "Failed quality filter LowQual")
        self.assertEqual(export.findings[0].variant.zygosity, "homozygous")
        self.assertEqual(export.findings[0].variant.zygosity_genotype, "1/1")
        with mock.patch("report.export_lims._require_reviewed"):
            self.assertIsNone(build_lims_export(self._doc(None)).calls_not_assessed)


if __name__ == "__main__":
    unittest.main()
