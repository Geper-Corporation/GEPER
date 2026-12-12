"""
The web submission worker runs the analysis workflow (api/analysis_workflow_step.py) for a recorded run and stores the layer
documents per case. These tests run the REAL workflow in its child process on synthetic inputs; only the small-variant engine
and the clinical store are stand-ins (the same ones the other worker tests use). Nothing here is validation.
"""

import json
import uuid
from pathlib import Path
from unittest.mock import patch

from api.submission_worker import InterpretationWorker
from api.tests.test_submission_worker import (  # noqa: F401  (fixtures are used by name)
    ORDER,
    ORG,
    SAMPLE,
    _ok_spawn,
    _write_results_file,
    db_path,
    output_root,
    store,
    vcf_file,
)
from api.tests.test_worker_genomic_results import GenomicFakeClinical
from engines.mitochondrial import synthetic as mt_synth
from engines.mitochondrial.reference import reference_from_fasta
from shared import genomic_result as gr

# ruff: noqa: F811

HERE = Path(__file__).resolve().parent
FIX = HERE.parents[1] / "tests" / "fixtures"
RCRS = HERE.parents[2] / "test_data" / "rcrs_raw.fasta"


def _process(store, output_root, vcf_file, clinical, monkeypatch, analysis_inputs=None, lab_config=None):
    monkeypatch.setenv("GEPER_SUBMISSION_OUTPUT_ROOT", output_root)
    monkeypatch.setenv("GEPER_ANALYSIS_WORKFLOW_ENABLED", "1")
    if lab_config is not None:
        monkeypatch.setenv("GEPER_LAB_ANALYSIS_CONFIG", str(lab_config))
    worker = InterpretationWorker(store, clinical)
    sub = store.create_submission(
        org_id=ORG,
        order_id=ORDER,
        sample_id=SAMPLE,
        submission_key=f"key-{uuid.uuid4().hex[:8]}",
        vcf_path=vcf_file,
        assembly="GRCh38",
        sample_ref="SYNTH_S1",
        consent_ref="c",
        analysis_inputs=analysis_inputs,
    )

    def engine(cmd, **kwargs):
        _write_results_file(output_root, sub.id, sub.vcf_path)
        return _ok_spawn()

    with patch("api.submission_worker.spawn_tracked", side_effect=engine):
        worker.process_queued_submission(sub)
    return sub, store.get_submission(sub.id)


def _docs(clinical):
    assert len(clinical.genomic_batches) == 1
    return {d["analysis_type"]: d for d in clinical.genomic_batches[0][1]}


def test_every_submission_stores_one_document_per_layer_and_unordered_layers_are_not_tested(
    store, output_root, vcf_file, monkeypatch
):
    clinical = GenomicFakeClinical()
    sub, done = _process(store, output_root, vcf_file, clinical, monkeypatch)
    assert done.status == "complete" and clinical.exceptions == []
    docs = _docs(clinical)
    assert set(docs) == set(gr.ANALYSIS_TYPES)
    for layer, doc in docs.items():
        assert gr.validate_document(doc) == [], layer
        assert doc["sample_id"] == "SYNTH_S1"
        if layer != gr.SMALL_VARIANT:
            assert doc["section_state"] == gr.STATE_NOT_TESTED, layer  # not ordered: said so, not "negative"
    out = Path(output_root) / sub.id / "genomic_results"
    assert (out / "bundle_manifest.json").is_file() and (out / "unified_report.json").is_file()


def test_an_ordered_layer_without_inputs_is_unavailable_never_negative(
    store, output_root, vcf_file, monkeypatch, vcf_root
):
    clinical = GenomicFakeClinical()
    _process(
        store,
        output_root,
        vcf_file,
        clinical,
        monkeypatch,
        analysis_inputs={"ordered_layers": ["small_variant", "mitochondrial", "rna"]},
    )
    docs = _docs(clinical)
    for layer in ("mitochondrial", "rna"):
        assert docs[layer]["performed"] is True
        assert docs[layer]["section_state"] == gr.STATE_UNAVAILABLE, layer
        assert docs[layer]["findings"] == []
        assert docs[layer]["completion"]["status"] == gr.COMPLETION_FAILED


def _write(path, obj):
    path.write_text(json.dumps(obj), encoding="utf-8")
    return str(path)


def test_mitochondrial_layer_runs_from_a_case_pileup_and_the_laboratory_configuration(
    store, output_root, vcf_file, monkeypatch, vcf_root, tmp_path
):
    seq = reference_from_fasta(RCRS).sequence
    org_dir = vcf_root / str(ORG)
    org_dir.mkdir(parents=True, exist_ok=True)
    pileup = org_dir / "case.mpileup"
    mt_synth.write_pileup(str(pileup), seq, depth=1000, sites={3243: mt_synth.het_site(seq[3242], "G", 1000, 250)})
    lab = tmp_path / "lab"
    lab.mkdir()
    _write(
        lab / "mt_caller.json",
        {
            "min_depth": 100,
            "min_alt_reads": 10,
            "min_heteroplasmy": 0.03,
            "min_strand_alt_reads": 3,
            "source": "SYNTHETIC",
        },
    )
    _write(
        lab / "mt_qc.json", {"min_mean_depth": 500, "min_fraction_at_min_depth": 0.95, "source": "SYNTHETIC test QC"}
    )
    lab_config = _write(
        lab / "lab.json",
        {
            "schema_version": "geper-lab-analysis-config/1",
            "ordered_layers": ["small_variant"],
            "layers": {
                "mitochondrial": {"caller_config": "mt_caller.json", "qc_config": "mt_qc.json", "rcrs_fasta": str(RCRS)}
            },
        },
    )
    clinical = GenomicFakeClinical()
    sub, done = _process(
        store,
        output_root,
        vcf_file,
        clinical,
        monkeypatch,
        analysis_inputs={
            "ordered_layers": ["small_variant", "mitochondrial"],
            "files": {"chrm_mpileup": str(pileup.resolve())},
        },
        lab_config=lab_config,
    )
    assert done.status == "complete"
    mito = _docs(clinical)["mitochondrial"]
    assert mito["performed"] is True and gr.validate_document(mito) == []
    assert "3243" in json.dumps(mito["findings"])  # the planted 25% heteroplasmic site is reported, research-use-only
    assert mito["validation_status"]["validation_state"] != "clinically_validated"


