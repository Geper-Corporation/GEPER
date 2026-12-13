"""
OWNER RULE (Dec 13, "use panel genes"): when variants outside the ordered panel were left out of a report, the patient summary's
small-variant line states the result of the panel's variants, worked out exactly as the signed report's findings classification
is recomputed, instead of "a result for this area cannot be given". The engine's state (computed over every variant, so possibly
from a gene outside the panel) is never shown, a run-level `unavailable` stays, a negative is stated only when the negative-result
pathway established one, and an upheld disagreement still wins ("your doctor is reviewing this result").

The clinical service mirrors two rules it cannot import (geper/report/findings_classification.py::classify_findings and
shared/genomic_result.py::small_variant_section_state); the parity tests below hold the mirrors to the originals.
"""
# ruff: noqa: F811

import importlib.util
import itertools
import pathlib

import pytest

from clinical import panel_scope
from clinical import patient_summary as ps
from clinical.tests.test_owner_rule_report_ordered_panel_only import (  # noqa: F401  (fixtures)
    CARDIAC,
    _chain,
    _report,
    conn,
    dao,
    org_a,
    people,
    session_a,
)
from shared import genomic_result as gr

ROOT = pathlib.Path(__file__).resolve().parents[2]


def _load(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _v(gene, classification):
    """A variant result in the shape the engine writes (what classify_findings reads)."""
    v = {
        "variant": {"chrom": "17" if gene == "BRCA1" else "14", "pos": 100 + len(str(classification)), "ref": "C", "alt": "T"},
        "interpretation_result": {"gene_symbol": gene},
    }
    if classification is not None:
        v["interpretation"] = {"acmg_evaluation": {"classification": classification}}
    return v


CLASSES = ("Pathogenic", "Likely Pathogenic", "Uncertain Significance", "Benign", "Likely Benign", None, "Made Up")


# ── the mirrors hold to the originals ────────────────────────────────────────────────────────────────────────────────────


def test_the_findings_category_is_the_one_the_final_render_writes():
    fc = _load("fc_original", "geper/report/findings_classification.py")
    contexts = [
        {},
        {"qc_assessment": {"overall": "fail"}},
        {"qc_assessment": {"overall": "pass"}},
        {"run_status": {"status": "degraded"}},
        {"vcf_calls_not_assessed": {"total": 2}},
        {"vcf_calls_not_assessed": {"total": 0}},
        {"negative_result": {"outcome": "no_reportable_variants"}},
        {"negative_result": {"outcome": "qc_failed"}},
        {"negative_result": {"outcome": "analysis_incomplete", "qc": {"overall": "fail"}}},
    ]
    variant_sets = [()] + [c for n in (1, 2) for c in itertools.combinations_with_replacement(CLASSES, n)]
    for context, classes in itertools.product(contexts, variant_sets):
        document = dict(context, variants=[_v("MYH7", c) for c in classes])
        negative = document.get("negative_result") or {}
        expected = fc.classify_findings(
            document["variants"],
            qc_assessment=document.get("qc_assessment") or negative.get("qc"),
            run_status=document.get("run_status"),
            negative_outcome=negative.get("outcome"),
            calls_not_assessed=document.get("vcf_calls_not_assessed"),
        )["category"]
        assert panel_scope.panel_findings_category(document) == expected, (context, classes)


def test_the_layer_state_of_a_category_is_the_adapter_s():
    categories = (
        "qc_failed", "analysis_incomplete", "pathogenic_or_likely_pathogenic", "mixed_pathogenic_and_vus", "vus_only",
        "insufficient_evidence", "no_reportable_findings", "no_findings", "something_else", None,
    )
    outcomes = ("no_variants_in_validated_scope", "no_reportable_variants", "qc_failed", "not_negative", None)
    for category, outcome in itertools.product(categories, outcomes):
        assert panel_scope.small_variant_state_from_category(category, outcome) == gr.small_variant_section_state(category, outcome)[0]


def test_the_final_render_recomputes_with_the_calls_not_assessed():
    """A panel-limited run with no-calls is never read as negative-eligible in the signed report (RULE: a no-call is never a
    negative), so the PDF and the summary agree."""
    source = (ROOT / "geper" / "report" / "final_render_cli.py").read_text()
    assert 'calls_not_assessed=document.get("vcf_calls_not_assessed")' in source


# ── the pure rule ────────────────────────────────────────────────────────────────────────────────────────────────────────


class TestThePanelState:
    def test_the_panel_s_variants_decide(self):
        scoped = {"variants": [_v("MYH7", "Uncertain Significance")]}
        assert panel_scope.panel_small_variant_state(scoped, "positive") == "uncertain"
        assert panel_scope.panel_small_variant_state({"variants": [_v("MYH7", "Pathogenic")]}, "uncertain") == "positive"

    def test_a_negative_needs_the_negative_pathway(self):
        benign = {"variants": [_v("MYH7", "Benign")]}
        assert panel_scope.panel_small_variant_state(benign, "positive") == "unavailable"
        established = dict(benign, negative_result={"outcome": "no_reportable_variants"})
        assert panel_scope.panel_small_variant_state(established, "negative") == "negative"
        no_calls = dict(established, vcf_calls_not_assessed={"total": 1})
        assert panel_scope.panel_small_variant_state(no_calls, "negative") == "unavailable"

    @pytest.mark.parametrize("engine_state", ["unavailable", "not_tested"])
    def test_a_run_level_engine_state_stays(self, engine_state):
        assert panel_scope.panel_small_variant_state({"variants": [_v("MYH7", "Pathogenic")]}, engine_state) == engine_state

    @pytest.mark.parametrize("document", [None, {}, {"variants": "x"}])
    def test_an_unreadable_document_fails_closed(self, document):
        assert panel_scope.panel_small_variant_state(document, "positive") == "unavailable"


class TestTheSummaryBody:
    DOC = [("small_variant", "positive", "technically_tested"), ("copy_number_variant", "positive", "clinically_validated")]

    def _state(self, body, layer="small_variant"):
        return [i for i in body["items"] if i["analysis_type"] == layer][0]["state"]

    def test_the_panel_state_replaces_the_engine_state(self):
        body = ps.build_summary(self.DOC, panel_states={"small_variant": "uncertain"})
        assert self._state(body) == "uncertain"
        assert self._state(body, "copy_number_variant") == "positive"
        assert ps.is_well_formed(body)

    def test_withheld_and_doctor_review_win_over_it(self):
        assert self._state(ps.build_summary(self.DOC, withheld=("small_variant",), panel_states={"small_variant": "negative"})) == "unavailable"
        body = ps.build_summary(self.DOC, under_doctor_review=("small_variant",), panel_states={"small_variant": "negative"})
        assert self._state(body) == "doctor_review"

    def test_it_still_passes_the_clinical_validation_rule(self):
        body = ps.build_summary([("copy_number_variant", "positive", "technically_tested")], panel_states={"copy_number_variant": "negative"})
        assert self._state(body, "copy_number_variant") == "unavailable"


# ── the server ───────────────────────────────────────────────────────────────────────────────────────────────────────────

# The QA case: a cardiac panel order whose run found a BRCA1 pathogenic variant (left out) and a MYH7 VUS (reported).
DOCUMENT = {
    "run_complete": True,
    "variant_count": 2,
    "variants": [_v("MYH7", "Uncertain Significance"), _v("BRCA1", "Pathogenic")],
    "findings_classification": {"category": "mixed_pathogenic_and_vus"},
}


def _record_small_variant_layer(dao, conn, session_a, interp, genes):
    from clinical.tests.test_genomic_result_storage import _layer_document

    _patient, sample_id, run_id = _chain(conn, interp)
    findings = [
        {
            "finding_id": f"f{n}",
            "locus": {"gene": gene},
            "call_status": gr.CALL_DETECTED,
            "interpretation": {"category": category, "scheme": "ACMG/AMP 2015"},
        }
        for n, (gene, category) in enumerate(genes)
    ]
    doc = _layer_document(gr.SMALL_VARIANT, str(sample_id), findings=findings)
    dao.record_genomic_result_documents(dao._create_system_session(session_a.org_id), run_id, [doc])
    conn.commit()
    return doc


def _summary_state(dao, people, report):
    body = dao.get_report_patient_summary(people["approver"], report)["body"]
    return [i for i in body["items"] if i["analysis_type"] == "small_variant"][0]["state"]


class TestTheServer:
    def test_the_summary_states_the_panel_s_result_not_unavailable(self, dao, conn, session_a, people):
        interp, report, _t = _report(dao, conn, session_a, people, DOCUMENT)
        layer = _record_small_variant_layer(
            dao, conn, session_a, interp, [("MYH7", gr.CATEGORY_UNCERTAIN), ("BRCA1", gr.CATEGORY_POSITIVE)]
        )
        assert layer["section_state"] == "positive"  # the engine's state comes from the BRCA1 finding
        assert _summary_state(dao, people, report) == "uncertain"

    def test_a_pathogenic_panel_variant_is_still_positive(self, dao, conn, session_a, people):
        document = dict(DOCUMENT, variants=[_v("MYH7", "Pathogenic"), _v("BRCA1", "Uncertain Significance")])
        interp, report, _t = _report(dao, conn, session_a, people, document)
        _record_small_variant_layer(dao, conn, session_a, interp, [("MYH7", gr.CATEGORY_POSITIVE), ("BRCA1", gr.CATEGORY_UNCERTAIN)])
        assert _summary_state(dao, people, report) == "positive"

    def test_a_benign_panel_without_an_established_negative_is_not_called_negative(self, dao, conn, session_a, people):
        document = dict(DOCUMENT, variants=[_v("MYH7", "Benign"), _v("BRCA1", "Pathogenic")])
        interp, report, _t = _report(dao, conn, session_a, people, document)
        _record_small_variant_layer(dao, conn, session_a, interp, [("BRCA1", gr.CATEGORY_POSITIVE)])
        assert _summary_state(dao, people, report) == "unavailable"

    def test_a_report_wholly_in_the_panel_keeps_the_engine_state(self, dao, conn, session_a, people):
        document = {"run_complete": True, "variant_count": 1, "variants": [_v("MYH7", "Uncertain Significance")]}
        interp, report, _t = _report(dao, conn, session_a, people, document)
        _record_small_variant_layer(dao, conn, session_a, interp, [("MYH7", gr.CATEGORY_POSITIVE)])
        assert _summary_state(dao, people, report) == "positive"

    def test_another_layer_outside_the_panel_is_still_withheld(self, dao, conn, session_a, people):
        from clinical.tests.test_genomic_result_storage import _layer_document

        interp, report, _t = _report(dao, conn, session_a, people, DOCUMENT)
        _record_small_variant_layer(dao, conn, session_a, interp, [("MYH7", gr.CATEGORY_UNCERTAIN)])
        _patient, sample_id, run_id = _chain(conn, interp)
        finding = {
            "finding_id": "c1",
            "locus": {"gene": "BRCA1"},
            "call_status": gr.CALL_DETECTED,
            "interpretation": {"category": gr.CATEGORY_POSITIVE, "scheme": "ACMG/AMP 2015"},
        }
        cnv = _layer_document(gr.COPY_NUMBER_VARIANT, str(sample_id), findings=[finding])
        dao.record_genomic_result_documents(dao._create_system_session(session_a.org_id), run_id, [cnv])
        conn.commit()
        body = dao.get_report_patient_summary(people["approver"], report)["body"]
        states = {i["analysis_type"]: i["state"] for i in body["items"]}
        assert states == {"small_variant": "uncertain", "copy_number_variant": "unavailable"}
