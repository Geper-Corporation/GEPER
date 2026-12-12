"""scripts/validation/vcf_concordance.py on SYNTHETIC truth/query VCFs (no real truth-set data is committed)."""

from __future__ import annotations

import gzip
import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "vcf_concordance", REPO / "scripts" / "validation" / "vcf_concordance.py"
)
assert _spec and _spec.loader
vc = importlib.util.module_from_spec(_spec)
sys.modules["vcf_concordance"] = vc
_spec.loader.exec_module(vc)

HEADER = "##fileformat=VCFv4.2\n##source=SYNTHETIC\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tSYNTH\n"


def _vcf(tmp_path: Path, name: str, rows, header: str = HEADER) -> str:
    path = tmp_path / name
    body = "".join("\t".join(map(str, r)) + "\n" for r in rows)
    if name.endswith(".gz"):
        with gzip.open(path, "wt") as fh:
            fh.write(header + body)
    else:
        path.write_text(header + body)
    return str(path)


def row(chrom, pos, ref, alt, gt="0/1", filt="PASS"):
    return (chrom, pos, ".", ref, alt, 50, filt, ".", "GT", gt)


def _bed(tmp_path: Path, rows, name="regions.bed") -> str:
    path = tmp_path / name
    path.write_text("".join(f"{c}\t{s}\t{e}\n" for c, s, e in rows))
    return str(path)


# ── normalisation ───────────────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "pos,ref,alt,expected",
    [
        (100, "A", "C", (100, "A", "C")),
        (100, "ATG", "A", (100, "ATG", "A")),
        (100, "ATGC", "AC", (100, "ATG", "A")),  # common suffix
        (100, "CATG", "CA", (101, "ATG", "A")),  # common prefix beyond the anchor base
        (100, "acgt", "acct", (102, "G", "C")),  # case and both ends
        (100, "AT", "AT", (100, "A", "A")),
    ],
)
def test_trim_alleles(pos, ref, alt, expected):
    assert vc.trim_alleles(pos, ref, alt) == expected


@pytest.mark.parametrize(
    "ref,alt,cat",
    [
        ("A", "C", "SNV"),
        ("AC", "GT", "MNV"),
        ("ACG", "TT", "COMPLEX"),
        ("A", "AT", "INS:1-5"),
        ("A", "A" + "T" * 6, "INS:6-15"),
        ("A" + "T" * 16, "A", "DEL:16-49"),
        ("A" + "T" * 50, "A", "DEL:50+"),
        ("A" + "T" * 5, "A", "DEL:1-5"),
    ],
)
def test_category_of(ref, alt, cat):
    assert vc.category_of(ref, alt) == cat


# ── counting ────────────────────────────────────────────────────────────────────────────────────────────────────────────


def test_identical_callsets_are_fully_concordant(tmp_path):
    rows = [row("1", 100, "A", "C"), row("1", 200, "ATG", "A", "1/1"), row("2", 50, "G", "GTTTTTTT")]
    t = _vcf(tmp_path, "t.vcf", rows)
    q = _vcf(tmp_path, "q.vcf", rows)
    rep = vc.compare_files(t, q)
    o = rep["overall"]
    assert (o["TP"], o["FP"], o["FN"]) == (3, 0, 0)
    assert o["recall"] == o["precision"] == o["F1"] == o["genotype_concordance"] == 1.0
    assert rep["per_category"]["INDEL"]["TP"] == 2 and rep["per_category"]["INS:6-15"]["TP"] == 1
    assert rep["inputs"]["truth"]["sha256"] and rep["normalisation"] == vc.DISCLAIMER


def test_fp_fn_and_genotype_mismatch(tmp_path):
    t = _vcf(tmp_path, "t.vcf", [row("1", 100, "A", "C"), row("1", 200, "G", "T", "1/1"), row("1", 300, "C", "G")])
    q = _vcf(tmp_path, "q.vcf", [row("1", 100, "A", "C"), row("1", 200, "G", "T", "0/1"), row("1", 400, "T", "A")])
    o = vc.compare_files(t, q)["overall"]
    assert (o["TP"], o["FP"], o["FN"]) == (2, 1, 1)
    assert o["recall"] == pytest.approx(2 / 3) and o["precision"] == pytest.approx(2 / 3)
    assert o["genotype_concordance"] == 0.5 and o["genotype_mismatches"] == 1


