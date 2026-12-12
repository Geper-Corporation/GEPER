"""Reference-data loaders and the assembly policy of the CNV/SV engine.

Assembly policy under test: GRCh38 and GRCh37 are both accepted when EVERY input is on the same build; any disagreement
(call set vs reference data, file header vs declared build, MANE on GRCh37) is refused with AssemblyMismatch. A file that
does not state its build is refused, never assumed.
"""

from __future__ import annotations

import pytest

from engines.cnv_sv import adapter
from engines.cnv_sv import reference_data as rd
from engines.cnv_sv import riggs2020 as rg
from shared.genomic_result import validate_document
from tests.test_engine_cnv_sv_support import (
    GRCH38,
    REPO,
    SCOPE,
    full_bundle,
    passing_qc,
    read,
)


def test_clingen_gene_list_parsed_with_existing_parser_and_locations() -> None:
    recs, prov, skipped = rd.load_clingen_dosage_tsv(read("clingen_gene_curation_synthetic_GRCh38.tsv"), GRCH38)
    by = {r.identifier: r for r in recs}
    assert by["HIGENE1"].hi_score == 3 and by["HIGENE1"].ts_score == 0
    assert (by["HIGENE1"].chrom, by["HIGENE1"].start, by["HIGENE1"].end) == ("1", 1_000_000, 1_100_000)
    assert by["TSGENE1"].established_ts and not by["TSGENE1"].established_hi
    assert skipped == ["SYNNOLOC: no usable Genomic Location"]
    assert prov.version == "08 Dec,2026" and len(prov.content_hash) == 64


def test_clingen_region_list_not_yet_evaluated_is_none_not_zero() -> None:
    recs, _, _ = rd.load_clingen_dosage_tsv(read("clingen_region_curation_synthetic_GRCh38.tsv"), GRCH38)
    assert recs[0].kind == "region" and recs[0].hi_score == 3 and recs[0].ts_score is None


def test_real_clingen_fixture_from_existing_suite_parses() -> None:
    """The existing ClinGen dosage fixture (an excerpt of the real ftp download shape) loads through this engine's loader."""
    text = (REPO / "geper" / "tests" / "fixtures" / "clingen_dosage_sensitivity.tsv").read_text(encoding="utf-8")
    recs, _, _ = rd.load_clingen_dosage_tsv(text, "GRCh38")
    brca1 = next(r for r in recs if r.identifier == "BRCA1")
    assert brca1.hi_score == 3 and brca1.chrom == "17" and brca1.start == 43044295
    cftr = next(r for r in recs if r.identifier == "CFTR")
    assert cftr.hi_score == 30 and cftr.ts_score is None and not cftr.established_hi


def test_clingen_file_on_other_build_is_refused() -> None:
    text = read("clingen_gene_curation_synthetic_GRCh38.tsv").replace("reported on GRCh38", "reported on GRCh37")
    with pytest.raises(rd.AssemblyMismatch):
        rd.load_clingen_dosage_tsv(text, GRCH38)
    recs, _, _ = rd.load_clingen_dosage_tsv(text, "GRCh37")  # supported when the analysis is on GRCh37
    assert recs


def test_file_without_assembly_is_refused_not_assumed() -> None:
    text = read("genes_grch38.tsv").replace("##assembly=GRCh38\n", "")
    with pytest.raises(rd.ReferenceDataError, match="does not state its assembly"):
        rd.load_gene_intervals_tsv(text, GRCH38, source="genes")
    clingen = read("clingen_gene_curation_synthetic_GRCh38.tsv").replace("Genomic Locations are reported on GRCh38", "")
    with pytest.raises(rd.ReferenceDataError):
        rd.load_clingen_dosage_tsv(clingen, GRCH38)


def test_unknown_assembly_refused() -> None:
    with pytest.raises(rd.AssemblyMismatch):
        rd.ReferenceBundle("hg19")
    with pytest.raises(rd.AssemblyMismatch):
        rd.load_gene_intervals_tsv(read("genes_grch38.tsv"), "T2T-CHM13", source="genes")


def test_mane_summary_loader_grch38_only() -> None:
    text = (REPO / "geper" / "tests" / "fixtures" / "mane_summary_stk11_cbarp.tsv").read_text(encoding="utf-8")
    genes, _ = rd.load_mane_summary(text, "GRCh38")
    stk11 = next(g for g in genes if g.symbol == "STK11")
    assert (stk11.chrom, stk11.start, stk11.end, stk11.strand, stk11.protein_coding) == (
        "19",
        1205778,
        1228431,
        "+",
        True,
    )
    with pytest.raises(rd.AssemblyMismatch):
        rd.load_mane_summary(text, "GRCh37")


