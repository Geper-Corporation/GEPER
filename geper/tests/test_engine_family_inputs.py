"""geper/engines/family/genotypes.py and genes.py: trio ingestion (multi-sample vs three VCFs, gVCF, variant-only, gzip),
normalisation, malformed-input refusal and gene sources. SYNTHETIC data only."""

from __future__ import annotations

import gzip
import importlib.util
import json
from pathlib import Path

import pytest

from engines.family import FamilyRefusal, analyse_family
from engines.family.genes import load_gene_intervals, load_results_genes
from engines.family.genotypes import ingest_multi_sample, ingest_single_sample_vcfs, normalise

FIX = Path(__file__).parent / "fixtures" / "engine_family"
_spec = importlib.util.spec_from_file_location("engine_family_synth", FIX / "synth.py")
assert _spec is not None and _spec.loader is not None
synth = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(synth)

PED = str(FIX / "trio.ped")
MULTI = str(FIX / "trio_multi.vcf")
GENES = str(FIX / "genes.bed")


def _run(vcf_paths, **kw):
    kw.setdefault("config", synth.config())
    return analyse_family(ped_path=PED, proband_id="CHILD", vcf_paths=vcf_paths, assembly="GRCh38", **kw)


def _singles(tmp_path, mode, sites=None):
    sites = synth.SITES if sites is None else sites
    paths = {}
    for i, sid in enumerate(synth.IDS):
        p = tmp_path / f"{sid}.{mode}.vcf"
        p.write_text(synth.single_sample_vcf(sites, i, mode=mode))
        paths[sid] = str(p)
    return paths


def _comparable(section):
    return {k: section[k] for k in ("status", "observations", "filtered_candidates", "findings")} | {
        "mendel": {k: v for k, v in section["qc"]["metrics"].items() if k != "inconsistent_examples"}
    }


def test_committed_fixtures_match_the_generator():
    assert (FIX / "trio_multi.vcf").read_text() == synth.multi_sample_vcf()
    assert (FIX / "trio.ped").read_text() == synth.PED_TEXT
    assert (FIX / "genes.bed").read_text() == synth.GENES_BED


def test_multi_sample_and_three_vcf_inputs_are_equivalent(tmp_path):
    multi = _run(MULTI, gene_intervals_path=GENES)
    three = _run(_singles(tmp_path, "explicit"), gene_intervals_path=GENES)
    assert multi["input"]["mode"] == "multi_sample" and three["input"]["mode"] == "single_sample_vcfs"
    assert _comparable(multi) == _comparable(three)
    assert multi["status"] == "completed"


def test_gzip_input_gives_the_same_result(tmp_path):
    gz = tmp_path / "trio.vcf.gz"
    with gzip.open(gz, "wt", encoding="utf-8") as fh:
        fh.write(synth.multi_sample_vcf())
    assert _comparable(_run(str(gz), gene_intervals_path=GENES)) == _comparable(_run(MULTI, gene_intervals_path=GENES))


def test_chr_prefixed_names_are_normalised(tmp_path):
    p = tmp_path / "chr.vcf"
    p.write_text(synth.multi_sample_vcf(prefix="chr"))
    assert _comparable(_run(str(p), gene_intervals_path=GENES)) == _comparable(_run(MULTI, gene_intervals_path=GENES))


def test_vcf_paths_mapping_to_one_file_is_multi_sample():
    out = _run({sid: MULTI for sid in synth.IDS})
    assert out["input"]["mode"] == "multi_sample"


def test_missing_parental_site_is_unknown_never_hom_ref(tmp_path):
    """Variant-only single-sample VCFs (what per-sample FreeBayes produces): the parents' hom-ref sites are absent."""
    out = _run(_singles(tmp_path, "variant_only"))
    assert out["status"] == "completed"
    assert not [o for o in out["observations"] if o["type"].startswith("possible_de_novo")]
    undetermined = next(u for u in out["unanalysed"] if u["id"] == "de_novo_status_undetermined")
    loci = {(e["locus"]["chrom"], e["locus"]["pos"]) for e in undetermined["examples"]}
    assert {("2", 1000), ("2", 4000), ("X", 1_000_000), ("X", 6_000_000)} <= loci
    assert {u["id"] for u in out["unanalysed"]} >= {"father_absent_sites", "mother_absent_sites"}
    assert out["input"]["coverage"]["father"] == "variant_only"
    assert "No de novo candidate passed" in out["statement"] and "not evidence" in out["statement"]


