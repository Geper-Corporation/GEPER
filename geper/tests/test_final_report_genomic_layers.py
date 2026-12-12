"""The full PDF carries the analysis-layer section built from the stored layer documents.

  * with `genomic_layers` in the render input the full PDF has a "Genomic analysis layers" section naming every layer, with the
    RESEARCH USE ONLY banner for a layer that is not clinically validated, and "not tested" lines (never a negative) for
    layers with no document;
  * without them nothing changes: no section;
  * the short PDF never carries the section; the signed JSON and its content hash are unchanged by the layers.
"""

import os
import tempfile
import unittest

from pypdf import PdfReader

from report.final_render_cli import render
from shared import analysis_registry as ar
from tests.test_signoff import _make_document


def _payload(layers=None):
    payload = {
        "document": _make_document(),
        "signer": {"full_name": "Dr Layer Check", "registration_number": "REG-3", "hospital": "Test Hospital"},
        "reviewed_at": "2026-01-02T03:04:05+00:00",
        "overrides": [],
    }
    if layers is not None:
        payload["genomic_layers"] = layers
    return payload


def _text(path):
    return " ".join(" ".join(p.extract_text().split()) for p in PdfReader(path).pages)


class TestGenomicLayersInTheFullPdf(unittest.TestCase):
    def _render(self, layers=None):
        out = tempfile.mkdtemp(prefix="layers-")
        meta = render(_payload(layers), out)
        return out, meta

    def test_layers_are_printed_with_their_states(self):
        layer = ar.not_tested_result("mitochondrial", sample_id="S1", run_id="R1", reason="not ordered")
        out, _ = self._render([layer])
        text = _text(os.path.join(out, "full.pdf"))
        self.assertIn("Genomic analysis layers", text)
        self.assertIn("Mitochondrial DNA", text)
        self.assertIn("NOT TESTED", text)
        self.assertNotIn("NEGATIVE", text.split("Genomic analysis layers", 1)[1])

    def test_without_layers_there_is_no_section(self):
        out, _ = self._render()
        self.assertNotIn("Genomic analysis layers", _text(os.path.join(out, "full.pdf")))

    def test_the_short_pdf_and_the_content_hash_do_not_change(self):
        layer = ar.not_tested_result("rna", sample_id="S1", run_id="R1", reason="not ordered")
        plain_out, plain_meta = self._render()
        with_out, with_meta = self._render([layer])
        self.assertEqual(plain_meta["content_hash"], with_meta["content_hash"])
        self.assertNotIn("Genomic analysis layers", _text(os.path.join(with_out, "short.pdf")))


if __name__ == "__main__":
    unittest.main()
