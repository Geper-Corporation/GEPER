"""
annotation/population_dataset_validator.py: the checks a licensed population-frequency file must pass before GEPER uses it,
and the provenance manifest it writes. Each refusal is exercised with a file that should be refused.
"""

import gzip
import json

import pytest

from annotation import population_dataset_validator as v

HEADER = [
    "##fileformat=VCFv4.2",
    "##contig=<ID=chr1,length=248956422>",
    "##contig=<ID=chr2,length=242193529>",
    '##INFO=<ID=AC,Number=A,Type=Integer,Description="Allele count">',
    '##INFO=<ID=AN,Number=1,Type=Integer,Description="Allele number">',
    '##INFO=<ID=AF,Number=A,Type=Float,Description="Allele frequency">',
    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO",
]
RECORDS = [
    "chr1\t1000\t.\tA\tG\t.\tPASS\tAC=2;AN=2000;AF=0.001",
    "chr1\t2000\t.\tC\tT,A\t.\tPASS\tAC=10,4;AN=2000;AF=0.005,0.002",
    "chr2\t500\t.\tG\tGA\t.\tPASS\tAC=0;AN=1800;AF=0",
]


def _run(header=None, records=None):
    lines = (header if header is not None else HEADER) + (records if records is not None else RECORDS)
    summary, checks = v.validate("<stream>", lines=iter(lines))
    return summary, {c.name: c for c in checks}


def _failed(checks):
    return {n for n, c in checks.items() if not c.passed}


def test_a_clean_grch38_sites_file_passes_every_check():
    summary, checks = _run()
    assert _failed(checks) == set()
    assert summary["valid"] is True
    assert summary["records"] == 3
    assert summary["contigs_with_records"] == ["chr1", "chr2"]


def test_a_grch37_file_is_refused():
    header = [h.replace("length=248956422", "length=249250621") for h in HEADER]
    _, checks = _run(header=header)
    assert "grch38_contigs" in _failed(checks)
    assert "GRCh37" in checks["grch38_contigs"].examples[0]


def test_a_file_without_contig_lengths_cannot_be_confirmed_as_grch38():
    _, checks = _run(header=[h for h in HEADER if not h.startswith("##contig")])
    assert "grch38_contigs" in _failed(checks)


def test_records_on_an_undeclared_contig_are_refused():
    _, checks = _run(records=RECORDS + ["chr3\t10\t.\tA\tC\t.\tPASS\tAC=1;AN=10;AF=0.1"])
    assert "grch38_contigs" in _failed(checks)


def test_a_file_with_individual_genotypes_is_refused():
    header = HEADER[:-1] + ["#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tSAMPLE1"]
    records = [r + "\tGT\t0/1" for r in RECORDS]
    _, checks = _run(header=header, records=records)
    assert "sites_only" in _failed(checks)


@pytest.mark.parametrize(
    "record,check",
    [
        ("chr1\t3000\t.\tA\tG\t.\tPASS\tAC=1;AN=10;AF=1.5", "af_range"),
        ("chr1\t3000\t.\tA\tG\t.\tPASS\tAC=1;AN=10", "af_range"),
        ("chr1\t3000\t.\tA\tG\t.\tPASS\tAC=5;AN=10;AF=0.1", "af_matches_ac_an"),
        ("chr1\t3000\t.\tA\tG,T\t.\tPASS\tAC=1,1;AN=10;AF=0.1", "record_syntax"),
        ("chr1\t3000\t.\tA\t<DEL>\t.\tPASS\tAC=1;AN=10;AF=0.1", "record_syntax"),
        ("chr1\t500\t.\tA\tG\t.\tPASS\tAC=1;AN=10;AF=0.1", "sorted"),
        ("chr1\t2000\t.\tC\tT\t.\tPASS\tAC=10;AN=2000;AF=0.005", "no_duplicates"),
    ],
)
def test_each_record_level_defect_is_caught(record, check):
    _, checks = _run(records=RECORDS[:2] + [record])
    assert check in _failed(checks)


def test_af_and_ac_must_be_declared_per_allele():
    header = [h.replace("ID=AF,Number=A", "ID=AF,Number=1") for h in HEADER if "ID=AC," not in h]
    _, checks = _run(header=header)
    assert "info_fields_declared" in _failed(checks)
    assert len(checks["info_fields_declared"].examples) == 2


def _write(tmp_path, compressed=True, index=True):
    path = tmp_path / ("sites.vcf.gz" if compressed else "sites.vcf")
    text = "\n".join(HEADER + RECORDS) + "\n"
    if compressed:
        with gzip.open(path, "wt") as handle:
            handle.write(text)
    else:
        path.write_text(text)
    if index:
        (tmp_path / (path.name + ".tbi")).write_bytes(b"TBI\x01")
    return str(path)


def test_the_manifest_records_hash_licence_and_checks(tmp_path):
    path = _write(tmp_path)
    manifest = v.build_manifest(path, release="GI-TEST-1", licence_reference="DBT/TEST/1", source="GenomeIndia (GI-DB)")
    assert manifest["valid"] is True
    assert manifest["file"]["sha256"] == v.sha256_of(path)
    assert manifest["licence_reference"] == "DBT/TEST/1"
    assert "Not verified by software" in manifest["licence_note"]
    assert {c["name"] for c in manifest["checks"]} >= {"grch38_contigs", "sites_only", "compressed_and_indexed"}


def test_an_unindexed_or_uncompressed_file_is_refused(tmp_path):
    manifest = v.build_manifest(_write(tmp_path, compressed=False, index=False), release="r", licence_reference="l", source="s")
    failed = {c["name"] for c in manifest["checks"] if not c["passed"]}
    assert failed == {"compressed_and_indexed"}
    assert manifest["valid"] is False


def test_the_command_line_exits_non_zero_on_an_invalid_file(tmp_path, capsys):
    out = tmp_path / "manifest.json"
    good = _write(tmp_path)
    assert v.main([good, "--release", "r", "--licence-reference", "l", "--source", "s", "--out", str(out)]) == 0
    assert json.loads(out.read_text())["valid"] is True
    bad_dir = tmp_path / "bad"
    bad_dir.mkdir()
    bad = _write(bad_dir, index=False)
    assert v.main([bad, "--release", "r", "--licence-reference", "l", "--source", "s", "--out", str(out)]) == 2
    assert "INVALID" in capsys.readouterr().out


def test_grch38_lengths_cover_the_primary_assembly():
    assert set(v.GRCH38_LENGTHS) == {str(i) for i in range(1, 23)} | {"X", "Y", "M"}
    assert v.GRCH38_LENGTHS["1"] != v.GRCH37_CHR1_LENGTH
