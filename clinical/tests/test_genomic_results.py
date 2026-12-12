"""
clinical/tests/test_genomic_results.py
──────────────────────────────────────
The clinical service's own minimal validator for `geper-genomic-result/1` documents (clinical/genomic_results.py). No database.

The module may not import `shared/` or `geper/` (the slim image ships neither `shared/` nor most of `geper/`), so its
canonicaliser and vocabularies are re-implementations. THIS FILE MAY import shared (tests do), and does: every vocabulary and
the digest are cross-checked against `shared.genomic_result` on many documents, so the two cannot drift silently.
"""

from __future__ import annotations

import ast
import copy
import json
from pathlib import Path
from typing import Any, Dict

import pytest

from clinical import genomic_results as cg
from shared import genomic_result as gr

SHA = "a" * 64
VS = {"implementation_state": gr.PARTIALLY_IMPLEMENTED, "validation_state": gr.TECHNICALLY_TESTED}
MODULE = Path(cg.__file__)


def performed(**overrides: Any) -> Dict[str, Any]:
    kwargs: Dict[str, Any] = dict(
        analysis_type=gr.COPY_NUMBER_VARIANT,
        performed=True,
        sample_id="S1",
        run_id="R1",
        engine={"name": "test-engine", "version": "0.0.1", "ruleset_version": "test/1"},
        validation_status=VS,
        assembly="GRCh38",
        reference={"name": "GRCh38", "version": "GCA_000001405.15", "assembly": "GRCh38"},
        inputs=[{"role": "calls", "name": "calls.vcf", "sha256": SHA, "size_bytes": 10}],
        completion={"status": gr.COMPLETION_COMPLETED, "attested_by": "caller_manifest"},
        qc={
            "verdict": gr.QC_PASS,
            "metrics": [
                {
                    "name": "mean_coverage_depth",
                    "value": 40.0,
                    "threshold": 30.0,
                    "comparison": ">=",
                    "threshold_source": "laboratory configuration",
                    "verdict": gr.QC_PASS,
                }
            ],
        },
        analysed_scope=[{"kind": "genome", "id": "GRCh38 primary assembly"}],
        findings=[],
        provenance=[{"source": "ClinGen dosage", "status": "version_known", "version": "2026-11-01"}],
        limitations=["synthetic"],
    )
    kwargs.update(overrides)
    return gr.build_document(**kwargs)


def finding(fid: str, status: str, category: str, **extra: Any) -> Dict[str, Any]:
    out = {
        "finding_id": fid,
        "locus": {"chrom": "1", "start": 100, "end": 200},
        "call_status": status,
        "interpretation": {"scheme": "test scheme", "classification": category, "category": category},
        "evidence": [],
    }
    out.update(extra)
    return out


def corpus() -> list:
    """Synthetic documents exercising every JSON shape the canonicaliser must agree on: floats, negative and large integers,
    non-ASCII text, nested objects, empty containers, booleans and nulls, every layer and every section state."""
    docs = [
        performed(),
        performed(findings=[finding("f1", gr.CALL_DETECTED, gr.CATEGORY_POSITIVE)]),
        performed(findings=[finding("f1", gr.CALL_UNCERTAIN, gr.CATEGORY_UNCERTAIN)]),
        performed(qc={"verdict": gr.QC_FAIL, "metrics": [{"name": "depth", "value": 1e-05, "verdict": gr.QC_FAIL}]}),
        performed(
            analysis_type=gr.REPEAT_EXPANSION,
            limitations=["Ünïcödé — limitation ✓", "tab\tand \"quotes\" and \\ backslash"],
            findings=[
                finding(
                    "STR-1",
                    gr.CALL_DETECTED,
                    gr.CATEGORY_BENIGN,
                    raw_record={"repeat_units": 1234567890123, "ratio": -0.3333333333333333, "flags": [True, False, None]},
                )
            ],
        ),
        performed(analysis_type=gr.METHYLATION, sample_id="sample with spaces inside", run_id="run/42:é"),
    ]
    for layer in gr.ANALYSIS_TYPES:
        docs.append(gr.not_tested_document(layer, sample_id="S9", run_id="R9", reason="assay not ordered", validation_status=VS))
    return docs


class TestTheCanonicaliserIsTheSharedOne:
    def test_the_digest_matches_shared_document_digest_on_every_document(self):
        docs = corpus()
        assert len(docs) >= 12
        for doc in docs:
            assert cg.document_digest(doc) == gr.document_digest(doc) == doc["digest_sha256"]

    def test_the_canonical_bytes_are_byte_identical_to_the_shared_canonicaliser(self):
        from shared.caller_manifest import _canonical

        for doc in corpus():
            assert cg.canonical_json(doc) == _canonical(doc)

    def test_a_json_round_trip_like_the_database_s_does_not_change_the_digest(self):
        """The document is stored as JSONB and read back through json.loads: key order and whitespace are not preserved, so the
        digest must not depend on them (sort_keys and fixed separators)."""
        for doc in corpus():
            reloaded = json.loads(json.dumps(doc, indent=2, ensure_ascii=False))
            assert cg.document_digest(reloaded) == doc["digest_sha256"]
            assert cg.validate_document(reloaded) == []

    def test_the_vocabularies_are_the_shared_ones(self):
        assert cg.SCHEMA_VERSION == gr.SCHEMA_VERSION
        assert cg.ANALYSIS_TYPES == gr.ANALYSIS_TYPES
        assert cg.SECTION_STATES == gr.SECTION_STATES
        assert cg.VALIDATION_STATES == gr.VALIDATION_STATES
        assert cg.CLINICALLY_VALIDATED == gr.CLINICALLY_VALIDATED
        assert cg.SMALL_VARIANT == gr.SMALL_VARIANT

    def test_the_vocabularies_are_the_database_s(self):
        sql = (MODULE.parent / "migrations" / "0026_genomic_result_documents.sql").read_text(encoding="utf-8")
        for word in cg.ANALYSIS_TYPES + cg.SECTION_STATES + cg.VALIDATION_STATES + (cg.SCHEMA_VERSION,):
            assert f"'{word}'" in sql, word


