"""The mitochondrial engine accepts only GRCh38 chrM / rCRS (16,569 bp) and refuses everything else with a reason."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from engines.mitochondrial.reference import (  # noqa: E402
    RCRS_LENGTH,
    RCRS_N_PLACEHOLDER_POSITIONS,
    MtReference,
    ReferenceError_,
    grch38_chrm,
    reference_from_fasta,
)

RCRS_FASTA = Path(__file__).resolve().parents[2] / "test_data" / "rcrs_raw.fasta"


def test_repository_rcrs_fasta_is_accepted_and_hashed():
    ref = reference_from_fasta(RCRS_FASTA)
    assert ref.length == RCRS_LENGTH == 16569 and ref.assembly == "GRCh38" and ref.contig == "chrM"
    assert ref.fasta_sha256 is not None and len(ref.fasta_sha256) == 64
    doc = ref.to_document()
    assert doc["version"] == "NC_012920.1" and doc["fasta_sha256"] == ref.fasta_sha256


def test_n_placeholder_positions_match_the_rcrs_itself():
    seq = reference_from_fasta(RCRS_FASTA).sequence
    assert [i + 1 for i, b in enumerate(seq) if b == "N"] == list(RCRS_N_PLACEHOLDER_POSITIONS) == [3107]


@pytest.mark.parametrize("assembly", ["GRCh37", "hg19", "T2T-CHM13", ""])
def test_other_assemblies_refused(assembly):
    with pytest.raises(ReferenceError_, match="only GRCh38"):
        MtReference(contig="chrM", assembly=assembly, length=RCRS_LENGTH)


@pytest.mark.parametrize("length", [16571, 16568, 0])  # 16571 = the hg19 Yoruba chrM
def test_other_lengths_refused(length):
    with pytest.raises(ReferenceError_, match="not the rCRS length"):
        MtReference(contig="chrM", assembly="GRCh38", length=length)


@pytest.mark.parametrize("contig", ["chr1", "M", "chrMT"])
def test_other_contig_names_refused(contig):
    with pytest.raises(ReferenceError_, match="not a GRCh38 mitochondrial contig"):
        grch38_chrm(contig)


def test_fasta_of_wrong_length_refused(tmp_path):
    p = tmp_path / "yoruba_like.fa"
    p.write_text(">chrM\n" + "A" * 16571 + "\n")
    with pytest.raises(ReferenceError_, match="not the rCRS length"):
        reference_from_fasta(p)


def test_fasta_without_mitochondrial_record_refused(tmp_path):
    p = tmp_path / "two.fa"
    p.write_text(">chr1\nACGT\n>chr2\nACGT\n")
    with pytest.raises(ReferenceError_, match="no single mitochondrial"):
        reference_from_fasta(p)
    p.write_text(">chr1\n" + "A" * RCRS_LENGTH + "\n")
    with pytest.raises(ReferenceError_, match="not a GRCh38 mitochondrial contig"):
        reference_from_fasta(p)


def test_multi_record_fasta_picks_the_mitochondrial_record(tmp_path):
    seq = reference_from_fasta(RCRS_FASTA).sequence
    p = tmp_path / "multi.fa"
    p.write_text(">chr1\nACGT\n>chrM\n" + seq + "\n")
    assert reference_from_fasta(p).sequence == seq
