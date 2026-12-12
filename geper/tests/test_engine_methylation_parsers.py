"""Methylation engine parsers: Bismark coverage, Bismark CpG report, modkit bedMethyl, array beta + manifest.

All inputs are SYNTHETIC (tests/fixtures/engine_methylation/ or written to tmp_path here)."""

from __future__ import annotations

import gzip
from pathlib import Path
from typing import List

import pytest

from engines.methylation.model import CpGSite, MethylationInputError, ParseStats, canonical_chrom, file_identity
from engines.methylation.parsers import (
    merge_sites,
    parse_array_beta,
    parse_array_manifest,
    parse_bismark_cov,
    parse_bismark_cpg_report,
    parse_calls,
    parse_modkit_bedmethyl,
)

FIX = Path(__file__).parent / "fixtures" / "engine_methylation"


def _write(tmp_path: Path, name: str, text: str) -> str:
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return str(p)


def _modkit_line(chrom: str, start: int, code: str, strand: str, nmod: int, ncanon: int, nother: int = 0) -> str:
    nvalid = nmod + ncanon + nother
    pct = 100.0 * nmod / nvalid if nvalid else 0.0
    return (
        f"{chrom}\t{start}\t{start + 1}\t{code}\t{nvalid}\t{strand}\t{start}\t{start + 1}\t255,0,0\t{nvalid}\t"
        f"{pct:.2f}\t{nmod}\t{ncanon}\t{nother}\t0\t0\t0\t0"
    )


# ── Bismark coverage ───────────────────────────────────────────────────────────────────────────────────────────────────────
def test_bismark_cov_parses_1based_to_0based() -> None:
    st = ParseStats("bismark_cov")
    sites = list(parse_bismark_cov(str(FIX / "synthetic_sample.bismark.cov"), st))
    assert st.records_valid == 52 and st.records_invalid == 0
    first = sites[0]
    assert (first.chrom, first.pos0, first.methylated, first.unmethylated) == ("chr22", 500000, 5, 5)


def test_bismark_cov_gz_equals_plain() -> None:
    a, b = ParseStats("x"), ParseStats("x")
    plain = list(parse_bismark_cov(str(FIX / "synthetic_sample.bismark.cov"), a))
    gz = list(parse_bismark_cov(str(FIX / "synthetic_sample.bismark.cov.gz"), b))
    assert plain == gz and a.to_dict() == b.to_dict()


def test_gzip_detected_by_magic_not_extension(tmp_path: Path) -> None:
    p = tmp_path / "calls.txt"  # no .gz extension
    with gzip.open(p, "wt") as fh:
        fh.write("chr1\t101\t101\t50\t1\t1\n")
    st = ParseStats("bismark_cov")
    assert [s.pos0 for s in parse_bismark_cov(str(p), st)] == [100]


def test_bismark_cov_malformed_lines_counted_invalid(tmp_path: Path) -> None:
    text = "\n".join(
        [
            "track type=bedGraph",
            "chr1\t101\t101\t50\t1\t1",  # valid
            "chr1\t102\t102\t50\t1",  # 5 columns
            "chr1\tx\t102\t50\t1\t1",  # non-numeric
            "chr1\t0\t0\t50\t1\t1",  # start < 1
            "chr1\t110\t110\t90\t1\t1",  # percentage contradicts counts
            "chr1\t120\t120\t50\t-1\t1",  # negative count
            "chr1\t130\t135\t50\t1\t1",  # interval longer than a CpG
            "chr1\t140\t140\t33.3333\t1\t2",  # valid, rounded percentage
        ]
    )
    st = ParseStats("bismark_cov")
    sites = list(parse_bismark_cov(_write(tmp_path, "c.cov", text + "\n"), st))
    assert [s.pos0 for s in sites] == [100, 139]
    assert st.records_invalid == 6 and st.records_skipped == 1 and len(st.invalid_examples) == 6


# ── Bismark CpG report ─────────────────────────────────────────────────────────────────────────────────────────────────────
def test_cpg_report_strand_merging_moves_reverse_c_to_forward_position() -> None:
    st = ParseStats("bismark_cpg_report")
    merged = merge_sites(parse_bismark_cpg_report(str(FIX / "synthetic_sample.CpG_report.txt"), st, merge_strands=True))
    assert st.skipped_reasons == {"context_CHH": 50}
    by_pos = {s.pos0: s for s in merged}
    s = by_pos[1000010]  # SYNTH_NORMAL first CpG: + 5/5 and - 5/5
    assert (s.strand, s.methylated, s.unmethylated) == (".", 10, 10)
    assert 1000011 not in by_pos
    assert len(merged) == 52


