"""RNA engine: parsers (GTF, STAR SJ.out.tab, STAR Log.final.out, counts matrix, Arriba, STAR-Fusion). Synthetic data only."""

from __future__ import annotations

import gzip
from pathlib import Path

import pytest

from engines.rna import (
    RnaConfig,
    RnaInputError,
    canonical_contig,
    parse_arriba,
    parse_counts_matrix,
    parse_gtf,
    parse_sj_out_tab,
    parse_star_fusion,
    parse_star_log_final,
    qc_from_log,
)

FIX = Path(__file__).resolve().parent / "fixtures" / "engine_rna"
CFG = RnaConfig.engineering_defaults()


def _write(tmp_path: Path, name: str, text: str) -> Path:
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


# ── contigs ───────────────────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "raw,canon", [("chr1", "1"), ("1", "1"), ("chrX", "X"), ("x", "X"), ("chrM", "MT"), ("MT", "MT"), ("M", "MT")]
)
def test_canonical_contig(raw: str, canon: str) -> None:
    assert canonical_contig(raw) == canon


# ── GTF ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_gtf_fixture_structure() -> None:
    ann = parse_gtf(FIX / "annotation.gtf")
    assert ann.declared_build == "GRCh38"
    assert set(ann.genes) == {"GA", "GB", "GC", "GD", "GE"}
    assert ann.transcripts["TA1"].exons == [(1000, 1100), (2000, 2100), (3000, 3100), (4000, 4100)]
    assert ("1", 1101, 1999) in ann.introns and ("1", 3101, 3999) in ann.introns
    assert ann.genes["GA"].start == 1000 and ann.genes["GA"].end == 4100
    # minus-strand exon numbering is transcriptional
    tb = ann.transcripts["TB1"]
    assert tb.exon_number(0) == 3 and tb.exon_number(2) == 1
    assert ann.issues.invalid == 0 and ann.contig_styles.summary() == "ucsc"


def test_gtf_malformed_lines_are_counted(tmp_path: Path) -> None:
    text = (
        '1\tS\texon\t10\t20\t.\t+\t.\tgene_id "G"; transcript_id "T";\n'
        '1\tS\texon\tten\t20\t.\t+\t.\tgene_id "G"; transcript_id "T";\n'  # non-integer
        '1\tS\texon\t30\t20\t.\t+\t.\tgene_id "G"; transcript_id "T";\n'  # out of order
        '1\tS\texon\t30\t40\t.\t?\t.\tgene_id "G"; transcript_id "T";\n'  # strand
        '1\tS\texon\t30\t40\t.\t+\t.\tgene_id "G";\n'  # no transcript id
        "1\tS\texon\t30\t40\n"  # columns
    )
    ann = parse_gtf(_write(tmp_path, "a.gtf", text))
    assert ann.issues.invalid == 5
    assert ann.declared_build is None


def test_gtf_build_header_and_gff3_refusal(tmp_path: Path) -> None:
    ann = parse_gtf(
        _write(
            tmp_path, "e.gtf", '#!genome-build GRCh37.p13\n1\tS\texon\t1\t5\t.\t+\t.\tgene_id "G"; transcript_id "T";\n'
        )
    )
    assert ann.declared_build == "GRCh37"
    with pytest.raises(RnaInputError, match="GFF3"):
        parse_gtf(_write(tmp_path, "g.gff3", "##gff-version 3\n"))


def test_gtf_gzip_read_by_magic(tmp_path: Path) -> None:
    p = tmp_path / "a.gtf.gz"
    with gzip.open(p, "wt", encoding="utf-8") as fh:
        fh.write((FIX / "annotation.gtf").read_text(encoding="utf-8"))
    assert set(parse_gtf(p).genes) == {"GA", "GB", "GC", "GD", "GE"}


# ── SJ.out.tab ────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_sj_fixture() -> None:
    sj = parse_sj_out_tab(FIX / "SJ.out.tab")
    assert len(sj.junctions) == 11 and sj.issues.invalid == 0
    j = sj.junctions[1]
    assert (j.chrom, j.start, j.end, j.strand, j.unique_reads, j.multi_reads, j.max_overhang) == (
        "1",
        1101,
        2999,
        "+",
        40,
        0,
        48,
    )
    assert sj.junctions[5].strand == "-"


