"""shared/genomic_result.py reuses existing GEPER vocabularies; these tests go RED if either side drifts.

The shared tests run with stdlib + pytest only, so each existing module is loaded in the lightest way that is still the real
code: the stdlib-only report and structural modules are imported; provenance.py (which needs pydantic) is read with `ast`.
"""

from __future__ import annotations

import ast
import importlib
import sys
from pathlib import Path
from typing import Any, Iterator, List

import pytest

from shared import genomic_result as gr

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def geper_report() -> Iterator[Any]:
    """geper/report/{findings_classification,negative_result}.py, imported the way geper imports them (geper/ on sys.path)."""
    geper_dir = str(REPO / "geper")
    added = geper_dir not in sys.path
    if added:
        sys.path.insert(0, geper_dir)
    try:
        fc = importlib.import_module("report.findings_classification")
        nr = importlib.import_module("report.negative_result")
        yield fc, nr
    finally:
        if added:
            sys.path.remove(geper_dir)


def _category_constants(fc: Any) -> List[str]:
    return [getattr(fc, n) for n in dir(fc) if n.startswith("CATEGORY_")]


def test_every_existing_findings_category_has_a_deliberate_mapping(geper_report: Any) -> None:
    fc, _ = geper_report
    categories = _category_constants(fc)
    assert len(categories) == 8
    for category in categories:
        state, reasons = gr.small_variant_section_state(category, None)
        assert not any(r.startswith("unknown_findings_category") for r in reasons), category
        assert state in gr.SECTION_STATES


def test_only_negative_eligible_categories_can_map_to_negative(geper_report: Any) -> None:
    fc, nr = geper_report
    for category in _category_constants(fc):
        for outcome in list(nr.OUTCOMES) + [None]:
            state, _ = gr.small_variant_section_state(category, outcome)
            if state == gr.STATE_NEGATIVE:
                assert category in fc.NEGATIVE_ELIGIBLE
                assert outcome in (nr.NO_VARIANTS_IN_VALIDATED_SCOPE, nr.NO_REPORTABLE_VARIANTS)


def test_negative_result_outcomes_are_the_ones_the_mapping_names(geper_report: Any) -> None:
    _, nr = geper_report
    assert set(nr.OUTCOMES) == {
        "no_variants_in_validated_scope",
        "no_reportable_variants",
        "qc_failed",
        "analysis_incomplete",
    }


def test_acmg_class_groups_map_onto_interpretation_categories(geper_report: Any) -> None:
    fc, _ = geper_report
    assert fc.PLP == frozenset({"Pathogenic", "Likely Pathogenic"})
    assert fc.VUS == frozenset({"Uncertain Significance"})
    assert fc.BENIGN == frozenset({"Benign", "Likely Benign"})
    assert {gr.CATEGORY_POSITIVE, gr.CATEGORY_UNCERTAIN, gr.CATEGORY_BENIGN, gr.CATEGORY_UNCLASSIFIED} == set(
        gr.INTERPRETATION_CATEGORIES
    )


def test_call_statuses_are_the_structural_modules_own() -> None:
    structural = importlib.import_module("clinical.genome_analysis.structural")
    assert set(gr.RECORD_OUTCOMES) == set(structural.OUTCOME_STATUSES)
    assert set(gr.FINDING_CALL_STATUSES) == set(structural.RECORD_STATUSES)


def test_structural_callset_counts_use_the_same_keys() -> None:
    """A real call-set document's per-outcome counts drop straight into record_counts."""
    sv = importlib.import_module("clinical.genome_analysis.structural_vcf")
    vcf = (REPO / "clinical/tests/golden/structural_vcf_v1/cnv_all_kinds.vcf").read_text(encoding="utf-8")
    callset = sv.parse_structural_vcf(vcf, assembly="GRCh38", record_class="cnv")
    counts = callset.counts()
    assert counts.pop("records") == sum(counts.values())
    assert set(counts) == set(gr.RECORD_OUTCOMES)


def test_provenance_statuses_are_version_status_values() -> None:
    tree = ast.parse((REPO / "geper/pipeline/provenance.py").read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "VersionStatus")
    values = [
        stmt.value.value
        for stmt in cls.body
        if isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str)
    ]
    assert tuple(values) == gr.PROVENANCE_STATUSES


def test_provenance_fields_are_a_subset_of_data_source_provenance() -> None:
    tree = ast.parse((REPO / "geper/pipeline/provenance.py").read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "DataSourceProvenance")
    fields = {
        stmt.target.id for stmt in cls.body if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name)
    }
    used = {"source", "status", "version", "release_date", "content_hash", "hash_algorithm", "notes"}
    assert used <= fields