def test_a_failing_workflow_opens_an_order_exception_and_stores_nothing(
    store, output_root, vcf_file, monkeypatch, tmp_path
):
    clinical = GenomicFakeClinical()
    bad = tmp_path / "lab.json"
    bad.write_text("{not json", encoding="utf-8")
    sub, done = _process(store, output_root, vcf_file, clinical, monkeypatch, lab_config=bad)
    assert done.status == "complete"  # the small-variant record stands
    assert clinical.genomic_batches == []
    assert len(clinical.exceptions) == 1
    assert "bij_ai_error_other" in json.dumps(clinical.exceptions[0], default=str)


def test_the_step_is_off_when_the_operator_switches_it_off(store, output_root, vcf_file, monkeypatch):
    clinical = GenomicFakeClinical()
    monkeypatch.setenv("GEPER_ANALYSIS_WORKFLOW_ENABLED", "0")
    monkeypatch.setenv("GEPER_SUBMISSION_OUTPUT_ROOT", output_root)
    worker = InterpretationWorker(store, clinical)
    sub = store.create_submission(
        org_id=ORG,
        order_id=ORDER,
        sample_id=SAMPLE,
        submission_key="off",
        vcf_path=vcf_file,
        assembly="GRCh38",
        sample_ref="s",
        consent_ref="c",
    )

    def engine(cmd, **kwargs):
        _write_results_file(output_root, sub.id, sub.vcf_path)
        return _ok_spawn()

    with patch("api.submission_worker.spawn_tracked", side_effect=engine):
        worker.process_queued_submission(sub)
    assert clinical.genomic_batches == [] and clinical.exceptions == []


def test_a_trio_case_stores_family_observations_inside_the_small_variant_document(
    store, output_root, vcf_file, monkeypatch, vcf_root, tmp_path
):
    import importlib.util

    fam = FIX / "engine_family"
    spec = importlib.util.spec_from_file_location("engine_family_synth_worker", fam / "synth.py")
    synth = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(synth)
    org_dir = vcf_root / str(ORG)
    org_dir.mkdir(parents=True, exist_ok=True)
    (org_dir / "trio.ped").write_text((fam / "trio.ped").read_text().replace("CHILD", "SYNTH_S1"), encoding="utf-8")
    (org_dir / "trio.vcf").write_text(
        (fam / "trio_multi.vcf").read_text().replace("CHILD", "SYNTH_S1"), encoding="utf-8"
    )
    lab = tmp_path / "lab"
    lab.mkdir()
    _write(lab / "family.json", synth.config())
    lab_config = _write(
        lab / "lab.json",
        {
            "schema_version": "geper-lab-analysis-config/1",
            "ordered_layers": ["small_variant"],
            "supplementary": {"family": {"config": "family.json"}},
        },
    )
    clinical = GenomicFakeClinical()
    _, done = _process(
        store,
        output_root,
        vcf_file,
        clinical,
        monkeypatch,
        analysis_inputs={
            "files": {"ped": str((org_dir / "trio.ped").resolve()), "family_vcf": str((org_dir / "trio.vcf").resolve())}
        },
        lab_config=lab_config,
    )
    assert done.status == "complete" and clinical.exceptions == []
    small = _docs(clinical)["small_variant"]
    (section,) = [s for s in small["supplementary_sections"] if s["analysis"] == "family_segregation"]
    assert section["status"] == "completed" and section["proband_id"] == "SYNTH_S1"
    kinds = {o["type"] for o in section["observations"]}
    assert "possible_de_novo" in kinds
    assert section["applied_to_acmg_classification"] is False
    assert all(o["applied_to_acmg_classification"] is False for o in section["observations"])
    assert small["findings"] is not None and gr.validate_document(small) == []


def test_sample_id_falls_back_to_the_vcf_header_when_the_results_record_none(tmp_path):
    import gzip
    from types import SimpleNamespace

    from api import analysis_workflow_step as step

    header = "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tNA12878\n"
    plain, packed = tmp_path / "a.vcf", tmp_path / "b.vcf.gz"
    plain.write_text(header, encoding="utf-8")
    with gzip.open(packed, "wt", encoding="utf-8") as fh:
        fh.write(header)
    results = tmp_path / "geper_results.json"
    results.write_text('{"vcf_samples": []}', encoding="utf-8")
    for vcf in (plain, packed):
        assert step._sample_id(SimpleNamespace(vcf_path=str(vcf), sample_ref="opaque"), str(results)) == "NA12878"
    assert step._sample_id(SimpleNamespace(vcf_path=str(tmp_path / "missing.vcf"), sample_ref="opaque"), str(results)) == "opaque"
