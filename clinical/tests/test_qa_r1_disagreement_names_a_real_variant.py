"""
QA round 1: a 'disagree' reviewer claim must name a real, classified variant of its interpretation.

The final renderer (geper/report/final_render_cli.py::apply_upheld_overrides) understands only the `chrom:pos:ref>alt`
grammar and only variants the run document holds in the nested `{"variant": {...}, "candidate_interpretation": {...}}`
shape. Before `DataAccess._require_disagreement_target_in_document`, a claim naming anything else was accepted, could be
upheld and approved, and then left an approved report that could never be finalised. These tests pin the refusal at the
moment the claim is recorded (DataAccess ValueError, HTTP 400), the matching rule (no 'chr' prefix, case ignored), and the
happy path: an upheld disagreement on a real variant lets the report be approved and finalised by the real renderer.
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import sys
import uuid

import pytest

from clinical import final_report
from clinical.data_access import DataAccess
from clinical.tests import test_w168_review_workflow as _w168
from clinical.tests.test_record_pipeline_result import VCF_TEXT
from clinical.tests.test_w168_review_workflow import (
    _cookie,
    _post,
    _rows,
    approval_body,
    concur,
    http_to_qc_passed,
)

# fixtures, bound as names exactly as test_w168_review_workflow.py binds them
client = _w168.client
clinical_dsn = _w168.clinical_dsn
conn = _w168.conn
dao = _w168.dao
reader = _w168.reader
reset_the_login_throttle = _w168.reset_the_login_throttle
world = _w168.world

KEY = "17:43106534:C>A"
CLASSIFIED = {"acmg_classification": {"classification": "Pathogenic"}}


def _document(*variant_results):
    return {"run_complete": True, "variants": list(variant_results)}


def _variant(chrom="17", pos=43106534, ref="C", alt="A", **rest):
    # BRCA1 is in the ordered test's panel (test_w168_review_workflow.http_to_qc_passed); owner rule: a report is limited to it
    return {"variant": {"chrom": chrom, "pos": pos, "ref": ref, "alt": alt}, "interpretation_result": {"gene_symbol": "BRCA1"}, **rest}


ONE_CLASSIFIED = _document(_variant(candidate_interpretation=CLASSIFIED))


def _draft_with(client, world, reader, tmp_path, document, tag="a"):
    """A draft report whose interpretation holds `document`: the HTTP workflow up to QC, then the pipeline worker's one
    `record_pipeline_result` call (as test_w168_review_workflow.pipeline_step, with this file's document)."""
    flow = http_to_qc_passed(client, world, tag)
    path = tmp_path / f"{tag}-{uuid.uuid4().hex[:8]}.vcf"
    path.write_text(VCF_TEXT, encoding="utf-8")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    system = reader._create_system_session(world[tag]["org_id"])
    recorded = reader.record_pipeline_result(system, uuid.UUID(flow["sample_id"]), str(path), digest, document)
    return {**flow, "report_id": str(recorded.report_id), "interpretation_id": str(recorded.interpretation_id)}


def _record(reader, world, flow, variant_key, tag="a"):
    return reader.record_disagreement_claim(
        world[tag]["interpreter"],
        interpretation_id=uuid.UUID(flow["interpretation_id"]),
        report_id=uuid.UUID(flow["report_id"]),
        variant_key=variant_key,
        new_classification="Likely Benign",
        reason="population frequency",
    )


def _disagree_over_http(client, world, flow, variant_key, tag="a"):
    return _post(
        client,
        _cookie(client, world, "interpreter", tag),
        f"/review/reports/{flow['report_id']}/disagreement",
        {
            "interpretation_id": flow["interpretation_id"],
            "variant_key": variant_key,
            "new_classification": "Likely Benign",
            "reason": "population frequency",
        },
    )


def _claim_count():
    return _rows("SELECT count(*) FROM reviewer_claims")[0][0]


WRONG_FORMATS = [
    "17-abc-C-A",  # the sign-off tool's dash form, but not a position
    "17-43106534-C",  # dash form missing an allele
    "1:1000:A:T",  # a colon where the '>' belongs
    "17:43106534:CA",  # no '>'
    "17:43106534",  # no alleles
    "17:43106534:C>A:extra",  # too many parts
    "17:abc:C>A",  # not a position
    ":43106534:C>A",  # no chromosome
    "17:43106534:>A",  # no reference allele
    "17:43106534:C>",  # no alternate allele
    "",
]


class TestTheKeyMustBeInTheRenderersGrammar:
    @pytest.mark.parametrize("variant_key", WRONG_FORMATS)
    def test_a_key_in_a_wrong_format_is_refused_by_the_data_layer(self, client, world, reader, tmp_path, variant_key):
        flow = _draft_with(client, world, reader, tmp_path, ONE_CLASSIFIED)
        with pytest.raises(ValueError, match="variant_key"):
            _record(reader, world, flow, variant_key)
        assert _claim_count() == 0

    @pytest.mark.parametrize("variant_key", ["17-abc-C-A", "1:1000:A:T", "17:abc:C>A"])
    def test_a_key_in_a_wrong_format_is_a_400_over_http_and_nothing_is_written(
        self, client, world, reader, tmp_path, variant_key
    ):
        flow = _draft_with(client, world, reader, tmp_path, ONE_CLASSIFIED)
        response = _disagree_over_http(client, world, flow, variant_key)
        assert response.status_code == 400, response.text
        assert "variant_key" in response.json()["detail"] and repr(variant_key) in response.json()["detail"]
        assert _claim_count() == 0


class TestTheVariantMustBeInTheDocumentAndClassified:
    @pytest.mark.parametrize(
        "variant_key",
        [
            "17:43106535:C>A",  # one base off
            "17:43106534:C>G",  # another alternate allele
            "17:43106534:T>A",  # another reference allele
            "13:43106534:C>A",  # another chromosome
        ],
    )
    def test_a_well_formed_key_for_a_variant_not_in_the_document_is_refused(
        self, client, world, reader, tmp_path, variant_key
    ):
        flow = _draft_with(client, world, reader, tmp_path, ONE_CLASSIFIED)
        with pytest.raises(ValueError, match="not in this interpretation"):
            _record(reader, world, flow, variant_key)
        assert _claim_count() == 0

    def test_a_well_formed_key_for_a_variant_not_in_the_document_is_a_400_over_http(
        self, client, world, reader, tmp_path
    ):
        flow = _draft_with(client, world, reader, tmp_path, ONE_CLASSIFIED)
        response = _disagree_over_http(client, world, flow, "17:43106535:C>A")
        assert response.status_code == 400, response.text
        assert "not in this interpretation" in response.json()["detail"]
        assert _claim_count() == 0

    def test_a_document_with_no_variants_refuses_every_key(self, client, world, reader, tmp_path):
        flow = _draft_with(client, world, reader, tmp_path, _document())
        with pytest.raises(ValueError, match="not in this interpretation"):
            _record(reader, world, flow, KEY)
        assert _claim_count() == 0

    def test_a_flat_variant_without_the_nested_shape_is_not_matched(self, client, world, reader, tmp_path):
        """The renderer reads `variant_result["variant"]`; a flat row it cannot find must not be accepted either."""
        flat = _document({"chrom": "17", "pos": 43106534, "ref": "C", "alt": "A", "candidate_interpretation": CLASSIFIED})
        flow = _draft_with(client, world, reader, tmp_path, flat)
        with pytest.raises(ValueError, match="not in this interpretation"):
            _record(reader, world, flow, KEY)
        assert _claim_count() == 0

    @pytest.mark.parametrize(
        "variant_result",
        [
            _variant(),  # neither key
            _variant(candidate_interpretation={}),  # present but empty
            _variant(candidate_interpretation=None),
            # resolved by key PRESENCE: an empty candidate_interpretation is not rescued by a clinical_report
            _variant(candidate_interpretation={}, clinical_report=CLASSIFIED),
            _variant(clinical_report={}),
        ],
        ids=["no-classification", "empty", "null", "empty-candidate-beside-clinical-report", "empty-clinical-report"],
    )
    def test_a_variant_with_no_classification_is_refused(self, client, world, reader, tmp_path, variant_result):
        flow = _draft_with(client, world, reader, tmp_path, _document(variant_result))
        with pytest.raises(ValueError, match="no clinical classification"):
            _record(reader, world, flow, KEY)
        assert _claim_count() == 0

    def test_a_variant_with_no_classification_is_a_400_over_http(self, client, world, reader, tmp_path):
        flow = _draft_with(client, world, reader, tmp_path, _document(_variant()))
        response = _disagree_over_http(client, world, flow, KEY)
        assert response.status_code == 400, response.text
        assert "no clinical classification" in response.json()["detail"]
        assert _claim_count() == 0

    def test_a_classification_under_the_clinical_report_alias_is_accepted(self, client, world, reader, tmp_path):
        flow = _draft_with(client, world, reader, tmp_path, _document(_variant(clinical_report=CLASSIFIED)))
        _record(reader, world, flow, KEY)
        assert _claim_count() == 1


class TestMatchingIgnoresTheChrPrefixAndCase:
    @pytest.mark.parametrize(
        "variant_key, stored_chrom",
        [
            ("chr17:43106534:c>a", "17"),
            ("CHR17:43106534:C>A", "17"),
            ("17:43106534:c>A", "chr17"),
            ("chr17:43106534:C>a", "Chr17"),
        ],
    )
    def test_the_key_matches_the_stored_variant(self, client, world, reader, tmp_path, variant_key, stored_chrom):
        document = _document(_variant(chrom=stored_chrom, candidate_interpretation=CLASSIFIED))
        flow = _draft_with(client, world, reader, tmp_path, document)
        _record(reader, world, flow, variant_key)
        (claim,) = [
            c for c in reader.get_reviewer_claims(world["a"]["interpreter"], uuid.UUID(flow["report_id"]))
            if c["claim_type"] == "disagree"
        ]
        assert claim["variant_key"] == variant_key, "the key is stored as the reviewer wrote it"

    def test_the_sign_off_tools_dash_form_is_accepted(self, client, world, reader, tmp_path):
        """review.signoff records its claims as `chrom-pos-ref-alt`; that real path must keep working."""
        flow = _draft_with(client, world, reader, tmp_path, ONE_CLASSIFIED)
        _record(reader, world, flow, "17-43106534-C-A")
        assert _claim_count() == 1

    def test_a_dash_form_key_for_a_variant_not_in_the_document_is_refused(self, client, world, reader, tmp_path):
        flow = _draft_with(client, world, reader, tmp_path, ONE_CLASSIFIED)
        with pytest.raises(ValueError):
            _record(reader, world, flow, "17-43106535-C-A")
        assert _claim_count() == 0

    def test_chr17_lower_case_alleles_match_17_c_a_over_http(self, client, world, reader, tmp_path):
        flow = _draft_with(client, world, reader, tmp_path, ONE_CLASSIFIED)
        response = _disagree_over_http(client, world, flow, "chr17:43106534:c>a")
        assert response.status_code == 201, response.text
        assert _claim_count() == 1


def _real_document():
    """A renderer-shaped run document (the geper sign-off tests' own fixture, from the repository checkout)."""
    checkout_geper = str(pathlib.Path(__file__).resolve().parents[2] / "geper")
    sys.path.insert(0, checkout_geper)
    try:
        from tests.test_signoff import _make_document

        return _make_document()
    finally:
        sys.path.remove(checkout_geper)


@pytest.fixture()
def memory_store(monkeypatch):
    """As test_stab_rpt01_final_report.py: the immutable object store the final artefacts are written to, for every
    DataAccess in the test (the HTTP app's too)."""
    from clinical.artifact_store import InMemoryObjectStore

    store = InMemoryObjectStore()
    monkeypatch.setattr(DataAccess, "_artifact_settings", lambda self: (store, 7))
    return store


def _upheld_and_approved(client, world, reader, flow, variant_key):
    """Concur, disagree on `variant_key`, submit; the Approver acknowledges and upholds it, then approves. All over HTTP."""
    interpreter, approver = _cookie(client, world, "interpreter"), _cookie(client, world, "approver")
    assert concur(client, world, flow).status_code == 201
    disagreement = _disagree_over_http(client, world, flow, variant_key)
    assert disagreement.status_code == 201, disagreement.text
    claim = disagreement.json()["claim_id"]
    assert _post(client, interpreter, f"/review/reports/{flow['report_id']}/submission").status_code == 204
    assert _post(client, approver, f"/review/claims/{claim}/acknowledgement", {"note": "read"}).status_code == 201
    resolved = _post(
        client, approver, f"/review/claims/{claim}/resolution", {"outcome": "claim_upheld", "note": "the evidence holds"}
    )
    assert resolved.status_code == 201, resolved.text
    approved = _post(client, approver, f"/review/reports/{flow['report_id']}/approval", approval_body(flow["report_id"]))
    assert approved.status_code == 204, approved.text
    assert reader.get_report(world["a"]["admin"], uuid.UUID(flow["report_id"]))["state"] == "approved"


class TestTheHappyPath:
    def test_an_upheld_disagreement_on_a_real_variant_lets_the_report_be_approved(self, client, world, reader, tmp_path):
        flow = _draft_with(client, world, reader, tmp_path, ONE_CLASSIFIED)
        _upheld_and_approved(client, world, reader, flow, KEY)

    @pytest.mark.skipif(not final_report.renderer_available(), reason="the geper report tree is not available here")
    def test_an_upheld_disagreement_on_a_real_variant_is_finalised_by_the_real_renderer_with_its_override(
        self, client, world, reader, tmp_path, memory_store
    ):
        """No fake renderer: the upheld claim, named with a 'chr' prefix and lower-case alleles, is applied to the
        variant by apply_upheld_overrides and the signed results carry it."""
        a = world["a"]
        reader.set_clinician_identity(a["admin"], a["approver_id"], "Dr. Ada Approver", "REG-0001", "Test Hospital")
        flow = _draft_with(client, world, reader, tmp_path, _real_document())
        _upheld_and_approved(client, world, reader, flow, "chr17:43106534:c>a")

        record = reader.finalise_report(a["approver"], uuid.UUID(flow["report_id"]))
        data, digest = reader.get_final_report_artifact(a["auditor"], uuid.UUID(flow["report_id"]), "full-pdf")
        assert data.startswith(b"%PDF") and hashlib.sha256(data).hexdigest() == digest == record["full_pdf_sha256"]
        results, _ = reader.get_final_report_artifact(a["auditor"], uuid.UUID(flow["report_id"]), "results-json")
        signed = json.loads(results)
        (overridden,) = [v for v in signed["variants"] if v["variant"]["pos"] == 43106534]
        assert [o["new_classification"] for o in overridden["overrides"]] == ["Likely Benign"]
        assert overridden["overrides"][0]["original_classification"] == "Pathogenic"
        others = [v for v in signed["variants"] if v["variant"]["pos"] != 43106534]
        assert others and all(not v.get("overrides") for v in others), "only the named variant is overridden"

    @pytest.mark.skipif(not final_report.renderer_available(), reason="the geper report tree is not available here")
    def test_a_dash_form_disagreement_is_finalised_by_the_real_renderer(self, client, world, reader, tmp_path, memory_store):
        """The sign-off tool stores `17-43106534-C-A`; the renderer must apply it, not refuse the approved report."""
        a = world["a"]
        reader.set_clinician_identity(a["admin"], a["approver_id"], "Dr. Ada Approver", "REG-0001", "Test Hospital")
        flow = _draft_with(client, world, reader, tmp_path, _real_document())
        _upheld_and_approved(client, world, reader, flow, "17-43106534-C-A")
        reader.finalise_report(a["approver"], uuid.UUID(flow["report_id"]))
        results, _ = reader.get_final_report_artifact(a["auditor"], uuid.UUID(flow["report_id"]), "results-json")
        (overridden,) = [v for v in json.loads(results)["variants"] if v["variant"]["pos"] == 43106534]
        assert [o["new_classification"] for o in overridden["overrides"]] == ["Likely Benign"]
