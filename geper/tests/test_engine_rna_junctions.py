"""RNA engine: junction classification, PSI-like usage math, gene expression scope and focus-variant observations.

Synthetic annotation (geper/tests/fixtures/engine_rna/annotation.gtf):
  GENEA (GA) chr1 +  exons 1000-1100, 2000-2100, 3000-3100, 4000-4100
  GENEB (GB) chr1 -  exons 10000-10200, 11000-11100, 12000-12300
  GENEC (GC) chr2 +  three exons, no reads;  GENED (GD) chr2 single exon;  GENEE (GE) chr3 + two exons
"""

from __future__ import annotations

from pathlib import Path
from typing import List, Optional, Sequence

import pytest

from engines.rna import FocusVariant, RnaConfig, analyse_junctions, classify_junction, parse_gtf, parse_sj_out_tab
from engines.rna.common import ContigStyles, ParseIssues
from engines.rna.junctions import Junction, SjParse, usage_ratio

FIX = Path(__file__).resolve().parent / "fixtures" / "engine_rna"
ANN = parse_gtf(FIX / "annotation.gtf")
CFG = RnaConfig.engineering_defaults()


def _j(chrom: str, start: int, end: int, strand: str = "+", reads: int = 10) -> Junction:
    return Junction(chrom, chrom, start, end, strand, 1, 0, reads, 0, 30, 1, "")


def _sj(rows: Sequence[Junction]) -> SjParse:
    return SjParse(list(rows), ParseIssues(), ContigStyles(), len(rows))


def _event(chrom: str, start: int, end: int, strand: str = "+") -> str:
    return classify_junction(_j(chrom, start, end, strand), ANN)[0]


# ── classification ────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_annotated_normal_junction() -> None:
    event, strand, genes, detail = classify_junction(_j("1", 1101, 1999), ANN)
    assert (event, strand, genes) == ("annotated", "+", ["GA"])
    assert detail["annotated_in_transcripts"] == ["TA1"]


def test_exon_skipping_single_and_double() -> None:
    event, _, genes, detail = classify_junction(_j("1", 1101, 2999), ANN)
    assert event == "exon_skipping" and genes == ["GA"]
    assert detail["skipping"][0]["skipped_exons"] == [{"exon_number": 2, "start": 2000, "end": 2100}]
    _, _, _, d2 = classify_junction(_j("1", 1101, 3999), ANN)
    assert [e["exon_number"] for e in d2["skipping"][0]["skipped_exons"]] == [2, 3]


def test_exon_skipping_minus_strand_numbering() -> None:
    event, _, _, detail = classify_junction(_j("1", 10201, 11999, "-"), ANN)
    assert event == "exon_skipping"
    assert detail["skipping"][0]["skipped_exons"] == [{"exon_number": 2, "start": 11000, "end": 11100}]


def test_cryptic_donor_and_acceptor_plus_strand() -> None:
    # + strand: intron first base = donor side. Known donor (1101) + new acceptor -> cryptic acceptor.
    assert _event("1", 1101, 1949, "+") == "cryptic_acceptor"
    # new donor + known acceptor (1999) -> cryptic donor
    assert _event("1", 1151, 1999, "+") == "cryptic_donor"


def test_cryptic_donor_and_acceptor_minus_strand() -> None:
    # - strand: intron LAST base = donor side. Known left (10201, acceptor) + new right -> cryptic donor.
    assert _event("1", 10201, 10949, "-") == "cryptic_donor"
    # new left (acceptor) + known right (10999, donor) -> cryptic acceptor
    assert _event("1", 10251, 10999, "-") == "cryptic_acceptor"


def test_strand_inferred_from_gene_when_star_strand_undefined() -> None:
    assert _event("1", 1101, 1949, ".") == "cryptic_acceptor"  # GENEA is +


def test_novel_combination_unannotated_both_and_intergenic() -> None:
    # 2101 is an intron start of TA1 and 10999 an intron end of TB1 (different genes/strand) -> no transcript explains it
    assert _event("1", 3101, 10999, "+") == "novel_exon_combination"
    assert _event("1", 1500, 1600, "+") == "unannotated_both_ends"
    assert _event("3", 50000, 50500, "+") == "intergenic"


# ── usage math ────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_usage_ratio() -> None:
    assert usage_ratio(40, 140) == pytest.approx(40 / 140)
    assert usage_ratio(0, 0) == 0.0


def test_psi_like_usage_on_fixture() -> None:
    sj = parse_sj_out_tab(FIX / "SJ.out.tab")
    ja = analyse_junctions(sj, ANN, CFG, tissue="blood")
    by = {(c.junction.start, c.junction.end): c for c in ja.calls}
    skip = by[(1101, 2999)]
    # shares donor 1101 with the annotated intron 1101-1999 (100 reads); acceptor 2999 with 2101-2999 (60 reads)
    assert skip.donor_usage == pytest.approx(40 / (40 + 100))
    assert skip.acceptor_usage == pytest.approx(40 / (40 + 60))
    # annotated intron 2101-2999: donor 2101 shared with cryptic 2101-2949 (3 reads)
    assert by[(2101, 2999)].donor_usage == pytest.approx(60 / 63)
    # minus strand: donor is the intron last base. 10201-10949 shares 10201 (acceptor side) with 10201-10999 (50 reads)
    cd = by[(10201, 10949)]
    assert cd.acceptor_usage == pytest.approx(20 / 70)
    assert cd.donor_usage == pytest.approx(1.0)


