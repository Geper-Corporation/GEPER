"""Repeat-expansion engine: golden SYNTHETIC VCFs -> expected JSON, integration with the shared format, QC failures and
reference-genome declaration.

Golden fixtures live in tests/fixtures/engine_repeat_expansion/ (``synthetic_*.vcf``, built by ``synthetic_vcf.py``; no
patient data). Each ``expected_*.json`` pins the clinically meaningful projection of the document (section state, counts,
per-finding call and interpretation, per-allele sizing, unanalysed loci and QC verdicts). Volatile parts (digest, input
name) are excluded from the projection and checked separately.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any, Dict, Optional

import pytest

from engines.repeat_expansion import (
    LIMITATIONS,
    LOWER_BOUND_NOTE,
    RepeatConfigError,
    RepeatEngineConfig,
    RepeatInputError,
    analyse_bytes,
    analyse_file,
)
from shared import analysis_registry
from shared.genomic_result import document_digest, validate_document

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "engine_repeat_expansion"
CASES = ("normal", "intermediate", "premutation", "full", "hd_40_42", "missing_locus", "low_coverage")


def _builder() -> ModuleType:
    spec = importlib.util.spec_from_file_location("repeat_synthetic_vcf", FIXTURES / "synthetic_vcf.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


B = _builder()


def config(**over: Any) -> RepeatEngineConfig:
    base: Dict[str, Any] = dict(
        sample_id="SYNTH-SAMPLE-1",
        run_id="SYNTH-RUN-1",
        assembly="GRCh38",
        reference={"name": "synthetic-reference", "version": "test-1"},
        read_length_bp=150,
        read_length_source="test configuration: synthetic 2x150 PCR-free WGS",
        min_locus_coverage=20.0,
        min_locus_coverage_source="test configuration: engineering placeholder, not a validated threshold",
        completion_attested_by="test harness (synthetic)",
    )
    base.update(over)
    return RepeatEngineConfig(**base)


def project(doc: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "section_state": doc["section_state"],
        "section_state_reasons": doc["section_state_reasons"],
        "record_counts": doc["record_counts"],
        "qc_verdict": doc["qc"]["verdict"],
        "qc_metrics": {m["name"]: [m["value"], m["verdict"]] for m in doc["qc"]["metrics"]},
        "analysed": [s["id"] for s in doc["analysed_scope"]],
        "unanalysed": {s["id"]: s["reason"].split(":")[0] for s in doc["unanalysed_scope"]},
        "findings": {
            f["locus"]["locus_id"]: {
                "call_status": f["call_status"],
                "classification": f["interpretation"]["classification"],
                "category": f["interpretation"]["category"],
                "confirmation": f["orthogonal_confirmation_required"],
                "alleles": [
                    [a["sizing"], a["exact_size_repeat_units"], a["lower_bound_repeat_units"], a["classification"]]
                    for a in f["alleles"]
                ],
            }
            for f in doc["findings"]
        },
    }


@pytest.mark.parametrize("case", CASES)
def test_golden_fixture_matches_expected_json(case: str) -> None:
    doc = analyse_file(FIXTURES / f"synthetic_{case}.vcf", config())
    expected = json.loads((FIXTURES / f"expected_{case}.json").read_text())
    assert project(doc) == expected


def test_golden_fixtures_are_reproducible_from_the_builder() -> None:
    for case in CASES:
        assert (FIXTURES / f"synthetic_{case}.vcf").read_text() == B.GOLDEN_CASES[case]
        assert "SYNTHETIC" in B.GOLDEN_CASES[case]


@pytest.mark.parametrize("case", CASES)
def test_integration_every_document_validates_against_the_shared_format(case: str) -> None:
    path = FIXTURES / f"synthetic_{case}.vcf"
    doc = analyse_file(path, config())
    assert validate_document(doc) == []
    assert doc["schema_version"] == "geper-genomic-result/1"
    assert doc["analysis_type"] == "repeat_expansion"
    assert doc["performed"] is True
    assert doc["digest_sha256"] == document_digest(doc)
    assert doc["validation_status"] == analysis_registry.validation_status("repeat_expansion")
    (inp,) = doc["inputs"]
    assert inp["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert inp["size_bytes"] == path.stat().st_size
    assert doc["engine"]["name"] == "geper.engines.repeat_expansion"
    assert doc["engine"]["ruleset_version"]
    assert list(doc["limitations"]) == list(LIMITATIONS)
    for f in doc["findings"]:
        assert f["locus"]["coordinates_source"] == "input_file"
        assert f["raw_record"].startswith("synthetic_contig_")
        assert f["interpretation"]["catalogue_review_status"] == "unverified_pending_laboratory_director_review"


def test_full_mutation_finding_carries_lower_bound_and_confirmation_text() -> None:
    doc = analyse_file(FIXTURES / "synthetic_full.vcf", config())
    (f,) = [x for x in doc["findings"] if x["locus"]["locus_id"] == "FMR1"]
    assert LOWER_BOUND_NOTE in f["notes"]
    big = f["alleles"][1]
    assert big["exact_size_repeat_units"] is None and big["lower_bound_repeat_units"] == 220


def test_hd_40_42_is_positive_with_exact_sizes() -> None:
    doc = analyse_file(FIXTURES / "synthetic_hd_40_42.vcf", config())
    assert doc["section_state"] == "positive"
    (f,) = [x for x in doc["findings"] if x["locus"]["locus_id"] == "HTT"]
    assert [a["exact_size_repeat_units"] for a in f["alleles"]] == [40, 42]


# ── missing facts never yield negative ─────────────────────────────────────────────────────────────────────────────────


def test_missing_locus_is_unanalysed_never_negative() -> None:
    doc = analyse_file(FIXTURES / "synthetic_missing_locus.vcf", config())
    assert doc["section_state"] == "unavailable"
    assert "ATXN3" not in [f["locus"]["locus_id"] for f in doc["findings"]]
    assert any(u["id"] == "ATXN3" and u["reason"].startswith("absent_from_input") for u in doc["unanalysed_scope"])


def test_completion_not_attested_is_unavailable() -> None:
    doc = analyse_file(FIXTURES / "synthetic_normal.vcf", config(completion_attested_by=None))
    assert doc["section_state"] == "unavailable"
    assert "completion_not_attested" in doc["section_state_reasons"]


def test_requested_subset_allows_negative_for_that_subset_and_lists_the_rest() -> None:
    doc = analyse_file(FIXTURES / "synthetic_missing_locus.vcf", config(requested_loci=["HTT", "FMR1"]))
    assert doc["section_state"] == "negative"
    assert [s["id"] for s in doc["analysed_scope"]] == ["HTT", "FMR1"]
    reasons = {u["id"]: u["reason"] for u in doc["unanalysed_scope"]}
    assert reasons["ATXN3"] == "not_requested_for_this_run"
    assert reasons["DMPK"] == "not_requested_for_this_run"


def test_tsv_without_coverage_cannot_be_negative() -> None:
    tsv = b"locus_id\tallele1\tallele2\tci1\tci2\nHTT\t17\t19\t17-17\t19-19\n"
    doc = analyse_bytes(tsv, "synthetic.tsv", config(input_format="generic_tsv", requested_loci=["HTT"]))
    assert doc["section_state"] == "unavailable"
    assert any(u["reason"].startswith("coverage_not_reported") for u in doc["unanalysed_scope"])


def test_tsv_with_coverage_and_positive_call() -> None:
    tsv = (
        b"# SYNTHETIC\nlocus_id\tallele1\tallele2\tci1\tci2\tcoverage\trepeat_unit\n"
        b"HTT\t17\t44\t17-17\t43-45\t30\tCAG\n"
    )
    doc = analyse_bytes(tsv, "synthetic.tsv", config(input_format="generic_tsv", requested_loci=["HTT"]))
    assert validate_document(doc) == []
    assert doc["section_state"] == "positive"


# ── QC failures ────────────────────────────────────────────────────────────────────────────────────────────────────────


def test_low_coverage_locus_fails_qc_and_is_unanalysed() -> None:
    doc = analyse_file(FIXTURES / "synthetic_low_coverage.vcf", config())
    assert doc["qc"]["verdict"] == "fail"
    assert "qc_metric_failed:locus_coverage:FXN" in doc["section_state_reasons"]
    metric = next(m for m in doc["qc"]["metrics"] if m["name"] == "locus_coverage:FXN")
    assert metric == {
        "name": "locus_coverage:FXN",
        "value": 8.0,
        "threshold": 20.0,
        "comparison": ">=",
        "threshold_source": "test configuration: engineering placeholder, not a validated threshold",
        "verdict": "fail",
    }


def test_coverage_exactly_at_minimum_passes_and_just_below_fails() -> None:
    at = B.vcf([B.record("HTT", [B.S(17), B.S(19)], lc=20.0)]).encode()
    below = B.vcf([B.record("HTT", [B.S(17), B.S(19)], lc=19.99)]).encode()
    assert analyse_bytes(at, "at.vcf", config(requested_loci=["HTT"]))["section_state"] == "negative"
    assert analyse_bytes(below, "below.vcf", config(requested_loci=["HTT"]))["section_state"] == "unavailable"


def test_low_coverage_also_hides_nothing_silently_a_positive_elsewhere_stays_in_findings() -> None:
    text = B.golden_case({"HTT": [B.S(17), B.S(45, 44, 46)]}, lc={"FXN": 5.0})
    doc = analyse_bytes(text.encode(), "x.vcf", config())
    assert doc["section_state"] == "unavailable"  # fail closed: the requested panel was not fully analysed
    htt = next(f for f in doc["findings"] if f["locus"]["locus_id"] == "HTT")
    assert htt["interpretation"]["category"] == "positive"  # the finding is still recorded for the reviewer


def test_malformed_record_counts_invalid_and_makes_section_unavailable() -> None:
    text = B.golden_case({}).replace("17/19", "17/zz", 1)
    doc = analyse_bytes(text.encode(), "bad.vcf", config())
    assert doc["record_counts"]["invalid"] == 1
    assert doc["section_state"] == "unavailable"
    assert "records_not_analysed:invalid" in doc["section_state_reasons"]
    assert any(u["id"] == "HTT" and u["reason"].startswith("record_invalid") for u in doc["unanalysed_scope"])


def test_malformed_off_catalogue_record_still_counts_invalid() -> None:
    text = B.golden_case({}).rstrip("\n") + "\n" + B.record("OFFCAT1", [B.S(9), B.S(9)]).replace("9/9", "x/9") + "\n"
    doc = analyse_bytes(text.encode(), "bad.vcf", config())
    assert doc["record_counts"]["invalid"] == 1
    assert doc["section_state"] == "unavailable"


def test_off_catalogue_well_formed_records_are_listed_unanalysed_and_do_not_block() -> None:
    text = B.vcf([B.record(k, v) for k, v in B.NORMAL.items()] + [B.record("OFFCAT1", [B.S(9), B.S(11)])])
    doc = analyse_bytes(text.encode(), "x.vcf", config())
    assert doc["section_state"] == "negative"
    assert any(u["id"].startswith("OFFCAT1@line") for u in doc["unanalysed_scope"])


def test_adjacent_catalogued_repid_with_other_varid_is_not_misread_as_the_locus() -> None:
    recs = [B.record(k, v) for k, v in B.NORMAL.items()]
    recs.append(B.record("HTT", [B.S(7), B.S(70)], caller_id="HTT_CCG", repid="HTT", ru="CCG"))
    doc = analyse_bytes(B.vcf(recs).encode(), "x.vcf", config())
    htt = next(f for f in doc["findings"] if f["locus"]["locus_id"] == "HTT")
    assert htt["interpretation"]["classification"] == "normal"
    assert any(u["id"].startswith("HTT_CCG@") for u in doc["unanalysed_scope"])


def test_duplicate_records_for_one_locus_are_unanalysed() -> None:
    recs = [B.record(k, v) for k, v in B.NORMAL.items()] + [B.record("HTT", [B.S(17), B.S(19)])]
    doc = analyse_bytes(B.vcf(recs).encode(), "x.vcf", config())
    assert doc["section_state"] == "unavailable"
    assert any(u["id"] == "HTT" and u["reason"].startswith("duplicate_records") for u in doc["unanalysed_scope"])


def test_repeat_unit_mismatch_is_unsupported_and_unavailable() -> None:
    recs = [B.record(k, v, ru="CGG" if k == "HTT" else None) for k, v in B.NORMAL.items()]
    doc = analyse_bytes(B.vcf(recs).encode(), "x.vcf", config())
    assert doc["record_counts"]["unsupported"] == 1
    assert doc["section_state"] == "unavailable"


def test_no_call_is_unanalysed_never_normal() -> None:
    recs = [B.record(k, v) for k, v in B.NORMAL.items() if k != "C9orf72"]
    cols = B.record("C9orf72", [B.S(2), B.S(8)]).split("\t")
    cols[4], cols[9] = ".", "./.:.:.:.:.:.:.:45.0"
    doc = analyse_bytes(B.vcf(recs + ["\t".join(cols)]).encode(), "x.vcf", config())
    assert doc["section_state"] == "unavailable"
    assert any(u["id"] == "C9orf72" and u["reason"].startswith("no_call") for u in doc["unanalysed_scope"])


# ── configuration and reference genome ────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("assembly", ["GRCh38", "GRCh37"])
def test_both_declared_assemblies_are_accepted_and_recorded(assembly: str) -> None:
    doc = analyse_file(FIXTURES / "synthetic_normal.vcf", config(assembly=assembly))
    assert doc["assembly"] == assembly
    assert doc["reference"]["assembly"] == assembly
    assert validate_document(doc) == []


@pytest.mark.parametrize("assembly", ["", "hg38", "T2T-CHM13", "GRCh36", None])
def test_undeclared_or_unknown_assembly_is_refused(assembly: Optional[str]) -> None:
    with pytest.raises(RepeatConfigError, match="assembly"):
        analyse_file(FIXTURES / "synthetic_normal.vcf", config(assembly=assembly))


def test_reference_genome_is_required() -> None:
    with pytest.raises(RepeatConfigError, match="reference"):
        analyse_file(FIXTURES / "synthetic_normal.vcf", config(reference={}))
    with pytest.raises(RepeatConfigError, match="contradicts"):
        analyse_file(
            FIXTURES / "synthetic_normal.vcf",
            config(reference={"name": "r", "version": "1", "assembly": "GRCh37"}),
        )


def test_vcf_header_naming_the_other_build_is_refused() -> None:
    text = B.vcf([B.record("HTT", [B.S(17), B.S(19)])], extra_header=["##reference=file:///refs/hg19.fa"])
    with pytest.raises(RepeatInputError, match="GRCh37"):
        analyse_bytes(text.encode(), "x.vcf", config())
    doc = analyse_bytes(text.encode(), "x.vcf", config(assembly="GRCh37", requested_loci=["HTT"]))
    assert doc["section_state"] == "negative"


@pytest.mark.parametrize(
    "over,needle",
    [
        ({"read_length_bp": 0}, "read_length_bp"),
        ({"read_length_bp": None}, "read_length_bp"),
        ({"read_length_source": ""}, "read_length_source"),
        ({"min_locus_coverage": 0}, "min_locus_coverage"),
        ({"min_locus_coverage_source": " "}, "min_locus_coverage_source"),
        ({"input_format": "bam"}, "input_format"),
        ({"requested_loci": ["HTT", "AR"]}, "not in catalogue"),
        ({"requested_loci": []}, "at least one"),
        ({"sample_id": ""}, "sample_id"),
    ],
)
def test_configuration_without_explicit_thresholds_is_refused(over: Dict[str, Any], needle: str) -> None:
    with pytest.raises(RepeatConfigError, match=needle):
        analyse_file(FIXTURES / "synthetic_normal.vcf", config(**over))


def test_every_qc_metric_names_its_threshold_source() -> None:
    doc = analyse_file(FIXTURES / "synthetic_normal.vcf", config())
    for m in doc["qc"]["metrics"]:
        assert m["threshold"] is not None and m["threshold_source"].strip()
