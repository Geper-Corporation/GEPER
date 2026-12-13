"""
api/tests/test_signoff_out_of_panel.py
──────────────────────────────────────
OWNER RULE (a report is limited to the ordered panel), the TOOL side, end to end: a run whose engine output holds a variant in a
gene the ordered test does not list (here BRCA1, on an order for MYH7 and TTN) can be approved with `geper-signoff approve`,
and what is signed, published and recorded holds only the panel's variants. Before this, the tool hashed its whole local
document, the server bound the panel-limited one, and every such run was refused at approval.

Real in-process clinical service, real database, real final-report renderer.
"""

from __future__ import annotations

import io
import json
import os

import pytest
from pypdf import PdfReader

from api.tests import test_signoff_clinical_link as _base
from api.tests import test_signoff_over_http as _h
from api.tests import test_signoff_rpt01_server_final_report as _f
from review import signoff as s

dao = _base.dao
service = _h.service
URL = _h.URL
clinical = _base.clinical
run_dir = _base.run_dir
linked_run_dir = _base.linked_run_dir
draft_linked_run_dir = _base.draft_linked_run_dir
preparer_creds = _base.preparer_creds
creds = _base.creds
_wire = _h._wire
_report_row = _base._report_row
REASON = _h.REASON
_immutable_artifact_store = _f._immutable_artifact_store

ORDERED_PANEL = ("MYH7", "TTN")  # the run document also names BRCA1, which this order did not ask for


@pytest.fixture(autouse=True)
def _order_leaves_out_brca1(monkeypatch):
    monkeypatch.setattr(_base, "FIXTURE_DOCUMENT_GENES", ORDERED_PANEL)


def _genes(document):
    return [v["interpretation_result"]["gene_symbol"] for v in document["variants"]]


def _pdf_text(data):
    return "".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(data)).pages)


def test_a_run_with_a_variant_outside_the_ordered_panel_is_approved_and_signs_only_the_panel(
    linked_run_dir, clinical, clinical_conn, service, creds, monkeypatch
):
    assert "BRCA1" in _genes(json.load(open(os.path.join(linked_run_dir, s.RESULTS_FILENAME))))
    _wire(monkeypatch, service)
    s.approve(linked_run_dir, clinical_credentials=creds, clinical_reason=REASON, clinical_url=URL)
    assert _report_row(clinical_conn, clinical["report_id"])[0] == "approved"

    signed = json.load(open(os.path.join(linked_run_dir, s.RESULTS_FILENAME)))
    assert _genes(signed) == list(ORDERED_PANEL)
    assert signed["variant_count"] == len(ORDERED_PANEL)
    assert signed["report_scope"]["genes"] == list(ORDERED_PANEL)
    for name in (s.FULL_PDF_FILENAME, s.SHORT_PDF_FILENAME):
        text = _pdf_text(open(os.path.join(linked_run_dir, name), "rb").read())
        assert "BRCA1" not in text and "MYH7" in text

    # and what was presented can be recorded against the server's document
    recorded = s.record_presented_artifacts(linked_run_dir, clinical_credentials=creds, clinical_url=URL)
    assert recorded["report_id"] == str(clinical["report_id"])


def test_a_local_document_that_differs_in_any_other_way_is_still_refused(
    linked_run_dir, clinical, clinical_conn, service, creds, monkeypatch
):
    path = os.path.join(linked_run_dir, s.RESULTS_FILENAME)
    document = json.load(open(path))
    document["assembly"] = "GRCh37"  # an engine-output field: limiting to the panel must not hide this difference
    json.dump(document, open(path, "w"))
    _wire(monkeypatch, service)
    with pytest.raises(ValueError, match="not the document the server stores"):
        s.approve(linked_run_dir, clinical_credentials=creds, clinical_reason=REASON, clinical_url=URL)
    assert _report_row(clinical_conn, clinical["report_id"])[0] == "under_review"


def test_the_current_status_copy_of_a_panel_limited_report_stays_within_the_panel(
    linked_run_dir, clinical, service, creds, monkeypatch
):
    _wire(monkeypatch, service)
    s.approve(linked_run_dir, clinical_credentials=creds, clinical_reason=REASON, clinical_url=URL)
    s.refresh_revision(linked_run_dir, clinical_credentials=creds, clinical_url=URL)
    text = _pdf_text(open(os.path.join(linked_run_dir, "report_current.pdf"), "rb").read())
    assert "BRCA1" not in text and "MYH7" in text