def test_gvcf_reference_blocks_make_a_parent_hom_ref(tmp_path):
    paths = _singles(tmp_path, "gvcf")
    trio = ingest_single_sample_vcfs(
        {r: paths[i] for r, i in zip(("proband", "father", "mother"), synth.IDS)}, "GRCh38"
    )
    assert trio.coverage == {r: "all_sites_or_gvcf" for r in ("proband", "father", "mother")}
    call = trio.sites[("2", 1000, "C", "T")][1]
    assert call is not None and call.source == "reference_block" and call.alleles == (0, 0) and call.dp == 40
    out = _run(paths)
    de_novo = next(o for o in out["observations"] if o["observation_id"] == "family:de_novo:2:1000:C>T")
    assert "father_allele_balance" in de_novo["filters_not_evaluable"]
    assert any(f.startswith("father_hom_ref_from_reference_block") for f in de_novo["flags"])


def test_a_site_in_a_gap_between_reference_blocks_stays_unknown(tmp_path):
    sites = [s for s in synth.SITES if not (s[0] == "2" and s[1] == 1000)]
    paths = _singles(tmp_path, "gvcf", sites)
    child = tmp_path / "child_extra.vcf"
    child.write_text(synth.single_sample_vcf(synth.SITES, 0, mode="gvcf"))
    paths["CHILD"] = str(child)
    trio = ingest_single_sample_vcfs(
        {"proband": paths["CHILD"], "father": paths["DAD"], "mother": paths["MOM"]}, "GRCh38"
    )
    assert trio.sites[("2", 1000, "C", "T")][1:] == [None, None]


def test_reference_block_must_cover_the_whole_deletion(tmp_path):
    header = synth._header(["DAD"], extra=['##ALT=<ID=NON_REF,Description="x">'])
    body = ["2\t100\t.\tA\t<NON_REF>\t.\t.\tEND=101\tGT:GQ:MIN_DP\t0/0:50:30"]
    (tmp_path / "dad.g.vcf").write_text("\n".join(header + body) + "\n")
    child_h = synth._header(["CHILD"])
    child_body = [
        "2\t100\t.\tACGT\tA\t50\tPASS\t.\tGT:GQ:DP:AD\t0/1:99:40:20,20",
        "2\t101\t.\tC\tT\t50\tPASS\t.\tGT:GQ:DP:AD\t0/1:99:40:20,20",
    ]
    (tmp_path / "child.vcf").write_text("\n".join(child_h + child_body) + "\n")
    (tmp_path / "mom.vcf").write_text("\n".join(synth._header(["MOM"])) + "\n")
    trio = ingest_single_sample_vcfs(
        {
            "proband": str(tmp_path / "child.vcf"),
            "father": str(tmp_path / "dad.g.vcf"),
            "mother": str(tmp_path / "mom.vcf"),
        },
        "GRCh38",
    )
    assert trio.sites[("2", 100, "ACGT", "A")][1] is None  # block ends at 101; deletion spans 100-103
    snv = trio.sites[("2", 101, "C", "T")][1]
    assert snv is not None and snv.alleles == (0, 0)
    assert trio.sites[("2", 101, "C", "T")][2] is None  # mother variant-only: unknown


def test_normalisation_trims_shared_bases():
    assert normalise("chr1", 100, "ATG", "AG") == ("1", 100, "AT", "A")
    assert normalise("1", 100, "CA", "CT") == ("1", 101, "A", "T")
    assert normalise("chrM", 5, "a", "g") == ("MT", 5, "A", "G")


def test_multiallelic_and_symbolic_records_are_counted_not_analysed(tmp_path):
    h = synth._header(synth.IDS)
    body = [
        "1\t500\t.\tA\tG,T\t50\tPASS\t.\tGT\t1/2\t0/1\t0/2",
        "1\t600\t.\tA\t<DEL>\t50\tPASS\tEND=900\tGT\t0/1\t0/0\t0/0",
        "GL000192.1\t10\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\t0/0\t0/0",
    ]
    p = tmp_path / "x.vcf"
    p.write_text("\n".join(h + body) + "\n")
    trio = ingest_multi_sample(str(p), synth.IDS, "GRCh38")
    assert trio.sites == {}
    assert trio.skipped == {
        "multiallelic_not_decomposed": 1,
        "symbolic_alt_not_analysed": 1,
        "non_primary_contig": 1,
    }


@pytest.mark.parametrize(
    "line, reason_prefix",
    [
        ("1\t100\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\t0/0", "vcf_record_column_count"),
        ("1\t100\t.\tA\tG\t50\tPASS\t.\tGT\t0/x\t0/0\t0/0", "vcf_genotype_invalid"),
        ("1\t100\t.\tA\tG\t50\tPASS\t.\tGT\t0/3\t0/0\t0/0", "vcf_genotype_allele_out_of_range"),
        ("1\t100\t.\tA\tG\t50\tPASS\t.\tGT\t0/1:5\t0/0\t0/0", "vcf_sample_more_values_than_format"),
        ("1\t100\t.\tZ\tG\t50\tPASS\t.\tGT\t0/1\t0/0\t0/0", "vcf_record_malformed"),
    ],
)
def test_malformed_records_are_refused(tmp_path, line, reason_prefix):
    p = tmp_path / "bad.vcf"
    p.write_text("\n".join(synth._header(synth.IDS) + [line]) + "\n")
    with pytest.raises(FamilyRefusal) as exc:
        _run(str(p))
    assert exc.value.reasons[0].startswith(reason_prefix)


