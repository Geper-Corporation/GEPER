"""
Owner's rule: once a doctor's UPHELD override changes a variant's classification, neither signed PDF (full, short) may show
the engine's own headline / summary rows -- the negative-result block ("none met the criteria for reporting", outcome code,
reasons) and the findings-classification disclosure (engine counts by class, the engine's VUS list) -- because those were
computed from the ENGINE's classes and would contradict the doctor's call. The override itself and the variant table (with
the effective, overridden classification) still show. A document with no override renders exactly as before.

Real PDFs are built (ReportLab), but the assertions read the story the generators hand to `SimpleDocTemplate.build`, not
the PDF bytes: pypdf is not available in every environment this suite runs in.
"""

import copy
import os
import tempfile
import unittest
from unittest import mock

from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Table

from report.final_render_cli import apply_upheld_overrides
from report.findings_classification import classify_findings
from report.negative_result import HEADLINES, NO_REPORTABLE_VARIANTS
from report.summary import (
    OVERRIDE_SUPPRESSION_NOTE,
    OVERRIDDEN_EXECUTIVE_SUMMARY_NOTE,
    engine_summary_suppressed,
    generate_pdf,
)
from report.summary_short import generate_short_pdf

_ENGINE_SUMMARY_SENTENCE = "Engine summary sentence for this variant: classified as {cls}."


def _variant(cls, chrom="17", pos=100, ref="A", alt="T", gene="BRCA1"):
    clinical = {
        "executive_summary": _ENGINE_SUMMARY_SENTENCE.format(cls=cls),
        "acmg_classification": {"classification": cls, "triggered_criteria": []},
        "confidence": {"pending": False, "label": "Moderate", "score": 50},
        "supporting_evidence": ["Some evidence."],
        "limitations": [],
        "evidence_sources": ["ClinVar"],
        "conflict_resolution": {"severity": None},
    }
    return {
        "variant": {"chrom": chrom, "pos": pos, "ref": ref, "alt": alt},
        "interpretation": {"acmg_evaluation": {"classification": cls}},
        "interpretation_result": {"gene_symbol": gene},
        "candidate_interpretation": clinical,
        "clinical_report": clinical,
    }


def _base_document(variants):
    return {
        "geper_version": "test",
        "generated_at": "2026-12-01T00:00:00+00:00",
        "input_vcf": "synthetic.vcf",
        "assembly": "GRCh38",
        "vcf_samples": ["SAMPLE01"],
        "variant_count": len(variants),
        "provenance": [{"source": "ClinVar", "status": "unknown"}],
        "variants": variants,
    }


def _negative_result_document():
    """'Variants were analysed; none met the criteria for reporting' -- one Likely Benign variant."""
    doc = _base_document([_variant("Likely Benign")])
    doc["negative_result"] = {
        "headline": HEADLINES[NO_REPORTABLE_VARIANTS],
        "outcome": NO_REPORTABLE_VARIANTS,
        "reasons": ["all_analysed_variants_benign_or_likely_benign"],
        "analysis": {
            "vcf_records_read": 1,
            "variant_caller_completion_attested": True,
            "reference_build": "GRCh38",
            "scope": "SNVs/indels in the VCF",
        },
        "limitations": ["Engine limitation line."],
    }
    doc["findings_classification"] = classify_findings(doc["variants"], negative_outcome=NO_REPORTABLE_VARIANTS)
    return doc


def _vus_only_document():
    """Findings classification 'vus_only': engine counts + the engine's VUS list."""
    doc = _base_document([_variant("Uncertain Significance", gene="MYH7")])
    doc["findings_classification"] = classify_findings(doc["variants"])
    assert doc["findings_classification"]["category"] == "vus_only"
    return doc


def _override(new_classification, key="17:100:A>T"):
    return {
        "variant_key": key,
        "new_classification": new_classification,
        "reason": "Doctor's reason for the change",
        "clinician": "dr-test",
        "timestamp": "2026-12-02T10:00:00+00:00",
    }


def _with_override(doc, new_classification):
    doc = copy.deepcopy(doc)
    apply_upheld_overrides(doc, [_override(new_classification)])
    return doc


def _flowable_texts(flowable):
    if isinstance(flowable, Paragraph):
        yield flowable.getPlainText()
    elif isinstance(flowable, KeepTogether):
        for inner in flowable._content:
            yield from _flowable_texts(inner)
    elif isinstance(flowable, Table):
        for row in flowable._cellvalues:
            for cell in row:
                cells = cell if isinstance(cell, (list, tuple)) else [cell]
                for item in cells:
                    if isinstance(item, str):
                        yield item
                    else:
                        yield from _flowable_texts(item)
    elif isinstance(flowable, (list, tuple)):
        for inner in flowable:
            yield from _flowable_texts(inner)


