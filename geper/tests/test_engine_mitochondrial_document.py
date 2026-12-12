"""End to end: synthetic mpileup -> mitochondrial engine -> ``geper-genomic-result/1`` document, validated by the shared module.

Fixtures (fixtures/engine_mitochondrial/*.spec.json) are SYNTHETIC and labelled; population evidence uses the 7 real gnomAD v3.1
chrM records already in the repository (fixtures/gnomad_v3_1_chrM_excerpt.vcf), through the existing snapshot builder and
provider. Passing these tests is engineering evidence only, not validation.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from engines.mitochondrial import engine as mt_engine  # noqa: E402
from engines.mitochondrial.caller import CallerConfig  # noqa: E402
from engines.mitochondrial.engine import QcConfig, run  # noqa: E402
from engines.mitochondrial.pileup import PileupParseError  # noqa: E402
from engines.mitochondrial.reference import grch38_chrm, reference_from_fasta  # noqa: E402
from engines.mitochondrial.synthetic import SiteSpec, het_site, split_strands, write_pileup  # noqa: E402
from pipeline.mtdna import population as pop  # noqa: E402

from shared import analysis_registry as ar  # noqa: E402
from shared import genomic_result as gr  # noqa: E402

HERE = Path(__file__).parent
FIX = HERE / "fixtures" / "engine_mitochondrial"
GNOMAD_EXCERPT = HERE / "fixtures" / "gnomad_v3_1_chrM_excerpt.vcf"
RCRS_FASTA = HERE.parents[1] / "test_data" / "rcrs_raw.fasta"
REGENERATE = os.environ.get("GEPER_MT_REGENERATE_EXPECTED") == "1"

CFG = CallerConfig(
    min_depth=100,
    min_alt_reads=10,
    min_heteroplasmy=0.03,
    min_strand_alt_reads=3,
    source="synthetic engineering-test configuration (not a validated clinical threshold)",
)
QC = QcConfig(min_mean_depth=500, min_fraction_at_min_depth=0.95, source="synthetic engineering-test QC configuration")


@pytest.fixture(scope="module")
def reference():
    return reference_from_fasta(RCRS_FASTA)


@pytest.fixture(scope="module")
def provider(tmp_path_factory):
    rows = [
        pop.parse_gnomad_chrm_vcf_record(line)
        for line in GNOMAD_EXCERPT.read_text().splitlines()
        if not line.startswith("#")
    ]
    assert len(rows) == 7 and all(r is not None for r in rows)
    path = tmp_path_factory.mktemp("mtsnap") / "snap.tsv"
    path.write_text(
        pop.build_snapshot_text(
            rows, source_url="fixture", source_sha256="fixture-excerpt", release="gnomAD v3.1 excerpt"
        )
    )
    return pop.MtPopulationProvider(path)


def render_spec(spec, path, reference):
    sites = {}
    depth = spec["depth"]
    for s in spec["sites"]:
        assert reference.base_at(s["pos"]) == s["ref"], f"spec ref mismatch at {s['pos']}"
        if "alt" in s:
            sites[s["pos"]] = het_site(
                s["ref"], s["alt"], depth, s["alt_reads"], tuple(s["strands"]) if "strands" in s else None
            )
        else:
            sites[s["pos"]] = SiteSpec(
                alleles={s["ref"]: split_strands(depth)}, indels={("ins", s["insertion"]): tuple(s["indel_reads"])}
            )
    write_pileup(
        str(path),
        reference.sequence,
        depth=depth,
        sites=sites,
        depth_overrides=[tuple(x) for x in spec.get("depth_overrides", [])],
        omit=[tuple(x) for x in spec.get("omit", [])],
    )


def run_case(name, tmp_path, reference, provider):
    spec = json.loads((FIX / f"{name}.spec.json").read_text())
    assert spec["label"].startswith("SYNTHETIC")
    path = tmp_path / f"{name}.pileup"
    render_spec(spec, path, reference)
    return run(
        path,
        input_format="mpileup",
        sample_id=f"synthetic-{name}",
        run_id=f"run-{name}",
        reference=reference,
        caller_config=CFG,
        qc_config=QC if spec["qc"] else None,
        population_provider=provider if spec["population"] else None,
        population_unavailable_reason=None if spec["population"] else "no snapshot configured (synthetic case)",
        producer={"tool": "geper.engines.mitochondrial.synthetic", "note": "synthetic test pileup"},
    )


def project(doc):
    """The stable, reviewable part of a document (excludes hashes of temporary paths)."""
    return {
        "section_state": doc["section_state"],
        "section_state_reasons": doc["section_state_reasons"],
        "qc": {
            "verdict": doc["qc"]["verdict"],
            "metrics": [{k: m[k] for k in ("name", "value", "threshold", "verdict")} for m in doc["qc"]["metrics"]],
        },
        "analysed_scope": [s["id"] for s in doc["analysed_scope"]],
        "unanalysed_scope": [[s["id"], s["reason"]] for s in doc["unanalysed_scope"]],
        "record_counts": doc["record_counts"],
        "findings": [
            {
                "finding_id": f["finding_id"],
                "hgvs": f["locus"]["hgvs"],
                "call_status": f["call_status"],
                "call_status_reasons": f["call_status_reasons"],
                "allele_fraction": f["measurement"]["allele_fraction"],
                "ci95_wilson": f["measurement"]["ci95_wilson"],
                "heteroplasmy_state": f["measurement"]["heteroplasmy"].get("state"),
                "classification": f["interpretation"]["classification"],
                "category": f["interpretation"]["category"],
                "criteria": {c: v["status"] for c, v in f["interpretation"]["criteria"].items()},
            }
            for f in doc["findings"]
        ],
    }


@pytest.mark.parametrize("name", ["negative", "positive", "golden", "qc_fail"])
def test_fixture_matches_expected(name, tmp_path, reference, provider):
    doc = run_case(name, tmp_path, reference, provider)
    assert gr.validate_document(doc) == []
    got = project(doc)
    expected_path = FIX / f"{name}.expected.json"
    if REGENERATE:
        expected_path.write_text(json.dumps(got, indent=2) + "\n")
    assert got == json.loads(expected_path.read_text())


@pytest.fixture(scope="module")
def doc(tmp_path_factory, reference, provider):
    return run_case("golden", tmp_path_factory.mktemp("golden"), reference, provider)


class TestGolden:
    def test_valid_shared_document(self, doc):
        assert gr.validate_document(doc) == []
        assert doc["analysis_type"] == "mitochondrial" and doc["assembly"] == "GRCh38"
        assert doc["validation_status"] == ar.validation_status("mitochondrial")
        assert doc["engine"]["name"] == mt_engine.ENGINE_NAME and doc["engine"]["caller_config"]["source"] == CFG.source

    def test_input_checksum(self, doc, tmp_path):
        rendered = tmp_path / "again.pileup"
        render_spec(json.loads((FIX / "golden.spec.json").read_text()), rendered, reference_from_fasta(RCRS_FASTA))
        assert doc["inputs"][0]["sha256"] == hashlib.sha256(rendered.read_bytes()).hexdigest()
        assert doc["inputs"][0]["size_bytes"] == rendered.stat().st_size

    def test_benign_only_on_ba1_and_never_positive(self, doc):
        by_id = {f["finding_id"]: f for f in doc["findings"]}
        for f in doc["findings"]:
            assert f["interpretation"]["category"] != "positive"
            if f["interpretation"]["category"] == "benign":
                assert f["interpretation"]["criteria"]["BA1"]["status"] == "triggered"
        assert by_id["chrM:263:A:G"]["interpretation"]["category"] == "benign"
        assert by_id["chrM:15326:A:G"]["interpretation"]["category"] == "benign"
        assert (
            by_id["chrM:3243:A:G"]["interpretation"]["category"] == "uncertain"
        )  # MELAS: population evidence alone -> VUS
        m8993 = by_id["chrM:8993:T:G"]
        assert m8993["interpretation"]["criteria"]["PM2"]["status"] == "triggered"
        assert m8993["interpretation"]["category"] == "uncertain"
        assert (
            m8993["measurement"]["heteroplasmy"]["state"] == "low_level"
            and "caution" in m8993["measurement"]["heteroplasmy"]
        )

    def test_strand_biased_call_is_uncertain(self, doc):
        f = next(f for f in doc["findings"] if f["finding_id"] == "chrM:12000:C:T")
        assert f["call_status"] == "uncertain" and "strand imbalance" in f["call_status_reasons"][0]

    def test_sub_threshold_allele_not_reported_and_no_call_at_3107(self, doc):
        ids = {f["finding_id"] for f in doc["findings"]}
        assert not any(i.startswith("chrM:5000:") or i.startswith("chrM:3107:") for i in ids)

    def test_low_depth_and_absent_positions_are_unanalysed_never_negative(self, doc):
        un = {s["id"]: s["reason"] for s in doc["unanalysed_scope"]}
        assert set(un) == {"chrM:16000-16100", "chrM:16500-16569"}
        assert all(r.startswith("depth below threshold") for r in un.values())
        assert [s["id"] for s in doc["analysed_scope"]] == ["chrM:1-15999", "chrM:16101-16499"]

    def test_population_provenance_recorded(self, doc, provider):
        prov = {p["source"]: p for p in doc["provenance"]}
        g = prov[pop.SOURCE_NAME]
        assert g["status"] == "version_known" and g["content_hash"] == provider.meta["body_sha256"]
        assert prov["PhyloTree haplogroup assignment"]["status"] == "not_consulted"

    def test_registry_gate_refuses_clinical_presentation(self, doc):
        state, _ = ar.presented_section_state(doc, ar.AUDIENCE_PATIENT)
        assert state == gr.STATE_UNAVAILABLE


def test_without_snapshot_population_is_not_consulted(tmp_path, reference):
    doc = run_case("positive", tmp_path, reference, None)
    (f,) = doc["findings"]
    assert f["interpretation"]["category"] == "unclassified"
    assert f["evidence"][1]["status"] == "not_consulted" and f["evidence"][1]["notes"]
    gn = next(p for p in doc["provenance"] if p["source"].startswith("gnomAD"))
    assert gn["status"] == "not_consulted" and gn["notes"]
    assert doc["section_state"] == "uncertain"


def test_without_qc_configuration_section_is_unavailable(tmp_path, reference, provider):
    spec_path = tmp_path / "neg.pileup"
    render_spec(json.loads((FIX / "negative.spec.json").read_text()), spec_path, reference)
    doc = run(
        spec_path,
        input_format="mpileup",
        sample_id="s",
        run_id="r",
        reference=reference,
        caller_config=CFG,
        population_provider=provider,
    )
    assert gr.validate_document(doc) == []
    assert doc["qc"]["verdict"] == "not_assessed"
    assert doc["section_state"] == "unavailable" and "qc_not_assessed" in doc["section_state_reasons"]
    assert "qc_threshold_not_configured:mean_chrM_depth" in doc["section_state_reasons"]


def test_low_depth_sample_is_unavailable_with_nothing_analysed(tmp_path, reference):
    path = tmp_path / "low.pileup"
    write_pileup(str(path), reference.sequence, depth=40)
    doc = run(
        path, input_format="mpileup", sample_id="s", run_id="r", reference=reference, caller_config=CFG, qc_config=QC
    )
    assert doc["section_state"] == "unavailable"
    assert "qc_failed" in doc["section_state_reasons"] and "analysed_scope_not_stated" in doc["section_state_reasons"]
    assert doc["unanalysed_scope"] == [
        {
            "kind": "region",
            "id": "chrM:1-16569",
            "reason": f"depth below threshold (100x; threshold source: {CFG.source})",
        }
    ]


def test_counts_tsv_input_end_to_end(tmp_path, reference, provider):
    path = tmp_path / "counts.tsv"
    lines = [
        "# SYNTHETIC counts; no patient data",
        "\t".join(("pos", "ref", "A_fwd", "A_rev", "C_fwd", "C_rev", "G_fwd", "G_rev", "T_fwd", "T_rev")),
    ]
    for pos in range(1, 16570):
        ref = reference.base_at(pos)
        counts = dict.fromkeys("ACGT", (0, 0))
        if ref in "ACGT":
            counts[ref] = (500, 500)
        if pos == 3243:
            counts["A"], counts["G"] = (400, 400), (100, 100)
        lines.append("\t".join([str(pos), ref] + [str(x) for b in "ACGT" for x in counts[b]]))
    path.write_text("\n".join(lines) + "\n")
    doc = run(
        path,
        input_format="counts_tsv",
        sample_id="s",
        run_id="r",
        reference=reference,
        caller_config=CFG,
        qc_config=QC,
        population_provider=provider,
    )
    assert gr.validate_document(doc) == []
    # 3107 ('N') carries no reads in this TSV, so it is the one unanalysed position.
    assert [s["id"] for s in doc["unanalysed_scope"]] == ["chrM:3107-3107"]
    (f,) = doc["findings"]
    assert f["finding_id"] == "chrM:3243:A:G" and f["measurement"]["allele_fraction"] == 0.2
    assert doc["inputs"][0]["format"] == "counts_tsv"


def test_pileup_against_a_different_contig_is_refused(tmp_path):
    path = tmp_path / "mt.pileup"
    path.write_text("MT\t1\tG\t1\t.\tI\n")
    with pytest.raises(PileupParseError, match="not the declared mitochondrial contig"):
        run(
            path,
            input_format="mpileup",
            sample_id="s",
            run_id="r",
            reference=grch38_chrm("chrM"),
            caller_config=CFG,
            qc_config=QC,
        )


def test_unknown_input_format_refused(tmp_path):
    with pytest.raises(ValueError, match="input_format"):
        run(tmp_path / "x", input_format="bam", sample_id="s", run_id="r", reference=grch38_chrm(), caller_config=CFG)


@pytest.mark.per_test_timeout(600)
def test_performance_full_chrm_at_5000x(tmp_path, reference, capsys):
    """Benchmark: a full 16,569-position mpileup at 5,000x (about 166 MB). The timing is printed for the engine docs."""
    path = tmp_path / "deep.pileup"
    t0 = time.perf_counter()
    with open(path, "w", encoding="ascii") as fh:
        ref_line = "^]" + "." * 2500 + "," * 2499 + ",$"
        quals = "I" * 5000
        for pos in range(1, 16570):
            ref = reference.base_at(pos)
            if ref == "N":
                fh.write(f"chrM\t{pos}\tN\t5000\t{'*' * 2500}{'#' * 2500}\t{quals}\n")
            elif pos % 1000 == 0:  # a 10 % heteroplasmy every 1 kb, with an insertion token
                alt = "C" if ref != "C" else "T"
                bases = "^]" + "." * 2250 + "+1A" + "," * 2250 + alt * 250 + alt.lower() * 250
                fh.write(f"chrM\t{pos}\t{ref}\t5000\t{bases}\t{quals}\n")
            else:
                fh.write(f"chrM\t{pos}\t{ref}\t5000\t{ref_line}\t{quals}\n")
    t1 = time.perf_counter()
    doc = run(
        path,
        input_format="mpileup",
        sample_id="perf",
        run_id="perf",
        reference=reference,
        caller_config=CFG,
        qc_config=QC,
    )
    t2 = time.perf_counter()
    size_mb = path.stat().st_size / 1e6
    with capsys.disabled():
        print(
            f"\nmitochondrial engine benchmark: {size_mb:.0f} MB pileup, 16,569 positions at 5,000x; "
            f"generate {t1 - t0:.2f} s, analyse (sha256 + parse + call + document) {t2 - t1:.2f} s"
        )
    assert gr.validate_document(doc) == []
    assert doc["section_state"] == "uncertain"  # 16 heteroplasmic calls, population not consulted
    assert len(doc["findings"]) == 16 and all(f["measurement"]["allele_fraction"] == 0.1 for f in doc["findings"])
    assert t2 - t1 < 300