def test_malformed_position_fixture_is_refused():
    with pytest.raises(FamilyRefusal) as exc:
        _run(str(FIX / "malformed_position.vcf"))
    assert exc.value.reasons == ["vcf_position_invalid:malformed_position.vcf:line4"]


def test_missing_header_is_refused(tmp_path):
    p = tmp_path / "nohdr.vcf"
    p.write_text("1\t100\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\t0/0\t0/0\n")
    with pytest.raises(FamilyRefusal):
        _run(str(p))


def test_contig_lengths_contradicting_the_assembly_are_refused():
    with pytest.raises(FamilyRefusal) as exc:
        analyse_family(ped_path=PED, proband_id="CHILD", vcf_paths=MULTI, assembly="GRCh37", config=synth.config())
    assert any(r.startswith("contig_length_contradicts_GRCh37") for r in exc.value.reasons)


def test_unsupported_assembly_is_refused():
    with pytest.raises(FamilyRefusal):
        analyse_family(ped_path=PED, proband_id="CHILD", vcf_paths=MULTI, assembly="hg19", config=synth.config())


def test_parent_sample_absent_from_multi_sample_vcf_is_unavailable(tmp_path):
    p = tmp_path / "duo.vcf"
    p.write_text(synth.multi_sample_vcf(samples=("CHILD", "DAD", "SOMEONE")))
    out = _run(str(p))
    assert out["status"] == "unavailable" and out["status_reasons"] == ["sample_missing_from_vcf:mother:MOM"]
    assert out["observations"] == []


def test_parent_vcf_not_supplied_is_unavailable(tmp_path):
    paths = _singles(tmp_path, "explicit")
    del paths["MOM"]
    out = _run(paths)
    assert out["status"] == "unavailable" and out["status_reasons"] == ["vcf_missing_for:mother:MOM"]


def test_single_sample_input_with_several_samples_is_refused(tmp_path):
    paths = _singles(tmp_path, "explicit")
    paths["DAD"] = MULTI
    with pytest.raises(FamilyRefusal) as exc:
        _run(paths)
    assert exc.value.reasons == ["single_sample_vcf_expected:father:3_samples"]


def test_vcf_paths_shape_is_validated():
    with pytest.raises(FamilyRefusal):
        _run([MULTI, MULTI])


# ── gene sources ────────────────────────────────────────────────────────────────────────────────────────────────────────


def test_gene_intervals_use_bed_coordinates():
    iv = load_gene_intervals(GENES, "GRCh38")
    assert iv.genes_at("3", 10000) == {"GENEA"}  # BED start 9999 = 1-based 10000
    assert iv.genes_at("3", 9999) == set()
    assert iv.genes_at("3", 20000) == {"GENEA"} and iv.genes_at("3", 20001) == set()


@pytest.mark.parametrize(
    "text, reason",
    [
        ("3\t1\t5\tG\n", "gene_intervals_assembly_line_missing"),
        ("#assembly=GRCh37\n3\t1\t5\tG\n", "gene_intervals_assembly_contradicts:GRCh37!=GRCh38"),
        ("#assembly=GRCh38\n3\tx\t5\tG\n", "gene_intervals_malformed:line2"),
        ("#assembly=GRCh38\n3\t5\t5\tG\n", "gene_intervals_empty_interval:line2"),
        ("#assembly=GRCh38\n", "gene_intervals_empty"),
    ],
)
def test_bad_gene_interval_files_are_refused(tmp_path, text, reason):
    p = tmp_path / "g.bed"
    p.write_text(text)
    with pytest.raises(FamilyRefusal) as exc:
        load_gene_intervals(str(p), "GRCh38")
    assert exc.value.reasons == [reason]


def test_results_json_gene_symbols_follow_the_adapter_precedence():
    genes = load_results_genes(str(FIX / "results_subset.json"), "GRCh38")
    assert genes == {
        ("3", 11000, "C", "T"): {"GENEA"},
        ("3", 12000, "G", "A"): {"GENEA"},
        ("3", 31000, "C", "T"): {"GENEB"},
    }


def test_results_json_assembly_contradiction_is_refused(tmp_path):
    doc = json.loads((FIX / "results_subset.json").read_text())
    doc["assembly"] = "GRCh37"
    p = tmp_path / "r.json"
    p.write_text(json.dumps(doc))
    with pytest.raises(FamilyRefusal):
        load_results_genes(str(p), "GRCh38")


def test_results_json_without_variants_is_refused(tmp_path):
    p = tmp_path / "r.json"
    p.write_text("{}")
    with pytest.raises(FamilyRefusal):
        load_results_genes(str(p), "GRCh38")