def test_multiallelic_records_are_split(tmp_path):
    t = _vcf(tmp_path, "t.vcf", [row("1", 100, "A", "C,T", "1/2"), row("1", 500, "G", "A,C", "1/2")])
    q = _vcf(tmp_path, "q.vcf", [row("1", 100, "A", "C"), row("1", 100, "A", "T"), row("1", 500, "G", "A,C", "0/1")])
    rep = vc.compare_files(t, q)
    o = rep["overall"]
    assert (o["TP"], o["FP"], o["FN"]) == (3, 0, 1)  # 500 G>C is carried in truth (1/2), not in query (0/1)
    assert o["genotype_concordance"] == 1.0
    assert rep["record_stats"]["query"]["no_call_or_ref"] == 1


def test_different_representations_of_the_same_indel_match_after_trimming(tmp_path):
    t = _vcf(tmp_path, "t.vcf", [row("1", 200, "ATG", "A")])
    q = _vcf(tmp_path, "q.vcf", [row("1", 200, "ATGC", "AC")])
    assert vc.compare_files(t, q)["per_category"]["DEL:1-5"]["TP"] == 1


def test_a_shift_within_a_repeat_is_not_matched_and_this_is_the_documented_limitation(tmp_path):
    # reference ...C AAAA G...: deleting one A can be written at any A; without the reference no left-alignment is possible
    t = _vcf(tmp_path, "t.vcf", [row("1", 300, "CA", "C")])
    q = _vcf(tmp_path, "q.vcf", [row("1", 302, "AA", "A")])
    o = vc.compare_files(t, q)["overall"]
    assert (o["TP"], o["FP"], o["FN"]) == (0, 1, 1)
    assert "NOT a replacement for hap.py or vcfeval" in vc.DISCLAIMER


def test_no_calls_ref_calls_filtered_and_symbolic_records_are_not_variants(tmp_path):
    t = _vcf(tmp_path, "t.vcf", [row("1", 100, "A", "C"), row("1", 150, "A", "G")])
    q = _vcf(
        tmp_path,
        "q.vcf",
        [
            row("1", 100, "A", "C"),
            row("1", 150, "A", "G", "./."),
            row("1", 160, "A", "G", "0/0"),
            row("1", 170, "A", "G", "0/1", "LowQual"),
            row("1", 180, "A", "<DEL>", "0/1"),
            row("1", 190, "A", "*", "0/1"),
        ],
    )
    rep = vc.compare_files(t, q)
    assert (rep["overall"]["TP"], rep["overall"]["FP"], rep["overall"]["FN"]) == (1, 0, 1)
    stats = rep["record_stats"]["query"]
    assert stats["filtered"] == 1 and stats["symbolic_or_star"] == 2 and stats["no_call_or_ref"] == 2
    rep2 = vc.compare_files(t, q, include_filtered=True)
    assert rep2["overall"]["FP"] == 1


def test_confident_regions_exclude_outside_variants(tmp_path):
    t = _vcf(tmp_path, "t.vcf", [row("1", 100, "A", "C"), row("1", 5000, "A", "C"), row("1", 1000, "ATTT", "A")])
    q = _vcf(tmp_path, "q.vcf", [row("1", 100, "A", "C"), row("1", 6000, "G", "T"), row("1", 1000, "ATTT", "A")])
    bed = _bed(tmp_path, [("1", 0, 500), ("1", 990, 1002)])  # the deletion spans 999..1003: crosses the region end
    rep = vc.compare_files(t, q, regions_path=bed)
    o = rep["overall"]
    assert (o["TP"], o["FP"], o["FN"]) == (1, 0, 0)
    assert rep["regions"] == {"total_bp": 512, "outside_truth": 2, "outside_query": 2}


