"""
OWNER RULE (QA: the gene panel on a test order was never applied, so a BRCA1 finding was reported on a cardiac panel order):
a report is limited to the genes of the ORDERED panel. A finding in any other gene is not reported -- not in the document the
signer reads and approves, not in the signed results JSON / PDFs the server renders (which is all a LIMS may export), and not on
the patient portal -- until a consent for secondary findings exists (none does). The stored run document and its calls are never
changed: only what is reported is filtered. An order whose test lists no gene is refused, never reported whole.

Real database and real roles; the renderer is the counting fake of test_stab_rpt01_final_report, so the payload the renderer
would print is what is checked.
"""
# pytest fixtures are imported from the module that defines them (the repo-wide idiom); F811 is the idiom, not a defect.
# ruff: noqa: F811

import json

import pytest

from clinical import panel_scope
from clinical.panel_scope import PanelNotRecordedError
from clinical.report_binding import binding_canonical, document_binding_sha256
from clinical.tests.test_phase_6_approval_release import (  # noqa: F401  (fixtures)
    _make_interpretation,
    conn,
    dao,
    org_a,
    session_a,
)
from clinical.tests.test_stab_founder_batch2_two_person import _prepared_report, _user_with
from clinical.tests.test_stab_rpt01_final_report import fake, memory_store  # noqa: F401  (fixtures)

CARDIAC = ("MYH7", "TNNT2")


def _variant(pos, gene, classification="Pathogenic"):
    v = {
        "variant": {"chrom": "17" if gene == "BRCA1" else "14", "pos": pos, "ref": "C", "alt": "T"},
        "candidate_interpretation": {"acmg_classification": {"classification": classification}},
    }
    if gene is not None:
        v["interpretation_result"] = {"gene_symbol": gene}
    return v


IN_PANEL = _variant(23412345, "MYH7")
SECONDARY = _variant(43106534, "BRCA1")  # the QA case: BRCA1 on a cardiac panel order
NO_GENE = _variant(99999, None)  # intergenic / unannotated: cannot be shown to be in the panel

MIXED_DOCUMENT = {
    "run_complete": True,
    "variant_count": 3,
    "variants": [IN_PANEL, SECONDARY, NO_GENE],
    "findings_classification": {"category": "pathogenic_or_likely_pathogenic", "vus_variants": [{"gene": "BRCA1"}]},
}
PANEL_ONLY_DOCUMENT = {"run_complete": True, "variant_count": 1, "variants": [IN_PANEL]}


def _test_name(conn, interpretation_id):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT t.test_id FROM interpretations i JOIN vcfs v ON v.id = i.vcf_id JOIN sequencing_runs q ON q.id = v.sequencing_run_id "
            "JOIN samples s ON s.sample_id = q.sample_id JOIN orders o ON o.order_id = s.order_id JOIN tests t ON t.test_id = o.test_id "
            "WHERE i.id = %s",
            (interpretation_id,),
        )
        test_id = cur.fetchone()[0]
        cur.execute("UPDATE tests SET name = 'Cardiomyopathy panel' WHERE test_id = %s", (test_id,))
    conn.commit()
    return test_id


def _stored_document(conn, interpretation_id):
    with conn.cursor() as cur:
        cur.execute("SELECT run_document FROM interpretations WHERE id = %s", (interpretation_id,))
        doc = cur.fetchone()[0]
    conn.commit()
    return json.loads(doc) if isinstance(doc, str) else doc


@pytest.fixture()
def people(dao, session_a, org_a):
    interpreter = _user_with(dao, session_a, org_a, "interp-panel@org-a.test", "Interpreter")
    approver = _user_with(dao, session_a, org_a, "approver-panel@org-a.test", "Approver")
    dao.set_clinician_identity(session_a, approver.user_id, "Dr. Panel Approver", "REG-0042", "Test Hospital")
    return {"interpreter": interpreter, "approver": approver, "admin": session_a}


def _report(dao, conn, session_a, people, document, panel=CARDIAC):
    interp = _make_interpretation(dao, conn, session_a, run_document=document, panel=panel)
    test_id = _test_name(conn, interp)
    report = _prepared_report(dao, conn, session_a, people["interpreter"], interp)
    return interp, report, test_id


# ── the pure rule ──────────────────────────────────────────────────────────────────────────────────────────────────────────