def test_benign_and_exon_loaders_validate() -> None:
    benign, _ = rd.load_benign_regions_tsv(read("benign_regions_grch38.tsv"), GRCH38, source="b")
    assert {b.cnv_type for b in benign} == {"loss", "gain"}
    with pytest.raises(rd.ReferenceDataError):
        rd.load_benign_regions_tsv("##assembly=GRCh38\nX\t1\t5\t2\tloss\ts\n", GRCH38, source="b")
    with pytest.raises(rd.ReferenceDataError):
        rd.load_exon_structures_json(
            '{"assembly":"GRCh38","genes":{"G":{"chrom":"1","strand":"+","exons":[[10,5]],"cds_start":1,"cds_end":2}}}',
            GRCH38,
            source="e",
        )
    with pytest.raises(rd.AssemblyMismatch):
        rd.load_exon_structures_json(read("exon_structures_grch38.json"), "GRCh37", source="e")


def test_interval_index_matches_brute_force() -> None:
    items = [(f"g{i}", "1", (i * 7919) % 100_000 + 1, (i * 7919) % 100_000 + 1 + (i * 37) % 5_000) for i in range(500)]
    idx = rd.IntervalIndex(items, key=lambda x: (x[1], x[2], x[3]))
    for qs in range(1, 110_000, 4_321):
        qe = qs + 2_500
        brute = sorted(x[0] for x in items if x[2] <= qe and x[3] >= qs)
        assert sorted(x[0] for x in idx.overlapping("1", qs, qe)) == brute
    assert idx.overlapping("2", 1, 10) == []


GRCH37_VCF = (
    "##fileformat=VCFv4.2\n##reference=GRCh37\n##contig=<ID=1,length=249250621>\n"
    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
    "1\t999\tsyn37\tN\t<DEL>\t60\tPASS\tSVTYPE=DEL;END=3000\n"
)


def test_grch38_call_set_with_grch37_reference_data_is_refused() -> None:
    ref37 = rd.ReferenceBundle("GRCh37", genes=[], dosage=[], benign_regions=[])
    vcf = read("golden_cnv_synthetic.vcf").encode()
    with pytest.raises(rd.AssemblyMismatch, match="never mixed"):
        adapter.analyse_vcf(
            vcf_bytes=vcf,
            assembly="GRCh38",
            record_class="cnv",
            reference=ref37,
            sample_id="S",
            run_id="R",
            vcf_name="x.vcf",
            reference_genome={"name": "GRCh38", "version": "p14"},
        )


def test_reference_genome_assembly_must_match() -> None:
    with pytest.raises(rd.AssemblyMismatch):
        adapter.analyse_vcf(
            vcf_bytes=read("golden_cnv_synthetic.vcf").encode(),
            assembly="GRCh38",
            record_class="cnv",
            reference=full_bundle(),
            sample_id="S",
            run_id="R",
            vcf_name="x.vcf",
            reference_genome={"name": "GRCh37", "version": "p13", "assembly": "GRCh37"},
        )


def test_grch37_supported_with_grch37_specific_data() -> None:
    hi = rd.DosageRecord("gene", "SYN37", "1", 1_500, 2_000, 3, 0)
    ref37 = rd.ReferenceBundle(
        "GRCh37",
        genes=[rd.GeneInterval("SYN37", "1", 1_500, 2_000, "protein_coding", "+")],
        dosage=[hi],
        benign_regions=[],
        hi_predictor_counts={},
    )
    doc = adapter.analyse_vcf(
        vcf_bytes=GRCH37_VCF.encode(),
        assembly="GRCh37",
        record_class="cnv",
        reference=ref37,
        sample_id="S",
        run_id="R",
        vcf_name="syn37.vcf",
        reference_genome={"name": "GRCh37", "version": "p13 (synthetic)", "assembly": "GRCh37"},
        qc_metrics=passing_qc(),
        analysed_scope=SCOPE,
        completion_attested_by="test",
    )
    assert validate_document(doc) == []
    assert doc["assembly"] == "GRCh37"
    assert doc["findings"][0]["interpretation"]["classification"] == rg.PATHOGENIC
    assert doc["section_state"] == "positive"