def test_sj_malformed_lines_are_invalid(tmp_path: Path) -> None:
    rows = [
        "chr1\t100\t200\t1\t1\t0\t5\t0\t20",  # ok
        "chr1\t100\t200\t1\t1\t0\t5\t0",  # 8 columns
        "chr1\t100\tx\t1\t1\t0\t5\t0\t20",  # non-integer
        "chr1\t300\t200\t1\t1\t0\t5\t0\t20",  # out of order
        "chr1\t100\t200\t3\t1\t0\t5\t0\t20",  # strand 3
        "chr1\t100\t200\t1\t7\t0\t5\t0\t20",  # motif 7
        "chr1\t100\t200\t1\t1\t2\t5\t0\t20",  # annotated 2
        "chr1\t100\t300\t1\t1\t0\t-5\t0\t20",  # negative reads
        "1\t100\t200\t1\t1\t0\t9\t0\t20",  # duplicate of row 1 after canonicalisation
    ]
    sj = parse_sj_out_tab(_write(tmp_path, "SJ.out.tab", "\n".join(rows) + "\n"))
    assert len(sj.junctions) == 1
    assert sj.issues.invalid == 8
    assert sj.data_lines == 9
    assert any("duplicate" in e for e in sj.issues.examples)


# ── Log.final.out / QC ────────────────────────────────────────────────────────────────────────────────────────────────────
def test_star_log_parsing_and_qc_pass() -> None:
    log = parse_star_log_final(FIX / "Log.final.out")
    assert log.number("Number of input reads") == 30_000_000
    assert log.number("Uniquely mapped reads %") == 88.5
    assert log.number("Mismatch rate per base, %") == 0.30
    qc, notes = qc_from_log(log, CFG)
    assert qc["verdict"] == "pass" and notes == []
    assert all(m["threshold_source"] for m in qc["metrics"])


def test_qc_failure_and_missing_metric(tmp_path: Path) -> None:
    text = (FIX / "Log.final.out").read_text(encoding="utf-8").replace("88.50%", "41.00%")
    qc, _ = qc_from_log(parse_star_log_final(_write(tmp_path, "Log.final.out", text)), CFG)
    assert qc["verdict"] == "fail"
    assert {m["name"]: m["verdict"] for m in qc["metrics"]}["star_uniquely_mapped_reads_pct"] == "fail"

    text2 = "\n".join(
        line for line in (FIX / "Log.final.out").read_text(encoding="utf-8").splitlines() if "Mismatch rate" not in line
    )
    qc2, _ = qc_from_log(parse_star_log_final(_write(tmp_path, "Log2.final.out", text2)), CFG)
    assert qc2["verdict"] == "not_assessed"
    assert {m["name"]: m["verdict"] for m in qc2["metrics"]}["star_mismatch_rate_per_base_pct"] == "not_assessed"


def test_qc_without_log_is_not_assessed() -> None:
    qc, notes = qc_from_log(None, CFG)
    assert qc["verdict"] == "not_assessed" and all(m["value"] is None for m in qc["metrics"]) and notes


def test_qc_unparsable_value_is_not_assessed(tmp_path: Path) -> None:
    text = (FIX / "Log.final.out").read_text(encoding="utf-8").replace("30000000", "thirty million")
    qc, _ = qc_from_log(parse_star_log_final(_write(tmp_path, "Log.final.out", text)), CFG)
    assert {m["name"]: m["verdict"] for m in qc["metrics"]}["star_number_of_input_reads"] == "not_assessed"


# ── counts matrix ─────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_counts_fixture() -> None:
    m = parse_counts_matrix(FIX / "counts.tsv", "PATIENT_SYNTH")
    assert m.counts.shape == (12, 61) and m.patient_index == 0 and m.issues.invalid == 0


def test_counts_malformed_rows_are_invalid(tmp_path: Path) -> None:
    text = "gene\tP\tR1\tR2\nG1\t1\t2\t3\nG2\t1\t2\nG3\t1\t-2\t3\nG4\t1\tNA\t3\nG1\t4\t5\t6\n\t1\t2\t3\nG5\t1.5\t2\t3\n"
    m = parse_counts_matrix(_write(tmp_path, "c.tsv", text), "P")
    assert m.gene_ids == ["G1", "G5"]
    assert m.issues.invalid == 5