class TestThePureRule:
    def test_only_the_panel_variants_are_kept_and_the_input_is_not_changed(self):
        before = json.dumps(MIXED_DOCUMENT, sort_keys=True)
        scoped, removed = panel_scope.scope_run_document(MIXED_DOCUMENT, ["myh7", "TNNT2"])  # case-insensitive
        assert removed is True
        assert [v["interpretation_result"]["gene_symbol"] for v in scoped["variants"]] == ["MYH7"]
        assert scoped["variant_count"] == 1
        # the engine's run-level blocks described every variant (here: a BRCA1 VUS list): they go with the left-out variants
        assert "findings_classification" not in scoped
        assert json.dumps(MIXED_DOCUMENT, sort_keys=True) == before

    def test_a_document_wholly_in_the_panel_is_returned_unchanged(self):
        scoped, removed = panel_scope.scope_run_document(PANEL_ONLY_DOCUMENT, CARDIAC)
        assert removed is False and scoped is PANEL_ONLY_DOCUMENT

    def test_a_variant_whose_gene_fields_disagree_is_not_reported(self):
        mixed = _variant(1, "MYH7")
        mixed["variant"]["gene"] = "BRCA1"
        assert not panel_scope.variant_in_panel(mixed, panel_scope.normalise_panel(CARDIAC))

    @pytest.mark.parametrize("genes", [(), [], ["", "  "]])
    def test_no_panel_is_refused_never_read_as_every_gene(self, genes):
        with pytest.raises(PanelNotRecordedError, match="lists no genes"):
            panel_scope.scope_run_document(MIXED_DOCUMENT, genes)

    def test_a_layer_is_reportable_only_when_every_finding_names_panel_genes(self):
        assert panel_scope.layer_reportable_within_panel({"findings": []}, CARDIAC)
        assert panel_scope.layer_reportable_within_panel({"findings": [{"locus": {"gene": "MYH7"}}]}, CARDIAC)
        assert not panel_scope.layer_reportable_within_panel({"findings": [{"locus": {"gene": "BRCA1"}}]}, CARDIAC)
        assert not panel_scope.layer_reportable_within_panel({"findings": [{"locus": {"chrom": "17"}}]}, CARDIAC)  # no gene
        assert not panel_scope.layer_reportable_within_panel({"findings": [{"genes": ["MYH7", "BRCA1"]}]}, CARDIAC)

    def test_the_scope_statement_names_the_panel_and_no_finding(self):
        block = panel_scope.report_scope_block("t-1", "Cardiomyopathy panel", list(CARDIAC))
        assert block["kind"] == "ordered_panel" and block["genes"] == ["MYH7", "TNNT2"]
        assert "Cardiomyopathy panel" in block["statement"] and "not reported" in block["statement"]
        assert "BRCA1" not in json.dumps(block)


# ── the document the signer reads and approves ───────────────────────────────────────────────────────────────────────────


class TestTheReviewDocument:
    def test_the_signer_reads_only_the_panel_and_the_hash_binds_that_document(self, dao, conn, session_a, people):
        interp, report, test_id = _report(dao, conn, session_a, people, MIXED_DOCUMENT)
        doc = dao.read_report_document(people["approver"], report)
        reviewed = json.loads(doc["document_canonical"])
        assert [v["variant"]["pos"] for v in reviewed["variants"]] == [IN_PANEL["variant"]["pos"]]
        assert "BRCA1" not in doc["document_canonical"]
        assert doc["report_scope"]["test_name"] == "Cardiomyopathy panel"
        assert doc["report_scope"]["test_id"] == str(test_id)
        assert doc["document_sha256"] == dao.get_report_document_sha256(people["approver"], report)
        # a sign-off prepared from the WHOLE document (one that would print BRCA1) does not bind and is refused
        whole = document_binding_sha256(MIXED_DOCUMENT)
        assert whole != doc["document_sha256"]
        from clinical.data_access import ReportBindingMismatchError

        with pytest.raises(ReportBindingMismatchError):
            dao.approve_report(people["approver"], report, document_sha256=whole)
        dao.approve_report(people["approver"], report, document_sha256=doc["document_sha256"])
        # the stored document and its calls are untouched: only reporting is filtered
        assert _stored_document(conn, interp) == MIXED_DOCUMENT

    def test_a_report_wholly_in_the_panel_binds_exactly_as_before(self, dao, conn, session_a, people):
        _interp, report, _t = _report(dao, conn, session_a, people, PANEL_ONLY_DOCUMENT)
        doc = dao.read_report_document(people["approver"], report)
        assert doc["document_canonical"] == binding_canonical(PANEL_ONLY_DOCUMENT)
        assert doc["document_sha256"] == document_binding_sha256(PANEL_ONLY_DOCUMENT)

    def test_a_disagreement_cannot_name_a_variant_outside_the_panel(self, dao, conn, session_a, people):
        interp, report, _t = _report(dao, conn, session_a, people, MIXED_DOCUMENT)
        with pytest.raises(ValueError, match="not in this interpretation's results"):
            dao.record_disagreement_claim(people["interpreter"], interp, report, "17:43106534:C>T", "Benign", "secondary")
        assert dao.record_disagreement_claim(people["interpreter"], interp, report, "14:23412345:C>T", "Likely Pathogenic", "x")


