"""QA-F14: the VCF GEPER's FreeBayes stage writes declares FORMAT/GQ as Integer, as the VCF spec reserves it (pipeline/variant_calling/vcf_conform.py)."""

from __future__ import annotations

from pipeline.variant_calling.vcf_conform import conform_gq_to_integer, conform_line

HEADER = '##FORMAT=<ID=GQ,Number=1,Type=Float,Description="Genotype Quality, the Phred-scaled marginal (or unconditional) probability">'


def test_the_header_is_retyped_and_nothing_else_changes():
    assert conform_line(HEADER) == HEADER.replace("Type=Float", "Type=Integer")
    other = '##FORMAT=<ID=GL,Number=G,Type=Float,Description="Genotype Likelihood">'
    assert conform_line(other) == other


def test_gq_values_are_rounded_and_missing_values_kept():
    record = "chr1\t10\t.\tA\tG\t50\t.\tDP=10\tGT:GQ:DP:GL\t0/1:45.6:10:-1.5,0,-2.5\t1/1:.:3:0,0,0\t0/0:12.5:8:0,-1,-2"
    cols = conform_line(record).split("\t")
    assert [c.split(":")[1] for c in cols[9:]] == ["46", ".", "13"]
    assert cols[9].split(":")[3] == "-1.5,0,-2.5"  # GL untouched
    no_gq = "chr1\t10\t.\tA\tG\t50\t.\tDP=10\tGT:DP\t0/1:10"
    assert conform_line(no_gq) == no_gq


def test_the_file_is_rewritten_in_place_with_its_line_endings(tmp_path):
    vcf = tmp_path / "variants.vcf"
    body = (
        "##fileformat=VCFv4.2\r\n"
        + HEADER
        + "\r\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\r\nchr1\t10\t.\tA\tG\t50\t.\t.\tGT:GQ\t0/1:99.4\r\n"
    )
    vcf.write_bytes(body.encode())
    assert conform_gq_to_integer(str(vcf)) is True
    out = vcf.read_bytes().decode()
    assert "Type=Integer" in out and "0/1:99\r\n" in out and out.count("\r\n") == 4
    assert conform_gq_to_integer(str(vcf)) is False  # already conformant: left alone
    assert list(tmp_path.iterdir()) == [vcf]  # no temp file left behind