def test_cpg_report_without_merging_keeps_strands() -> None:
    st = ParseStats("bismark_cpg_report")
    sites = merge_sites(parse_bismark_cpg_report(str(FIX / "synthetic_sample.CpG_report.txt"), st, merge_strands=False))
    assert len(sites) == 102
    pair = [s for s in sites if s.pos0 in (1000010, 1000011)]
    assert [(s.pos0, s.strand, s.depth) for s in pair] == [(1000010, "+", 10), (1000011, "-", 10)]


def test_cpg_report_malformed_lines(tmp_path: Path) -> None:
    text = "\n".join(
        [
            "chr1\t100\t+\t1\t1\tCG\tCGA",
            "chr1\t101\t-\t2\t0\tCG\tCGT",
            "chr1\t102\t*\t1\t1\tCG\tCGA",  # bad strand
            "chr1\t103\t+\t1\t1\tCN\tCNN",  # bad context
            "chr1\t104\t+\t1\tx\tCG\tCGA",  # non-numeric
            "chr1\t105\t+\t1\t1\tCG",  # 6 columns
            "chr1\t1\t-\t1\t1\tCG\tCGT",  # reverse C at position 1 cannot be merged
        ]
    )
    st = ParseStats("bismark_cpg_report")
    sites = merge_sites(parse_bismark_cpg_report(_write(tmp_path, "r.txt", text + "\n"), st, merge_strands=True))
    assert [(s.pos0, s.methylated, s.unmethylated) for s in sites] == [(99, 3, 1)]
    assert st.records_invalid == 5 and st.records_valid == 2


# ── modkit ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_modkit_parses_mod_code_and_merges_strands() -> None:
    st = ParseStats("modkit_bedmethyl")
    merged = merge_sites(
        parse_modkit_bedmethyl(str(FIX / "synthetic_sample.modkit.bed"), st, merge_strands=True, mod_code="m")
    )
    assert st.skipped_reasons == {"mod_code_h": 100} and st.records_invalid == 0
    s = {x.pos0: x for x in merged}[2000010]  # SYNTH_HYPO: + 1/9, - 1/9
    assert (s.methylated, s.unmethylated) == (2, 18)


def test_modkit_other_mod_counts_as_not_methylated_and_motif_filter(tmp_path: Path) -> None:
    lines = [
        _modkit_line("chr1", 100, "m", "+", 6, 2, nother=2),
        _modkit_line("chr1", 200, "m,CHH,0", "+", 1, 9),
        _modkit_line("chr1", 300, "m,CG,0", ".", 3, 1),
    ]
    st = ParseStats("modkit_bedmethyl")
    sites = list(parse_modkit_bedmethyl(_write(tmp_path, "m.bed", "\n".join(lines) + "\n"), st, merge_strands=True))
    assert [(s.pos0, s.methylated, s.unmethylated) for s in sites] == [(100, 6, 4), (300, 3, 1)]
    assert st.skipped_reasons == {"motif_CHH": 1}


def test_modkit_space_separated_columns_accepted(tmp_path: Path) -> None:
    """Older modkit releases separated columns 10-18 by spaces."""
    tab = _modkit_line("chr1", 100, "m", "+", 3, 1).split("\t")
    line = "\t".join(tab[:9]) + "\t" + " ".join(tab[9:])
    st = ParseStats("modkit_bedmethyl")
    assert [
        s.methylated for s in parse_modkit_bedmethyl(_write(tmp_path, "m.bed", line + "\n"), st, merge_strands=True)
    ] == [3]


def test_modkit_refuses_file_that_is_not_18_column_pileup(tmp_path: Path) -> None:
    # ENCODE-style 11-column bedMethyl is NOT modkit pileup output
    encode = "chr1\t100\t101\t.\t10\t+\t100\t101\t255,0,0\t10\t50\n"
    with pytest.raises(MethylationInputError, match="not_modkit_pileup_bedmethyl"):
        list(parse_modkit_bedmethyl(_write(tmp_path, "e.bed", encode), ParseStats("m"), merge_strands=True))
    # a Bismark coverage file handed in as modkit
    with pytest.raises(MethylationInputError, match="not_modkit_pileup_bedmethyl"):
        list(parse_modkit_bedmethyl(str(FIX / "synthetic_sample.bismark.cov"), ParseStats("m"), merge_strands=True))