def test_counts_header_contract(tmp_path: Path) -> None:
    with pytest.raises(RnaInputError, match="patient sample"):
        parse_counts_matrix(_write(tmp_path, "c.tsv", "gene\tA\tB\nG\t1\t2\n"), "P")
    with pytest.raises(RnaInputError, match="duplicate sample"):
        parse_counts_matrix(_write(tmp_path, "d.tsv", "gene\tP\tA\tA\nG\t1\t2\t3\n"), "P")


# ── Arriba ────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_arriba_fixture_and_confidence_mapping() -> None:
    p = parse_arriba(FIX / "fusions.tsv")
    assert [(c.gene1, c.gene2, c.call_status) for c in p.calls] == [
        ("GENEX", "GENEY", "detected"),
        ("GENEP", "GENEQ", "uncertain"),
        ("GENER", "GENES", "uncertain"),
    ]
    assert p.calls[0].support["split_reads1"] == 25 and p.calls[0].support["confidence"] == "high"


def test_arriba_parses_by_header_name_not_position(tmp_path: Path) -> None:
    text = (
        "#confidence\tbreakpoint2\tgene2\tsplit_reads2\tgene1\tdiscordant_mates\tbreakpoint1\tsplit_reads1\textra_new_column\n"
        "high\tchr2:500\tB\t7\tA\t3\tchr1:100\t9\tz\n"
    )
    p = parse_arriba(_write(tmp_path, "f.tsv", text))
    c = p.calls[0]
    assert (c.gene1, c.gene2, c.breakpoint1, c.breakpoint2, c.call_status) == (
        "A",
        "B",
        "chr1:100",
        "chr2:500",
        "detected",
    )


def test_arriba_malformed_and_missing_columns(tmp_path: Path) -> None:
    head = (FIX / "fusions.tsv").read_text(encoding="utf-8").splitlines()
    good = head[1].split("\t")
    bad_conf = list(good)
    bad_conf[14] = "very-high"
    bad_reads = list(good)
    bad_reads[9] = "many"
    bad_bp = list(good)
    bad_bp[4] = "chr5"
    rows = [head[0], head[1], "\t".join(bad_conf), "\t".join(bad_reads), "\t".join(bad_bp), "\t".join(good[:10])]
    p = parse_arriba(_write(tmp_path, "f.tsv", "\n".join(rows) + "\n"))
    assert len(p.calls) == 1 and p.issues.invalid == 4
    with pytest.raises(RnaInputError, match="confidence"):
        parse_arriba(
            _write(
                tmp_path,
                "g.tsv",
                "#gene1\tgene2\tbreakpoint1\tbreakpoint2\tsplit_reads1\tsplit_reads2\tdiscordant_mates\n",
            )
        )
    with pytest.raises(RnaInputError, match="header"):
        parse_arriba(_write(tmp_path, "h.tsv", "gene1\tgene2\n"))


# ── STAR-Fusion ───────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_star_fusion_threshold_and_anchor() -> None:
    p = parse_star_fusion(FIX / "star-fusion.fusion_predictions.tsv", CFG)
    assert [(c.gene1, c.gene2, c.call_status) for c in p.calls] == [
        ("GENEX", "GENEY", "detected"),
        ("GENEM", "GENEN", "uncertain"),
    ]


def test_star_fusion_malformed(tmp_path: Path) -> None:
    text = (
        "#FusionName\tJunctionReadCount\tSpanningFragCount\tLeftBreakpoint\tRightBreakpoint\n"
        "A--B\t10\t2\tchr1:5:+\tchr2:9:-\n"
        "AB\t10\t2\tchr1:5:+\tchr2:9:-\n"
        "A--B\tx\t2\tchr1:5:+\tchr2:9:-\n"
        "A--B\t10\t2\tchr1\tchr2:9:-\n"
    )
    p = parse_star_fusion(_write(tmp_path, "s.tsv", text), CFG)
    assert len(p.calls) == 1 and p.calls[0].call_status == "detected" and p.issues.invalid == 3
