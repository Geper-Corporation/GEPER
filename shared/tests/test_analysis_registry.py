"""shared/analysis_registry.py: the registry cannot claim more than the repository holds.

These are the rules that stop a layer being described as supported before it is validated. They read the real repository
tree (paths must exist) and never write to it.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from shared import analysis_registry as ar
from shared import genomic_result as gr

REPO = Path(__file__).resolve().parents[2]
ROWS = list(ar.REGISTRY.values())
# The trees whose tests the CI workflow runs (.github/workflows/pytest.yml); checked below.
CI_TEST_TREES = ("geper", "clinical", "kim_pipeline", "shared", "bridge")
IDS = [r.analysis_type for r in ROWS]


def test_every_layer_has_exactly_one_row() -> None:
    assert sorted(ar.REGISTRY) == sorted(gr.ANALYSIS_TYPES)
    assert all(key == row.analysis_type for key, row in ar.REGISTRY.items())


@pytest.mark.parametrize("row", ROWS, ids=IDS)
class TestRowInvariants:
    def test_states_are_known(self, row: ar.AnalysisCapability) -> None:
        assert row.implementation_state in ar.IMPLEMENTATION_STATES
        assert row.validation_state in ar.VALIDATION_STATES

    def test_component_and_test_paths_exist(self, row: ar.AnalysisCapability) -> None:
        for path in [c.path for c in row.components] + list(row.tests):
            assert (REPO / path).is_file(), f"{row.analysis_type}: {path} does not exist"

    def test_validation_claim_needs_a_report_on_disk(self, row: ar.AnalysisCapability) -> None:
        if row.validation_state in (ar.NOT_VALIDATED, ar.TECHNICALLY_TESTED):
            assert row.validation_report is None
        else:
            assert row.validation_report is not None
            assert row.validation_report.startswith(ar.VALIDATION_REPORT_DIR)
            assert (REPO / row.validation_report).is_file()

    def test_technically_tested_needs_tests_that_ci_runs(self, row: ar.AnalysisCapability) -> None:
        if row.validation_state != ar.NOT_VALIDATED:
            assert row.tests, "a validation state above not_validated needs engineering tests"
            assert row.implementation_state != ar.MISSING
            for t in row.tests:
                assert t.split("/")[0] in CI_TEST_TREES, f"{t} is not under a tree CI runs"

    def test_clinical_validation_needs_a_full_implementation(self, row: ar.AnalysisCapability) -> None:
        if row.validation_state == ar.CLINICALLY_VALIDATED:
            assert row.implementation_state == ar.IMPLEMENTED

    def test_missing_layer_lists_no_code(self, row: ar.AnalysisCapability) -> None:
        if row.implementation_state == ar.MISSING:
            assert row.components == () and row.tests == () and row.implemented_features == ()
            assert row.supported_assemblies == () and row.input_requirements == ()
        else:
            assert row.components and row.tests and row.implemented_features and row.input_requirements

    def test_partial_layer_names_what_is_missing(self, row: ar.AnalysisCapability) -> None:
        if row.implementation_state != ar.IMPLEMENTED:
            assert row.missing_features

    def test_declares_the_shared_output_schema_and_limitations(self, row: ar.AnalysisCapability) -> None:
        assert gr.SCHEMA_VERSION in row.output_schemas
        assert row.limitations
        assert set(row.supported_assemblies) <= set(gr.ASSEMBLIES)

    def test_audit_reference_exists(self, row: ar.AnalysisCapability) -> None:
        assert (REPO / row.audit_reference.split(" ")[0]).is_file()

    def test_unvalidated_rows_say_so_in_their_limitations(self, row: ar.AnalysisCapability) -> None:
        if row.validation_state != ar.CLINICALLY_VALIDATED and row.implementation_state != ar.MISSING:
            assert any(x.startswith("Not validated") for x in row.limitations)

    def test_reporting_basis_only_where_recorded(self, row: ar.AnalysisCapability) -> None:
        if row.analysis_type == gr.SMALL_VARIANT:
            assert row.clinical_reporting_basis
        else:
            assert row.clinical_reporting_basis is None


def test_current_snapshot_matches_the_audit() -> None:
    """The state recorded in docs/GENOMIC_EXPANSION_AUDIT.md on 2026-12-08. Changing a state means changing this test
    deliberately, in the same commit as the evidence for it."""
    labels = {t: ar.REGISTRY[t].status_label for t in gr.ANALYSIS_TYPES}
    assert labels == {
        gr.SMALL_VARIANT: ar.IMPLEMENTED,
        gr.COPY_NUMBER_VARIANT: ar.PARTIALLY_IMPLEMENTED,
        gr.STRUCTURAL_VARIANT: ar.PARTIALLY_IMPLEMENTED,
        gr.MITOCHONDRIAL: ar.PARTIALLY_IMPLEMENTED,
        gr.REPEAT_EXPANSION: ar.PARTIALLY_IMPLEMENTED,
        gr.RNA: ar.PARTIALLY_IMPLEMENTED,
        gr.METHYLATION: ar.PARTIALLY_IMPLEMENTED,
        gr.ROH: ar.PARTIALLY_IMPLEMENTED,  # owner decision: registry layer, research only
        gr.ANEUPLOIDY: ar.PARTIALLY_IMPLEMENTED,
    }
    assert {t: ar.REGISTRY[t].validation_state for t in gr.ANALYSIS_TYPES} == {
        gr.SMALL_VARIANT: ar.TECHNICALLY_TESTED,
        gr.COPY_NUMBER_VARIANT: ar.TECHNICALLY_TESTED,
        gr.STRUCTURAL_VARIANT: ar.TECHNICALLY_TESTED,
        gr.MITOCHONDRIAL: ar.TECHNICALLY_TESTED,
        gr.REPEAT_EXPANSION: ar.TECHNICALLY_TESTED,
        gr.RNA: ar.TECHNICALLY_TESTED,
        gr.METHYLATION: ar.TECHNICALLY_TESTED,
        gr.ROH: ar.TECHNICALLY_TESTED,
        gr.ANEUPLOIDY: ar.TECHNICALLY_TESTED,
    }
    assert not (REPO / ar.VALIDATION_REPORT_DIR).exists() or not any((REPO / ar.VALIDATION_REPORT_DIR).iterdir())


def _positive(analysis_type: str):
    return ar.build_result(
        analysis_type=analysis_type,
        performed=True,
        sample_id="S1",
        run_id="R1",
        engine={"name": "e", "version": "1"},
        assembly="GRCh38",
        reference={"name": "GRCh38", "version": "test"},
        inputs=[{"role": "calls", "name": "x.vcf", "sha256": "b" * 64}],
        completion={"status": gr.COMPLETION_COMPLETED, "attested_by": "caller_manifest"},
        qc={
            "verdict": gr.QC_PASS,
            "metrics": [{"name": "depth", "threshold": 1, "threshold_source": "lab", "verdict": "pass"}],
        },
        analysed_scope=[{"kind": "chromosome", "id": "chrM"}],
        findings=[
            {
                "finding_id": "f1",
                "call_status": gr.CALL_DETECTED,
                "interpretation": {"scheme": "s", "category": "positive"},
            }
        ],
    )


class TestClinicalGate:
    def test_only_small_variants_reach_a_clinical_report_today(self) -> None:
        for t in gr.ANALYSIS_TYPES:
            allowed, reason = ar.validated_for_clinical_reporting(t)
            if t == gr.SMALL_VARIANT:
                assert (allowed, reason) == (True, "existing_intended_use_pending_validation")
            else:
                assert allowed is False
                assert reason in ("not_clinically_validated", "not_implemented")

    def test_unknown_layer_fails_closed(self) -> None:
        assert ar.validated_for_clinical_reporting("karyotype") == (False, "unknown_analysis_type")
        assert ar.research_display_permitted("karyotype") == (False, "unknown_analysis_type")
        with pytest.raises(KeyError):
            ar.capability("karyotype")

    def test_build_result_stamps_the_registry_status(self) -> None:
        doc = _positive(gr.MITOCHONDRIAL)
        assert doc["validation_status"] == {
            "implementation_state": ar.PARTIALLY_IMPLEMENTED,
            "validation_state": ar.TECHNICALLY_TESTED,
            "registry_schema": ar.REGISTRY_SCHEMA,
        }

    def test_unvalidated_positive_is_unavailable_to_the_patient(self) -> None:
        doc = _positive(gr.MITOCHONDRIAL)
        assert doc["section_state"] == gr.STATE_POSITIVE
        state, reasons = ar.presented_section_state(doc, ar.AUDIENCE_PATIENT)
        assert state == gr.STATE_UNAVAILABLE
        assert reasons == ("analysis_not_clinically_validated", "derived_state:positive")

    def test_unvalidated_positive_is_research_only_for_the_clinician(self) -> None:
        state, reasons = ar.presented_section_state(_positive(gr.MITOCHONDRIAL), ar.AUDIENCE_CLINICIAN)
        assert state == gr.STATE_POSITIVE
        assert "research_use_only" in reasons

    def test_small_variant_keeps_its_existing_reporting_path(self) -> None:
        state, reasons = ar.presented_section_state(_positive(gr.SMALL_VARIANT), ar.AUDIENCE_PATIENT)
        assert state == gr.STATE_POSITIVE
        assert reasons[-1] == "reporting_basis:existing_intended_use_pending_validation"

    def test_unknown_audience_is_refused(self) -> None:
        with pytest.raises(ValueError):
            ar.presented_section_state(_positive(gr.SMALL_VARIANT), "public")

    def test_not_tested_is_presented_as_not_tested(self) -> None:
        doc = ar.not_tested_result(gr.METHYLATION, sample_id="S1", run_id="R1", reason="assay not ordered")
        for audience in (ar.AUDIENCE_PATIENT, ar.AUDIENCE_CLINICIAN):
            assert ar.presented_section_state(doc, audience)[0] == gr.STATE_NOT_TESTED

    def test_invalid_document_is_presented_as_unavailable(self) -> None:
        state, reasons = ar.presented_section_state({"schema_version": "other"})
        assert state == gr.STATE_UNAVAILABLE and reasons[0] == "invalid_document"


def test_registry_document_is_json_and_cli_prints_it() -> None:
    doc = ar.registry_document()
    assert [layer["analysis_type"] for layer in doc["layers"]] == list(gr.ANALYSIS_TYPES)
    out = subprocess.run(
        [sys.executable, "-m", "shared.analysis_registry"], cwd=REPO, capture_output=True, text=True, check=True
    ).stdout
    assert json.loads(out) == json.loads(json.dumps(doc))


# New code that is allowed to import the shared format/registry. Every pre-existing production module is outside these.
# Import statements only: a docstring or comment that names the module (clinical/genomic_results.py explains why it keeps its own
# smaller validator) is not a dependency, and neither is a name such as ``genomic_results_dir``.
_SHARED_MODULE_REF = re.compile(
    r"^\s*(?:from\s+shared(?:\.(?:genomic_result|analysis_registry))?\s+import\s+[^#\n]*\b(?:genomic_result|analysis_registry)\b"
    r"|from\s+shared\.(?:genomic_result|analysis_registry)\b"
    r"|import\s+shared\.(?:genomic_result|analysis_registry)\b)",
    re.M,
)
NEW_CODE_PREFIXES = ("geper/engines/", "geper/report/unified_report.py", "geper/report/bij_explainer.py")


def test_only_new_engine_code_imports_these_modules() -> None:
    """Additive by construction: no pre-existing production module imports the shared format or registry, and nothing under
    clinical/ does (the slim clinical image does not ship shared/)."""
    offenders = []
    for tree in ("geper", "clinical", "kim_pipeline", "bridge"):
        for path in (REPO / tree).rglob("*.py"):
            if "tests" in path.parts:
                continue
            rel = str(path.relative_to(REPO)).replace("\\", "/")
            text = path.read_text(encoding="utf-8", errors="replace")
            if _SHARED_MODULE_REF.search(text) and not rel.startswith(NEW_CODE_PREFIXES):
                offenders.append(rel)
    assert offenders == []