def test_modkit_later_bad_lines_are_invalid_not_refused(tmp_path: Path) -> None:
    good = _modkit_line("chr1", 100, "m", "+", 3, 1)
    f = good.split("\t")
    inconsistent = "\t".join(f[:9] + ["5"] + f[10:])  # score 4 != Nvalid_cov 5
    bad_sum = _modkit_line("chr1", 120, "m", "+", 3, 1).replace("\t3\t1\t0\t", "\t3\t2\t0\t")  # Nvalid != sum
    short = "\t".join(f[:12])
    text = "\n".join([good, inconsistent, bad_sum, short]) + "\n"
    st = ParseStats("modkit_bedmethyl")
    sites = list(parse_modkit_bedmethyl(_write(tmp_path, "m.bed", text), st, merge_strands=True))
    assert len(sites) == 1 and st.records_invalid == 3


# ── arrays ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_array_manifest_and_beta() -> None:
    mst = ParseStats("array_manifest")
    manifest, header = parse_array_manifest(str(FIX / "synthetic_array_manifest_grch38.tsv"), mst)
    assert header["assembly"] == "GRCh38" and len(manifest) == 30 and mst.records_invalid == 0
    assert manifest["synth_cg0001"] == ("chr22", 1000010)
    st = ParseStats("array_beta")
    sites = list(parse_array_beta(str(FIX / "synthetic_array_beta.tsv"), st, manifest))
    assert len(sites) == 26 and st.skipped_reasons == {"beta_no_call": 4, "header_line": 1, "probe_not_in_manifest": 1}
    assert sites[0].beta == pytest.approx(0.48) and sites[0].depth == 0


def test_array_beta_malformed(tmp_path: Path) -> None:
    manifest = {"p1": ("chr1", 10), "p2": ("chr1", 20), "p3": ("chr1", 30)}
    text = "p1\t0.5\np1\t0.6\np2\t1.5\np3\tabc\np4\n\t0.2\n"
    st = ParseStats("array_beta")
    sites = list(parse_array_beta(_write(tmp_path, "b.tsv", text), st, manifest))
    assert [s.beta for s in sites] == [0.5]
    assert st.records_invalid == 5  # duplicate, out of [0,1], non-numeric, 1 column, empty id


def test_array_requires_manifest() -> None:
    with pytest.raises(MethylationInputError, match="array_manifest_required"):
        parse_calls(str(FIX / "synthetic_array_beta.tsv"), "array_beta", ParseStats("x"))


def test_unknown_format_refused() -> None:
    with pytest.raises(MethylationInputError, match="unknown_format"):
        parse_calls(str(FIX / "synthetic_array_beta.tsv"), "idat", ParseStats("x"))


# ── helpers ────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_merge_sites_sums_counts_and_refuses_betas() -> None:
    sites: List[CpGSite] = [CpGSite("1", 5, ".", 1, 2), CpGSite("1", 5, ".", 3, 4), CpGSite("1", 7, ".", 1, 0)]
    assert [(s.pos0, s.methylated, s.unmethylated) for s in merge_sites(sites)] == [(5, 4, 6), (7, 1, 0)]
    with pytest.raises(ValueError):
        merge_sites([CpGSite("1", 5, ".", beta=0.5)])


def test_canonical_chrom() -> None:
    assert [canonical_chrom(c) for c in ("chr1", "1", "chrX", "x", "chrM", "MT", "M", "lambda")] == [
        "1",
        "1",
        "X",
        "X",
        "MT",
        "MT",
        "MT",
        "lambda",
    ]


def test_file_identity_sha256_of_raw_bytes() -> None:
    import hashlib

    p = FIX / "synthetic_sample.bismark.cov.gz"
    ident = file_identity(str(p), "methylation_calls", "bismark_cov")
    assert ident.sha256 == hashlib.sha256(p.read_bytes()).hexdigest() and ident.size_bytes == p.stat().st_size
