"""OWNER RULE (clinical/panel_scope.py): the server limits a report to the ordered panel and sends the renderer the statement of
that scope. The renderer writes it into the signed JSON, prints it in both PDFs, and -- when the server left variants out --
recomputes the findings classification over the variants the report contains. Without the block nothing changes."""

import json
import os
import tempfile
import unittest
from unittest import mock

from report import summary, summary_short
from report.clinical_report_builder import report_scope_lines
from report.final_render_cli import render
from tests.test_signoff import _make_document

SCOPE = {
    "kind": "ordered_panel",
    "test_id": "t-1",
    "test_name": "Cardiomyopathy panel",
    "genes": ["MYH7", "TNNT2"],
    "statement": "This report is limited to the 2 gene(s) of the ordered test 'Cardiomyopathy panel'. Variants in genes "
    "outside this panel are not reported, and this report is not a result for any gene outside it.",
}


def _payload(**extra):
    payload = {
        "document": _make_document(),
        "signer": {"full_name": "Dr Panel Check", "registration_number": "REG-9", "hospital": "Test Hospital"},
        "reviewed_at": "2026-01-02T03:04:05+00:00",
        "overrides": [],
    }
    payload.update(extra)
    return payload


def _render_capturing_text(payload):
    """Render, recording every Paragraph text both PDFs are built from (pypdf is not available to read the PDFs back)."""
    texts = []

    def spy(real):
        def make(text, *args, **kwargs):
            texts.append(str(text))
            return real(text, *args, **kwargs)

        return make

    out = tempfile.mkdtemp(prefix="panel-scope-")
    with mock.patch.object(summary, "Paragraph", spy(summary.Paragraph)), mock.patch.object(
        summary_short, "Paragraph", spy(summary_short.Paragraph)
    ):
        meta = render(payload, out)
    with open(os.path.join(out, "signed_results.json"), encoding="utf-8") as fh:
        signed = json.load(fh)
    return signed, meta, " ".join(texts)


class TestTheOrderedPanelScope(unittest.TestCase):
    def test_the_scope_is_in_the_signed_json_and_printed(self):
        signed, _meta, text = _render_capturing_text(_payload(report_scope=SCOPE))
        self.assertEqual(signed["report_scope"], SCOPE)
        self.assertIn("Cardiomyopathy panel", text)
        self.assertIn("Genes in the ordered panel: MYH7, TNNT2.", text)

    def test_without_the_block_nothing_is_printed_or_written(self):
        signed, _meta, text = _render_capturing_text(_payload())
        self.assertNotIn("report_scope", signed)
        self.assertNotIn("ordered panel", text)

    def test_the_scope_does_not_change_the_content_hash(self):
        _s1, plain, _t1 = _render_capturing_text(_payload())
        _s2, scoped, _t2 = _render_capturing_text(_payload(report_scope=SCOPE))
        self.assertEqual(plain["content_hash"], scoped["content_hash"])

    def test_the_findings_classification_is_recomputed_over_the_reported_variants(self):
        payload = _payload(report_scope=SCOPE, recompute_findings_classification=True)
        payload["document"].pop("findings_classification", None)
        signed, _meta, _text = _render_capturing_text(payload)
        block = signed["findings_classification"]
        self.assertEqual(block["schema"], "geper-findings-classification/1")
        self.assertEqual(sum(block["counts"].values()), len(signed["variants"]))

    def test_a_kept_negative_result_feeds_the_recomputed_classification(self):
        payload = _payload(report_scope=SCOPE, recompute_findings_classification=True)
        payload["document"].pop("findings_classification", None)
        payload["document"]["negative_result"] = {"outcome": "qc_failed", "qc": {"overall": "fail", "failed": [], "metrics": {}}}
        signed, _meta, _text = _render_capturing_text(payload)
        self.assertEqual(signed["negative_result"]["outcome"], "qc_failed")
        self.assertEqual(signed["findings_classification"]["schema"], "geper-findings-classification/1")

    def test_the_lines_come_only_from_a_well_formed_block(self):
        self.assertEqual(report_scope_lines({}), [])
        self.assertEqual(report_scope_lines({"report_scope": {"kind": "other", "statement": "x"}}), [])
        self.assertEqual(report_scope_lines({"report_scope": SCOPE})[1], "Genes in the ordered panel: MYH7, TNNT2.")


if __name__ == "__main__":
    unittest.main()