def test_thresholds_gate_reporting() -> None:
    sj = parse_sj_out_tab(FIX / "SJ.out.tab")
    ja = analyse_junctions(sj, ANN, CFG, tissue="blood")
    ids = [f["finding_id"] for f in ja.findings]
    assert ids == ["rna:junction:1:1101-2999:+", "rna:junction:1:10201-10949:-"]
    # the 3-read cryptic acceptor is below junction_min_unique_reads and is not reported
    assert "rna:junction:1:2101-2949:+" not in ids
    assert ja.record_counts == {"detected": 9, "uncertain": 1, "unsupported": 0, "invalid": 0}
    assert ja.out_of_scope_rows == {"chrUn_KI270742v1": 1}
    for f in ja.findings:
        assert f["interpretation"]["category"] == "unclassified"
        assert f["raw_record"]["thresholds"]["junction_min_unique_reads"]["source"]


def test_min_usage_threshold() -> None:
    rows = [_j("1", 1101, 1999, reads=1000), _j("1", 1101, 2999, reads=20), _j("1", 2101, 2999, reads=1000)]
    ja = analyse_junctions(_sj(rows), ANN, CFG, tissue="blood")
    assert ja.findings == []  # 20 reads but usage 20/1020 < 0.10
    rows[1] = _j("1", 1101, 2999, reads=200)
    ja = analyse_junctions(_sj(rows), ANN, CFG, tissue="blood")
    assert [f["raw_record"]["event"] for f in ja.findings] == ["exon_skipping"]


# ── expression scope ──────────────────────────────────────────────────────────────────────────────────────────────────────
def test_not_expressed_and_single_exon_genes_are_unanalysed() -> None:
    sj = parse_sj_out_tab(FIX / "SJ.out.tab")
    ja = analyse_junctions(sj, ANN, CFG, tissue="blood")
    assert ja.expressed_genes == ["GA", "GB", "GE"]
    assert ja.not_expressed_genes == ["GC"]
    assert ja.single_exon_genes == ["GD"]


def test_genes_of_interest_restricts_scope() -> None:
    sj = parse_sj_out_tab(FIX / "SJ.out.tab")
    ja = analyse_junctions(sj, ANN, CFG, tissue="blood", genes_of_interest=["GENEB", "GENEC"])
    assert ja.expressed_genes == ["GB"] and ja.not_expressed_genes == ["GC"]
    assert [f["raw_record"]["event"] for f in ja.findings] == ["cryptic_donor"]


def test_contig_absent_from_annotation_is_unsupported() -> None:
    rows = [_j("1", 1101, 1999, reads=50), _j("5", 100, 200, reads=50)]
    ja = analyse_junctions(_sj(rows), ANN, CFG, tissue="blood")
    assert ja.record_counts["unsupported"] == 1 and ja.unsupported_rows == {"5": 1}


# ── focus variants ────────────────────────────────────────────────────────────────────────────────────────────────────────
def _focus(variants: List[FocusVariant], genes: Optional[List[str]] = None):  # type: ignore[no-untyped-def]
    sj = parse_sj_out_tab(FIX / "SJ.out.tab")
    return analyse_junctions(sj, ANN, CFG, tissue="blood", focus_variants=variants, genes_of_interest=genes)


def test_focus_supporting_when_variant_in_skipped_exon() -> None:
    ja = _focus([FocusVariant("V1", "chr1", 2050)])
    f = ja.focus_findings[0]
    assert f["interpretation"]["classification"] == "RNA observation supporting aberrant splicing near variant V1"
    assert f["interpretation"]["category"] == "unclassified"
    assert f["interpretation"]["scheme"] == "observation; no validated RNA interpretation standard implemented"
    assert f["raw_record"]["supporting_events"] == ["rna:junction:1:1101-2999:+"]
    assert f["call_status"] == "detected"


def test_focus_supporting_by_window_near_cryptic_site() -> None:
    ja = _focus([FocusVariant("V4", "1", 10960, gene="GENEB")])
    assert ja.focus_findings[0]["raw_record"]["supporting_events"] == ["rna:junction:1:10201-10949:-"]


def test_focus_not_supporting_with_local_coverage() -> None:
    ja = _focus([FocusVariant("V2", "3", 30050)])
    f = ja.focus_findings[0]
    assert "not supporting" in f["interpretation"]["classification"]
    assert f["call_status"] == "detected" and f["raw_record"]["local_junction_unique_reads"] == 30


def test_focus_not_supporting_without_local_coverage_is_uncertain() -> None:
    ja = _focus([FocusVariant("V5", "1", 3600)])  # deep in GENEA intron 3; no junction end within 250 bp
    f = ja.focus_findings[0]
    assert "not supporting" in f["interpretation"]["classification"] and f["call_status"] == "uncertain"


def test_focus_in_unexpressed_gene_is_unanalysed_not_negative() -> None:
    ja = _focus([FocusVariant("V3", "chr2", 5050)])
    assert ja.focus_findings == []
    assert ja.focus_unanalysed == [
        {
            "kind": "locus",
            "id": "V3 (chr2:5050)",
            "sub_analysis": "splice_junctions_focus",
            "reason": "not expressed in this tissue",
        }
    ]


def test_focus_outside_genes_or_contigs_is_unanalysed() -> None:
    ja = _focus([FocusVariant("V6", "chr3", 90000), FocusVariant("V7", "chr9", 5)])
    reasons = [u["reason"] for u in ja.focus_unanalysed]
    assert reasons == [
        "variant not within an annotated multi-exon gene",
        "variant contig absent from the transcript annotation",
    ]


def test_focus_variant_validation() -> None:
    with pytest.raises(ValueError):
        FocusVariant.from_mapping({"variant_id": "x", "chrom": "1", "pos": 0})
    with pytest.raises(ValueError):
        FocusVariant.from_mapping({"chrom": "1", "pos": 5})