# ── the final signed report (results JSON + both PDFs; the only thing a LIMS may export) ─────────────────────────────────


class TestTheFinalReport:
    def test_the_renderer_is_given_only_the_panel_and_the_scope_statement(self, dao, conn, session_a, people, fake):
        interp, report, test_id = _report(dao, conn, session_a, people, MIXED_DOCUMENT)
        dao.approve_report(people["approver"], report)
        record = dao.finalise_report(people["approver"], report)
        (payload,) = fake.calls
        assert [v["interpretation_result"]["gene_symbol"] for v in payload["document"]["variants"]] == ["MYH7"]
        assert "BRCA1" not in json.dumps(payload["document"])
        assert payload["report_scope"]["kind"] == "ordered_panel"
        assert payload["report_scope"]["test_name"] == "Cardiomyopathy panel"
        assert payload["report_scope"]["genes"] == list(CARDIAC)
        assert payload["recompute_findings_classification"] is True
        # the recorded pre-sign-off hash is that of the document the report was rendered from
        assert record["document_sha256"] == document_binding_sha256(payload["document"])
        assert _stored_document(conn, interp) == MIXED_DOCUMENT

    def test_a_report_wholly_in_the_panel_is_rendered_from_the_stored_document(self, dao, conn, session_a, people, fake):
        _interp, report, _t = _report(dao, conn, session_a, people, PANEL_ONLY_DOCUMENT)
        dao.approve_report(people["approver"], report)
        dao.finalise_report(people["approver"], report)
        (payload,) = fake.calls
        assert payload["document"] == PANEL_ONLY_DOCUMENT
        assert "recompute_findings_classification" not in payload
        assert payload["report_scope"]["genes"] == list(CARDIAC)


# ── an order whose test lists no gene: fail closed ───────────────────────────────────────────────────────────────────────


class TestNoPanelRecorded:
    def test_nothing_is_reported_for_an_order_whose_test_lists_no_gene(self, dao, conn, session_a, people, fake):
        _interp, report, _t = _report(dao, conn, session_a, people, MIXED_DOCUMENT, panel=())
        with pytest.raises(PanelNotRecordedError, match="cannot be limited to the ordered panel"):
            dao.read_report_document(people["approver"], report)
        with pytest.raises(PanelNotRecordedError):
            dao.get_report_document_sha256(people["approver"], report)
        dao.approve_report(people["approver"], report)  # approval seals the stored inputs; nothing is rendered or delivered yet
        with pytest.raises(PanelNotRecordedError):
            dao.finalise_report(people["approver"], report)
        assert fake.calls == []
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM report_final_artifacts WHERE report_id = %s", (report,))
            assert cur.fetchone()[0] == 0
        conn.commit()


# ── the clinician's genome views (the ordering doctor reads them too) ────────────────────────────────────────────────────


def _chain(conn, interpretation_id):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT o.patient_id, s.sample_id, q.id FROM interpretations i JOIN vcfs v ON v.id = i.vcf_id "
            "JOIN sequencing_runs q ON q.id = v.sequencing_run_id JOIN samples s ON s.sample_id = q.sample_id "
            "JOIN orders o ON o.order_id = s.order_id WHERE i.id = %s",
            (interpretation_id,),
        )
        row = cur.fetchone()
    conn.commit()
    return row