def _render_text(generator, document):
    """Build the real PDF and return the plain text of every flowable the generator put in its story."""
    captured = []
    original_build = SimpleDocTemplate.build

    def _capturing_build(self, flowables, *args, **kwargs):
        captured.extend(list(flowables))
        return original_build(self, flowables, *args, **kwargs)

    with tempfile.TemporaryDirectory() as tmp, mock.patch.object(SimpleDocTemplate, "build", _capturing_build):
        out = os.path.join(tmp, "report.pdf")
        generator(document, out)
        assert os.path.getsize(out) > 0
    return "\n".join(t for f in captured for t in _flowable_texts(f))


_GENERATORS = {"full": generate_pdf, "short": generate_short_pdf}


class TestNegativeResultHeadlineSuppressed(unittest.TestCase):
    def test_without_override_engine_headline_shows(self):
        doc = _negative_result_document()
        self.assertFalse(engine_summary_suppressed(doc["variants"]))
        # The short PDF prints the negative-result block only on a zero-variant run, so only the full one is checked here.
        text = _render_text(generate_pdf, doc)
        self.assertIn(HEADLINES[NO_REPORTABLE_VARIANTS], text)
        self.assertIn(f"Outcome code: {NO_REPORTABLE_VARIANTS}", text)
        self.assertIn(_ENGINE_SUMMARY_SENTENCE.format(cls="Likely Benign"), text)
        self.assertNotIn(OVERRIDE_SUPPRESSION_NOTE, text)

    def test_with_override_engine_headline_absent_from_both_pdfs(self):
        doc = _with_override(_negative_result_document(), "Likely Pathogenic")
        self.assertTrue(engine_summary_suppressed(doc["variants"]))
        for name, generator in _GENERATORS.items():
            with self.subTest(pdf=name):
                text = _render_text(generator, doc)
                self.assertNotIn(HEADLINES[NO_REPORTABLE_VARIANTS], text)
                self.assertNotIn("none met the criteria", text)
                self.assertNotIn(f"Outcome code: {NO_REPORTABLE_VARIANTS}", text)
                self.assertNotIn("Engine limitation line.", text)
                self.assertNotIn("Findings classification (", text)
                # the engine's per-variant prose states the engine's class -> withheld for the overridden variant
                self.assertNotIn(_ENGINE_SUMMARY_SENTENCE.format(cls="Likely Benign"), text)
                self.assertIn(OVERRIDDEN_EXECUTIVE_SUMMARY_NOTE, text)
                self.assertIn(OVERRIDE_SUPPRESSION_NOTE, text)
                # the doctor's override and the effective classification in the variant table still show
                self.assertIn("Doctor's reason for the change", text)
                self.assertIn("Likely Pathogenic (clinician override)", text)
                self.assertIn("GEPER: Likely Benign", text)


class TestFindingsCountsSuppressed(unittest.TestCase):
    def test_without_override_engine_counts_show_in_both_pdfs(self):
        doc = _vus_only_document()
        for name, generator in _GENERATORS.items():
            with self.subTest(pdf=name):
                text = _render_text(generator, doc)
                self.assertIn("Findings classification (vus_only)", text)
                self.assertIn("No pathogenic or likely pathogenic variant was identified", text)
                self.assertIn("1 variant(s) of uncertain significance", text)
                self.assertNotIn(OVERRIDE_SUPPRESSION_NOTE, text)
                self.assertNotIn("(clinician override)", text)

    def test_with_override_engine_counts_absent_from_both_pdfs(self):
        doc = _with_override(_vus_only_document(), "Pathogenic")
        for name, generator in _GENERATORS.items():
            with self.subTest(pdf=name):
                text = _render_text(generator, doc)
                self.assertNotIn("Findings classification (", text)
                self.assertNotIn("No pathogenic or likely pathogenic variant was identified", text)
                self.assertNotIn("variant(s) of uncertain significance are reported", text)
                self.assertIn(OVERRIDE_SUPPRESSION_NOTE, text)
                self.assertIn("Pathogenic (clinician override)", text)
                self.assertIn("Doctor's reason for the change", text)


class TestOverrideThatChangesNothing(unittest.TestCase):
    def test_same_class_override_leaves_engine_summary(self):
        doc = _with_override(_vus_only_document(), "Uncertain Significance")
        self.assertFalse(engine_summary_suppressed(doc["variants"]))
        text = _render_text(generate_short_pdf, doc)
        self.assertIn("Findings classification (vus_only)", text)
        self.assertNotIn(OVERRIDE_SUPPRESSION_NOTE, text)


if __name__ == "__main__":
    unittest.main()
