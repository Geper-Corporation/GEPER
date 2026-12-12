"""Repeat-expansion engine: catalogue integrity and threshold boundaries (n-1, n, n+1 at every cut-off of every locus).

Boundary values below are written out literally, not read back from the catalogue, so a silent edit of a threshold in the
JSON turns these tests red. Thresholds themselves are UNVERIFIED pending laboratory-director review (see the engine doc).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from engines.repeat_expansion import catalogue as catmod
from engines.repeat_expansion.catalogue import CatalogueError, load_catalogue, parse_catalogue
from engines.repeat_expansion.interpret import interpret_allele
from engines.repeat_expansion.parsers import AlleleCall

CAT = load_catalogue()
BIG_READ = 100_000  # read length far beyond every allele below, so only the thresholds decide

# (locus, cut-off n = first unit of the higher category, category below, category at/above)
CUTOFFS: List[Tuple[str, int, str, str]] = [
    ("HTT", 27, "normal", "intermediate"),
    ("HTT", 36, "intermediate", "reduced_penetrance"),
    ("HTT", 40, "reduced_penetrance", "full_penetrance"),
    ("FMR1", 45, "normal", "intermediate"),
    ("FMR1", 55, "intermediate", "premutation"),
    ("FMR1", 201, "premutation", "full_mutation"),
    ("DMPK", 35, "normal", "premutation"),
    ("DMPK", 50, "premutation", "pathogenic"),
    ("FXN", 34, "normal", "premutation"),
    ("FXN", 66, "premutation", "full_penetrance"),
    ("ATXN3", 45, "normal", "intermediate"),
    ("ATXN3", 60, "intermediate", "full_penetrance"),
    ("C9orf72", 25, "normal", "intermediate"),
    ("C9orf72", 31, "intermediate", "pathogenic"),
]

EXPECTED_CATEGORY = {
    "normal": "benign",
    "intermediate": "uncertain",
    "premutation": "uncertain",
    "reduced_penetrance": "uncertain",
    "full_penetrance": "positive",
    "full_mutation": "positive",
    "pathogenic": "positive",
}


def _exact(locus: str, n: int) -> Dict[str, Any]:
    return interpret_allele(CAT.locus(locus), AlleleCall(n, n, n, "SPANNING"), BIG_READ, 0)


@pytest.mark.parametrize("locus,n,below,above", CUTOFFS, ids=[f"{c[0]}-{c[1]}" for c in CUTOFFS])
def test_threshold_boundary_n_minus_1_n_n_plus_1(locus: str, n: int, below: str, above: str) -> None:
    lo, at, hi = _exact(locus, n - 1), _exact(locus, n), _exact(locus, n + 1)
    assert lo["classification"] == below
    assert at["classification"] == above
    assert hi["classification"] == above
    assert lo["category"] == EXPECTED_CATEGORY[below]
    assert at["category"] == EXPECTED_CATEGORY[above]
    assert at["exact_size_repeat_units"] == n


def test_every_catalogue_cutoff_is_covered_by_the_boundary_table() -> None:
    covered = {(c[0], c[1]) for c in CUTOFFS}
    actual = {(loc.locus_id, c.min_units) for loc in CAT.loci for c in loc.categories if c.min_units > 0}
    assert actual == covered


def test_starting_set_of_six_loci_with_inheritance() -> None:
    assert {loc.locus_id: loc.inheritance for loc in CAT.loci} == {
        "HTT": "autosomal_dominant",
        "FMR1": "x_linked",
        "DMPK": "autosomal_dominant",
        "FXN": "autosomal_recessive",
        "ATXN3": "autosomal_dominant",
        "C9orf72": "autosomal_dominant",
    }
    assert {loc.locus_id: loc.motif for loc in CAT.loci} == {
        "HTT": "CAG",
        "FMR1": "CGG",
        "DMPK": "CTG",
        "FXN": "GAA",
        "ATXN3": "CAG",
        "C9orf72": "GGGGCC",
    }


def test_every_threshold_has_a_genereviews_citation_and_review_status_is_honest() -> None:
    for loc in CAT.loci:
        for c in loc.categories:
            assert c.citation["url"].startswith("https://www.ncbi.nlm.nih.gov/books/NBK")
            assert "GeneReviews" in c.citation["source"]
        # Nothing was transcribed from the chapter text in this version: every entry must say unverified.
        assert loc.review_status == catmod.REVIEW_UNVERIFIED
        assert loc.verified_against is None
        assert loc.verification_attempt


def test_catalogue_carries_no_coordinates() -> None:
    raw = json.loads(catmod.DEFAULT_CATALOGUE_PATH.read_text())
    text = json.dumps(raw["loci"]).lower()
    for key in ('"chrom"', '"start"', '"end"', '"pos"', "grch38", "grch37"):
        assert key not in text


def test_catalogue_version_and_hash_are_recorded() -> None:
    assert CAT.version == "0.1.0"
    assert len(CAT.sha256) == 64


def _mutated(fn: Any) -> bytes:
    raw = json.loads(catmod.DEFAULT_CATALOGUE_PATH.read_text())
    fn(raw)
    return json.dumps(raw).encode()


@pytest.mark.parametrize(
    "mutation,needle",
    [
        (lambda d: d["loci"][0]["categories"][1].__setitem__("min_units", 28), "contiguous"),
        (lambda d: d["loci"][0]["categories"][-1].__setitem__("max_units", 999), "unbounded"),
        (lambda d: d["loci"][0]["categories"][0].__setitem__("citation", {}), "citation"),
        (lambda d: d["loci"][0].__setitem__("inheritance", "dominant"), "inheritance"),
        (lambda d: d["loci"][0]["categories"][1].__setitem__("name", "grey"), "mapping"),
        (lambda d: d["loci"][1].__setitem__("caller_locus_ids", ["HTT"]), "used by both"),
        (lambda d: d["loci"][0].__setitem__("review_status", "approved"), "review_status"),
        (
            lambda d: d["loci"][0].__setitem__("review_status", catmod.REVIEW_TRANSCRIBED),
            "verified_against",
        ),
        (lambda d: d["loci"][0].__setitem__("verified_against", "https://example.org"), "unverified"),
        (lambda d: d.__setitem__("schema", "other/1"), "schema"),
    ],
)
def test_malformed_catalogue_is_refused(mutation: Any, needle: str) -> None:
    with pytest.raises(CatalogueError, match=needle):
        parse_catalogue(_mutated(mutation))


def test_missing_catalogue_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(CatalogueError):
        load_catalogue(tmp_path / "nope.json")


def test_motif_equivalence_accepts_rotation_and_reverse_complement_only() -> None:
    c9 = CAT.locus("C9orf72")
    assert c9.motif_matches("GGCCCC") and c9.motif_matches("GGGGCC") and c9.motif_matches("CCGGGG")
    assert not c9.motif_matches("GGGGCG")
    dmpk = CAT.locus("DMPK")
    assert dmpk.motif_matches("CAG") and dmpk.motif_matches("CTG") and not dmpk.motif_matches("CGG")