class TestTheValidator:
    def test_every_shared_valid_document_is_accepted(self):
        for doc in corpus():
            assert gr.validate_document(doc) == []
            assert cg.validate_document(doc) == []

    @pytest.mark.parametrize(
        "mutate, reason",
        [
            (lambda d: d.update(schema_version="geper-genomic-result/2"), "schema_version_unsupported"),
            (lambda d: d.update(analysis_type="karyotype"), "analysis_type_unknown"),
            (lambda d: d.update(sample_id=""), "sample_id_missing_or_malformed"),
            (lambda d: d.update(sample_id=" padded"), "sample_id_missing_or_malformed"),
            (lambda d: d.update(run_id="r" * 201), "run_id_missing_or_malformed"),
            (lambda d: d.pop("analysis_id"), "analysis_id_missing_or_malformed"),
            (lambda d: d.update(performed="yes"), "performed_not_boolean"),
            (lambda d: d.update(section_state="clear"), "section_state_unknown"),
            (lambda d: d.update(section_state="not_tested"), "section_state_contradicts_performed"),
            (lambda d: d.update(validation_status={"validation_state": "approved"}), "validation_state_unknown"),
            (lambda d: d.update(validation_status=None), "validation_state_unknown"),
            (lambda d: d.update(findings={}), "findings_not_a_list"),
            (lambda d: d.update(section_state_reasons="x"), "section_state_reasons_not_a_list"),
            (lambda d: d.update(digest_sha256="A" * 64), "digest_missing_or_malformed"),
            (lambda d: d.pop("digest_sha256"), "digest_missing_or_malformed"),
            (lambda d: d["limitations"].append("an edit after sealing"), "digest_mismatch"),
            (lambda d: d["qc"]["metrics"][0].update(value=float("nan")), "non_finite_number"),
            (lambda d: d["limitations"].append("nul\x00inside"), "nul_character"),
        ],
    )
    def test_a_defective_document_is_refused_with_its_reason(self, mutate, reason):
        doc = copy.deepcopy(performed())
        mutate(doc)
        assert reason in cg.validate_document(doc)

    def test_a_not_tested_document_that_claims_a_state_is_refused(self):
        doc = gr.not_tested_document(gr.RNA, sample_id="S", run_id="R", reason="not ordered", validation_status=VS)
        doc["section_state"] = "negative"
        doc["digest_sha256"] = cg.document_digest(doc)  # re-sealed: the digest alone cannot catch it
        assert "section_state_contradicts_performed" in cg.validate_document(doc)

    def test_a_non_mapping_is_refused(self):
        assert cg.validate_document([1, 2]) == ["document_not_a_mapping"]
        assert cg.validate_document(None) == ["document_not_a_mapping"]

    def test_the_reasons_never_echo_document_content(self):
        doc = copy.deepcopy(performed(sample_id="PATIENT-NAME-LIKE-TEXT"))
        doc["limitations"].append("SECRET-LOOKING-TEXT")
        reasons = cg.validate_document(doc)
        assert reasons == ["digest_mismatch"]
        assert not any("SECRET" in r or "PATIENT" in r for r in reasons)

    def test_envelope_names_the_stored_columns(self):
        doc = performed()
        assert cg.envelope(doc) == {
            "analysis_type": "copy_number_variant",
            "schema_version": "geper-genomic-result/1",
            "pipeline_sample_id": "S1",
            "pipeline_run_id": "R1",
            "section_state": doc["section_state"],
            "validation_state": "technically_tested",
            "digest_sha256": doc["digest_sha256"],
        }


class TestTheResearchUseOnlyRule:
    @pytest.mark.parametrize("layer", [t for t in cg.ANALYSIS_TYPES if t != "small_variant"])
    @pytest.mark.parametrize("state", ["not_validated", "technically_tested", "analytically_validated"])
    def test_every_new_layer_short_of_clinical_validation_is_research_use_only(self, layer, state):
        assert cg.research_use_only(layer, state) is True

    @pytest.mark.parametrize("layer", cg.ANALYSIS_TYPES)
    def test_a_clinically_validated_layer_is_not(self, layer):
        assert cg.research_use_only(layer, "clinically_validated") is False

    @pytest.mark.parametrize("state", cg.VALIDATION_STATES)
    def test_the_small_variant_layer_keeps_its_existing_reporting_basis(self, state):
        assert cg.research_use_only("small_variant", state) is False


class TestTheModuleStandsAlone:
    def test_it_imports_only_the_standard_library(self):
        """The slim image ships clinical/ without shared/: an import of shared or geper here would fail at runtime there."""
        tree = ast.parse(MODULE.read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add((node.module or "").split(".")[0])
        assert imported <= {"__future__", "hashlib", "json", "math", "typing"}, imported