class TestTheClinicianGenomeViews:
    def test_the_small_variant_read_shows_only_the_panel(self, dao, conn, session_a, people):
        interp, _rep, _t = _report(dao, conn, session_a, people, MIXED_DOCUMENT)
        patient_id, _sample, _run = _chain(conn, interp)
        (entry,) = dao.list_patient_genome_analyses(people["approver"], patient_id)
        assert [v["interpretation_result"]["gene_symbol"] for v in entry["run_document"]["variants"]] == ["MYH7"]
        assert "BRCA1" not in json.dumps(entry["run_document"])
        assert _stored_document(conn, interp) == MIXED_DOCUMENT

    def test_the_small_variant_read_refuses_an_order_with_no_panel(self, dao, conn, session_a, people):
        interp, _rep, _t = _report(dao, conn, session_a, people, MIXED_DOCUMENT, panel=())
        patient_id, _sample, _run = _chain(conn, interp)
        with pytest.raises(PanelNotRecordedError):
            dao.list_patient_genome_analyses(people["approver"], patient_id)

    def test_a_layer_document_outside_the_panel_is_withheld(self, dao, conn, session_a, people):
        from shared import genomic_result as gr
        from clinical.tests.test_genomic_result_storage import _layer_document

        interp, _rep, _t = _report(dao, conn, session_a, people, PANEL_ONLY_DOCUMENT)
        patient_id, sample_id, run_id = _chain(conn, interp)
        finding = {
            "finding_id": "f1",
            "locus": {"gene": "BRCA1"},
            "call_status": gr.CALL_DETECTED,
            "interpretation": {"category": gr.CATEGORY_POSITIVE, "scheme": "ACMG/AMP 2015"},
        }
        doc = _layer_document(gr.COPY_NUMBER_VARIANT, str(sample_id), findings=[finding])
        dao.record_genomic_result_documents(dao._create_system_session(session_a.org_id), run_id, [doc])
        conn.commit()
        (entry,) = dao.get_patient_genomic_results(people["approver"], patient_id, gr.COPY_NUMBER_VARIANT)
        assert entry["integrity_verified"] is True
        assert entry["withheld_outside_ordered_panel"] is True and entry["document"] is None


def test_a_negative_result_block_is_kept_when_variants_are_left_out():
    negative = dict(MIXED_DOCUMENT, negative_result={"outcome": "no_reportable_variants", "clearance_statement": "not a clearance"})
    scoped, removed = panel_scope.scope_run_document(negative, CARDIAC)
    assert removed is True and scoped["negative_result"] == negative["negative_result"]
    assert "findings_classification" not in scoped


def test_the_panel_scope_the_final_render_writes_does_not_change_the_binding():
    """The final render writes `report_scope` into the signed JSON; recording what was presented hashes that JSON, so the binding
    must ignore it (in both copies of the binding), or a signed report could never record its presented artefacts."""
    import importlib.util
    import pathlib

    spec = importlib.util.spec_from_file_location(
        "tool_report_binding", pathlib.Path(__file__).resolve().parents[2] / "geper" / "review" / "report_binding.py"
    )
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    tool_binding_sha256 = tool.document_binding_sha256

    document = {"assembly": "GRCh38", "variants": [_variant(1, "MYH7")], "variant_count": 1}
    signed = json.loads(json.dumps(document))
    signed["report_scope"] = panel_scope.report_scope_block("t-1", "Cardiomyopathy panel", list(CARDIAC))
    assert document_binding_sha256(signed) == document_binding_sha256(document)
    assert tool_binding_sha256(signed) == tool_binding_sha256(document) == document_binding_sha256(document)


def test_the_sign_off_tool_limits_a_document_to_the_panel_exactly_as_the_server_does():
    """`geper/review/report_panel_scope.py` is the sign-off tool's copy of `scope_run_document` (the tool never imports this
    package): the approval it sends binds only when both give the same document."""
    import importlib.util
    import pathlib

    spec = importlib.util.spec_from_file_location(
        "tool_report_panel_scope", pathlib.Path(__file__).resolve().parents[2] / "geper" / "review" / "report_panel_scope.py"
    )
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    assert tool.DERIVED_RUN_BLOCKS == panel_scope.DERIVED_RUN_BLOCKS
    documents = [
        MIXED_DOCUMENT,
        PANEL_ONLY_DOCUMENT,
        {"variants": []},
        {"assembly": "GRCh38"},
        {"variants": [{"variant": {"gene": "myh7"}}, {"interpretation": {"gene": "BRCA1"}}, {}], "variant_count": 3},
        dict(MIXED_DOCUMENT, negative_result={"outcome": "no_reportable_variants"}),
    ]
    for document in documents:
        for genes in (CARDIAC, ("brca1",), ("MYH7", " ", "TNNT2")):
            expected, removed = panel_scope.scope_run_document(document, genes)
            got, tool_removed = tool.scope_run_document(document, genes)
            assert (got, tool_removed) == (expected, removed)
            assert document_binding_sha256(dict(got)) == document_binding_sha256(dict(expected))
    with pytest.raises(ValueError):
        tool.scope_run_document(MIXED_DOCUMENT, ())