def test_chromosome_naming_mismatch_is_refused_unless_mapped(tmp_path):
    t = _vcf(tmp_path, "t.vcf", [row("chr1", 100, "A", "C")])
    q = _vcf(tmp_path, "q.vcf", [row("1", 100, "A", "C")])
    with pytest.raises(vc.ConcordanceError, match="chromosome naming differs"):
        vc.compare_files(t, q)
    assert vc.compare_files(t, q, query_chrom_map="add_chr")["overall"]["TP"] == 1
    mapping = tmp_path / "map.tsv"
    mapping.write_text("1\tchr1\n")
    assert vc.compare_files(t, q, query_chrom_map=str(mapping))["overall"]["TP"] == 1
    bed = _bed(tmp_path, [("1", 0, 1000)])
    with pytest.raises(vc.ConcordanceError):
        vc.compare_files(t, q, query_chrom_map="add_chr", regions_path=bed)
    assert (
        vc.compare_files(t, q, query_chrom_map="add_chr", regions_path=bed, regions_chrom_map="add_chr")["overall"][
            "TP"
        ]
        == 1
    )
    strip = vc.compare_files(q, t, query_chrom_map="strip_chr")
    assert strip["overall"]["TP"] == 1


def test_mixed_naming_within_a_file_is_refused(tmp_path):
    t = _vcf(tmp_path, "t.vcf", [row("chr1", 100, "A", "C"), row("2", 100, "A", "C")])
    with pytest.raises(vc.ConcordanceError, match="mixed"):
        vc.compare_files(t, t)


def test_malformed_inputs_are_refused(tmp_path):
    with pytest.raises(vc.ConcordanceError):
        vc.read_vcf(_vcf(tmp_path, "nohdr.vcf", [row("1", 1, "A", "C")], header="##fileformat=VCFv4.2\n"))
    with pytest.raises(vc.ConcordanceError):
        vc.read_vcf(_vcf(tmp_path, "badpos.vcf", [row("1", "x", "A", "C")]))
    two = HEADER.replace("\tSYNTH\n", "\tA\tB\n")
    p = _vcf(tmp_path, "two.vcf", [row("1", 1, "A", "C") + ("0/1",)], header=two)
    with pytest.raises(vc.ConcordanceError, match="2 samples"):
        vc.read_vcf(p)
    assert vc.read_vcf(p, sample="B").sample == "B"
    bad_bed = tmp_path / "bad.bed"
    bad_bed.write_text("1\t10\t5\n")
    with pytest.raises(vc.ConcordanceError):
        vc.read_bed(str(bad_bed))


def test_gzip_input_and_size_bins(tmp_path):
    rows = [row("1", 100 + 100 * i, "A", "A" + "T" * n) for i, n in enumerate((1, 5, 6, 15, 16, 49, 50, 80))]
    t = _vcf(tmp_path, "t.vcf.gz", rows)
    rep = vc.compare_files(t, t)
    pc = rep["per_category"]
    assert [pc[f"INS:{b}"]["TP"] for b in ("1-5", "6-15", "16-49", "50+")] == [2, 2, 2, 2]


def test_cli_writes_json_and_markdown_and_fails_with_exit_2(tmp_path, capsys):
    t = _vcf(tmp_path, "t.vcf", [row("1", 100, "A", "C")])
    q = _vcf(tmp_path, "q.vcf", [row("1", 100, "A", "C"), row("1", 200, "A", "G")])
    out_json, out_md = tmp_path / "r.json", tmp_path / "r.md"
    assert vc.main(["--truth", t, "--query", q, "--json-out", str(out_json), "--md-out", str(out_md)]) == 0
    report = json.loads(out_json.read_text())
    assert report["schema"] == vc.SCHEMA and report["overall"]["FP"] == 1
    md = out_md.read_text()
    assert vc.DISCLAIMER in md and "| ALL | 1 | 1 | 0 |" in md
    q2 = _vcf(tmp_path, "q2.vcf", [row("chr1", 100, "A", "C")])
    assert vc.main(["--truth", t, "--query", q2]) == 2
    assert "chromosome naming differs" in capsys.readouterr().err


def test_synthetic_benchmark_harness():
    result = vc.benchmark(5000)
    assert result["synthetic"] is True and result["variants_per_vcf"] == 5000
    o = result["overall"]
    assert 0.95 < o["recall"] < 1.0 and 0.95 < o["precision"] < 1.0 and 0.97 < o["genotype_concordance"] < 1.0
