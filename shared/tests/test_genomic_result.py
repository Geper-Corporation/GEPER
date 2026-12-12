"""shared/genomic_result.py: the five section states, the fail-closed negative rule, and document validation.

Synthetic documents only (no patient data). Each test states the property it protects.
"""

from __future__ import annotations

import copy
from typing import Any, Dict

import pytest

from shared import genomic_result as gr

SHA = "a" * 64
VS = {"implementation_state": gr.PARTIALLY_IMPLEMENTED, "validation_state": gr.TECHNICALLY_TESTED}


def _complete(**overrides: Any) -> Dict[str, Any]:
    """Keyword arguments for a performed analysis in which every fact a negative needs is established."""
    kwargs: Dict[str, Any] = dict(
        analysis_type=gr.COPY_NUMBER_VARIANT,
        performed=True,
        sample_id="S1",
        run_id="R1",
        engine={"name": "test-engine", "version": "0.0.1", "ruleset_version": "test/1"},
        validation_status=VS,
        assembly="GRCh38",
        reference={"name": "GRCh38", "version": "GCA_000001405.15 no-alt analysis set", "assembly": "GRCh38"},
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
    return kwargs


def _finding(fid: str, status: str, category: str) -> Dict[str, Any]:
    return {
        "finding_id": fid,
        "locus": {"chrom": "1", "start": 100, "end": 200},
        "call_status": status,
        "interpretation": {"scheme": "test scheme", "classification": category, "category": category},
        "evidence": [],
    }


class TestSectionStates:
    def test_established_and_empty_is_negative(self) -> None:
        doc = gr.build_document(**_complete())
        assert doc["section_state"] == gr.STATE_NEGATIVE
        assert gr.validate_document(doc) == []

    def test_benign_only_findings_are_negative(self) -> None:
        doc = gr.build_document(**_complete(findings=[_finding("f1", gr.CALL_DETECTED, gr.CATEGORY_BENIGN)]))
        assert doc["section_state"] == gr.STATE_NEGATIVE

    def test_detected_positive_is_positive(self) -> None:
        doc = gr.build_document(
            **_complete(
                findings=[
                    _finding("f1", gr.CALL_DETECTED, gr.CATEGORY_POSITIVE),
                    _finding("f2", gr.CALL_DETECTED, gr.CATEGORY_UNCERTAIN),
                ]
            )
        )
        assert doc["section_state"] == gr.STATE_POSITIVE

    @pytest.mark.parametrize(
        "status, category",
        [
            (gr.CALL_DETECTED, gr.CATEGORY_UNCERTAIN),
            (gr.CALL_DETECTED, gr.CATEGORY_UNCLASSIFIED),
            # a positive interpretation of a NON-PASS call is never promoted to positive
            (gr.CALL_UNCERTAIN, gr.CATEGORY_POSITIVE),
            (gr.CALL_UNCERTAIN, gr.CATEGORY_UNCLASSIFIED),
        ],
    )
    def test_uncertain(self, status: str, category: str) -> None:
        doc = gr.build_document(**_complete(findings=[_finding("f1", status, category)]))
        assert doc["section_state"] == gr.STATE_UNCERTAIN

    def test_benign_non_pass_call_does_not_block_a_negative(self) -> None:
        # Only non-benign findings make a section uncertain; a low-confidence call of a benign variant is not reportable.
        doc = gr.build_document(**_complete(findings=[_finding("f1", gr.CALL_UNCERTAIN, gr.CATEGORY_BENIGN)]))
        assert doc["section_state"] == gr.STATE_NEGATIVE

    def test_not_performed_is_not_tested_and_carries_nothing(self) -> None:
        doc = gr.not_tested_document(
            gr.RNA, sample_id="S1", run_id="R1", reason="RNA sequencing not ordered", validation_status=VS
        )
        assert doc["section_state"] == gr.STATE_NOT_TESTED
        assert doc["findings"] == [] and doc["inputs"] == []
        assert gr.validate_document(doc) == []

    def test_not_tested_requires_a_reason(self) -> None:
        with pytest.raises(ValueError, match="not_tested_reason_missing"):
            gr.not_tested_document(gr.RNA, sample_id="S1", run_id="R1", reason="", validation_status=VS)


class TestMissingFactsNeverYieldNegative:
    """negative_result.py's rule, per layer: every one of these alone turns an otherwise-negative document unavailable."""

    @pytest.mark.parametrize(
        "mutate, reason",
        [
            (lambda k: k.update(qc={"verdict": gr.QC_NOT_ASSESSED, "metrics": []}), "qc_not_assessed"),
            (
                lambda k: k["qc"]["metrics"][0].update(threshold_source=None),
                "qc_threshold_not_configured:mean_coverage_depth",
            ),
            (lambda k: k["qc"]["metrics"][0].update(threshold=None), "qc_threshold_not_configured:mean_coverage_depth"),
            (lambda k: k.update(completion={"status": gr.COMPLETION_NOT_ATTESTED}), "completion_not_attested"),
            (lambda k: k.update(completion={"status": gr.COMPLETION_FAILED}), "completion_not_attested"),
            (lambda k: k.update(inputs=[]), "no_inputs_recorded"),
            (lambda k: k.update(analysed_scope=[]), "analysed_scope_not_stated"),
            (lambda k: k.update(record_counts={"unsupported": 1}), "records_not_analysed:unsupported"),
            (lambda k: k.update(record_counts={"invalid": 2}), "records_not_analysed:invalid"),
        ],
    )
    def test_missing_fact(self, mutate: Any, reason: str) -> None:
        kwargs = copy.deepcopy(_complete())
        mutate(kwargs)
        doc = gr.build_document(**kwargs)
        assert doc["section_state"] == gr.STATE_UNAVAILABLE
        assert reason in doc["section_state_reasons"]

    def test_qc_failure_outranks_a_positive_finding(self) -> None:
        kwargs = _complete(findings=[_finding("f1", gr.CALL_DETECTED, gr.CATEGORY_POSITIVE)])
        kwargs["qc"] = {
            "verdict": gr.QC_FAIL,
            "metrics": [dict(kwargs["qc"]["metrics"][0], value=5.0, verdict=gr.QC_FAIL)],
        }
        doc = gr.build_document(**kwargs)
        assert doc["section_state"] == gr.STATE_UNAVAILABLE
        assert "qc_failed" in doc["section_state_reasons"]

    def test_finding_without_interpretation_is_unavailable_not_negative(self) -> None:
        f = _finding("f1", gr.CALL_DETECTED, gr.CATEGORY_BENIGN)
        f["interpretation"] = None
        doc = gr.build_document(**_complete(findings=[f]))
        assert doc["section_state"] == gr.STATE_UNAVAILABLE

    def test_malformed_parts_fail_closed(self) -> None:
        base = gr.build_document(**_complete())
        for key, bad in (
            ("qc", "pass"),
            ("completion", None),
            ("record_counts", {"unsupported": "0"}),
            ("findings", "x"),
        ):
            doc = dict(base, **{key: bad})
            state, _ = gr.derive_section_state(doc)
            assert state == gr.STATE_UNAVAILABLE, key


class TestValidation:
    def test_declared_negative_contradicted_by_facts_is_refused(self) -> None:
        kwargs = _complete(completion={"status": gr.COMPLETION_NOT_ATTESTED})
        doc = gr.build_document(**kwargs)
        doc["section_state"] = gr.STATE_NEGATIVE
        doc["digest_sha256"] = gr.document_digest(doc)
        assert any(p.startswith("section_state_contradicts_facts") for p in gr.validate_document(doc))

    def test_edit_after_digest_is_detected(self) -> None:
        doc = gr.build_document(**_complete())
        doc["limitations"] = ["edited"]
        assert gr.validate_document(doc) == ["digest_mismatch"]

    def test_inputs_are_not_mutated(self) -> None:
        kwargs = _complete()
        snapshot = copy.deepcopy(kwargs)
        gr.build_document(**kwargs)
        assert kwargs == snapshot

    def test_build_is_deterministic(self) -> None:
        assert gr.build_document(**_complete()) == gr.build_document(**_complete())

    @pytest.mark.parametrize(
        "overrides, problem",
        [
            ({"analysis_type": "karyotype"}, "analysis_type_unknown"),
            ({"assembly": "hg19"}, "assembly_unsupported"),
            ({"assembly": None}, "assembly_unsupported"),
            ({"engine": None}, "engine_identity_missing"),
            ({"reference": None}, "reference_genome_missing"),
            ({"reference": {"name": "GRCh38", "version": ""}}, "reference_genome_missing"),
            (
                {"reference": {"name": "GRCh37", "version": "x", "assembly": "GRCh37"}},
                "reference_assembly_contradicts_assembly",
            ),
            ({"reference": {"name": "GRCh38", "version": "x", "fasta_sha256": "zz"}}, "reference_fasta_sha256_invalid"),
            (
                {"validation_status": {"implementation_state": "done", "validation_state": "x"}},
                "validation_status_invalid",
            ),
            ({"analysis_id": ""}, "analysis_id_missing"),
            ({"sample_id": " "}, "sample_id_missing"),
            ({"inputs": [{"role": "calls", "name": "x.vcf", "sha256": "abc"}]}, "inputs[0]:sha256_invalid"),
            ({"completion": {"status": gr.COMPLETION_COMPLETED}}, "completion_attestation_source_missing"),
            ({"unanalysed_scope": [{"kind": "gene", "id": "HTT"}]}, "unanalysed_scope[0]:reason_missing"),
            ({"provenance": [{"source": "x", "status": "fresh"}]}, "provenance[0]:status_invalid"),
            ({"provenance": [{"source": "x", "status": "unknown"}]}, "provenance[0]:notes_required_for_status"),
            (
                {"provenance": [{"source": "x", "status": "hash_only", "content_hash": SHA}]},
                "provenance[0]:hash_algorithm_missing",
            ),
        ],
    )
    def test_refusals(self, overrides: Dict[str, Any], problem: str) -> None:
        with pytest.raises(ValueError, match=problem.replace("[", r"\[").replace("]", r"\]")):
            gr.build_document(**_complete(**overrides))

    def test_qc_pass_contradicted_by_a_failing_metric(self) -> None:
        kwargs = _complete()
        kwargs["qc"]["metrics"][0]["verdict"] = gr.QC_FAIL
        with pytest.raises(ValueError, match="qc_pass_contradicted_by_metric"):
            gr.build_document(**kwargs)

    def test_finding_call_status_must_be_detected_or_uncertain(self) -> None:
        with pytest.raises(ValueError, match=r"findings\[0\]:call_status_invalid"):
            gr.build_document(**_complete(findings=[_finding("f1", gr.CALL_INVALID, gr.CATEGORY_BENIGN)]))

    def test_duplicate_finding_ids(self) -> None:
        f = _finding("f1", gr.CALL_DETECTED, gr.CATEGORY_BENIGN)
        with pytest.raises(ValueError, match="finding_id_duplicate"):
            gr.build_document(**_complete(findings=[f, f]))

    def test_not_a_mapping(self) -> None:
        assert gr.validate_document(["x"]) == ["document_not_a_mapping"]


class TestSmallVariantMapping:
    """The existing pipeline's own categories and outcomes -> section state. Nothing in ACMG is recomputed."""

    @pytest.mark.parametrize(
        "category, outcome, expected",
        [
            ("qc_failed", None, gr.STATE_UNAVAILABLE),
            ("analysis_incomplete", None, gr.STATE_UNAVAILABLE),
            ("pathogenic_or_likely_pathogenic", None, gr.STATE_POSITIVE),
            ("mixed_pathogenic_and_vus", None, gr.STATE_POSITIVE),
            ("vus_only", None, gr.STATE_UNCERTAIN),
            ("insufficient_evidence", None, gr.STATE_UNCERTAIN),
            ("no_findings", "no_variants_in_validated_scope", gr.STATE_NEGATIVE),
            ("no_reportable_findings", "no_reportable_variants", gr.STATE_NEGATIVE),
            # a negative-eligible category is NOT a negative unless the negative-result pathway established one
            ("no_findings", None, gr.STATE_UNAVAILABLE),
            ("no_reportable_findings", "analysis_incomplete", gr.STATE_UNAVAILABLE),
            ("no_reportable_findings", "qc_failed", gr.STATE_UNAVAILABLE),
            ("something_new", "no_reportable_variants", gr.STATE_UNAVAILABLE),
            (None, None, gr.STATE_UNAVAILABLE),
        ],
    )
    def test_mapping(self, category: Any, outcome: Any, expected: str) -> None:
        assert gr.small_variant_section_state(category, outcome)[0] == expected
